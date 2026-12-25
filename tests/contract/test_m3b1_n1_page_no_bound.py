"""M3-b1 N1: a 1-based per-page index must never wrap on a non-positive ``page_no``.

Why this file exists: every consumer of the per-page tuples (``derived`` / ``layouts`` /
``tokens``) indexes with ``page_no - 1``. That is only correct while ``page_no >= 1``
holds — Python reads a negative index as "count from the end", so ``page_no = 0`` silently
serves the **last** page's layout / derived artifact / transform reference, and a large
negative raises ``IndexError``. An upper-bound-only check such as
``page_no - 1 < len(values)`` catches neither case.

Measured before the fix, with three tokens:
``page_no=0 -> 'ref-page-3'`` (another page's transform ref), ``page_no=-4 -> IndexError``.

These are SYNTHETIC tests: the database and storage root live under ``tmp_path``.
"""

from datetime import date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from config.settings import Settings
from src.application.ingestion_service import (
    IngestionRequest,
    IngestionService,
    PageInput,
    _at_1based,
)
from src.domain.extraction.transform import IDENTITY_REF
from src.infrastructure.db.extraction_tables import ScanPage
from src.infrastructure.ocr.mock_provider import SyntheticOcrProvider
from src.infrastructure.storage.local_storage import LocalStorage

FIXED_NOW = datetime(2026, 1, 15, 12, 0, 0)
DETECTION_DATE = date(2026, 1, 15)


# -- harness --------------------------------------------------------------------------


def _tokens(*names: str) -> tuple[SimpleNamespace, ...]:
    return tuple(SimpleNamespace(transform_ref=name) for name in names)


def _context(*names: str) -> SimpleNamespace:
    """Only ``tokens`` is read by ``_page_transform_ref``; nothing else is needed."""
    return SimpleNamespace(tokens=_tokens(*names))


def _service(
    app_settings: Settings, demo_factory: sessionmaker[Session], tmp_path
) -> IngestionService:
    return IngestionService(
        settings=app_settings,
        session_factory=demo_factory,
        storage=LocalStorage(tmp_path / "storage", now=lambda: FIXED_NOW),
        provider=SyntheticOcrProvider(),
        clock=lambda: FIXED_NOW,
    )


def _request(page_no: int) -> IngestionRequest:
    return IngestionRequest(
        pages=(
            PageInput(
                page_no=page_no,
                data=b"AB",
                extension="png",
                image_ref="SYNTHETIC-PAGE-1",
                dpi=None,
                layout_hint="table",
            ),
        ),
        file_name="probe.png",
        uploaded_by="n1-tester",
        detection_date=DETECTION_DATE,
        detection_date_source="manual",
    )


def _page_rows(demo_factory: sessionmaker[Session]) -> int:
    with demo_factory() as session:
        return int(session.scalar(select(func.count()).select_from(ScanPage)) or 0)


# -- 1. the shared 1-based accessor ---------------------------------------------------


def test_at_1based_reads_the_expected_element():
    assert _at_1based(("a", "b", "c"), 1) == "a"
    assert _at_1based(("a", "b", "c"), 3) == "c"


def test_at_1based_returns_none_past_the_end():
    assert _at_1based(("a", "b", "c"), 4) is None


@pytest.mark.parametrize("page_no", [0, -1, -2, -3, -4, -100])
def test_at_1based_never_wraps_on_a_non_positive_page_no(page_no):
    """The whole point of N1: ``values[-1]`` is the last page, not "no page"."""
    assert _at_1based(("a", "b", "c"), page_no) is None


def test_at_1based_on_an_empty_tuple_is_none():
    assert _at_1based((), 1) is None
    assert _at_1based((), 0) is None


# -- 2. the transform reference derived from it ---------------------------------------


@pytest.mark.parametrize(
    ("page_no", "expected"),
    [(1, "ref-page-1"), (2, "ref-page-2"), (3, "ref-page-3")],
)
def test_page_transform_ref_maps_each_page_to_its_own_reference(page_no, expected):
    assert (
        IngestionService._page_transform_ref(
            _context("ref-page-1", "ref-page-2", "ref-page-3"), page_no
        )
        == expected
    )


@pytest.mark.parametrize("page_no", [0, -1, -2, -3, -4, -99])
def test_a_non_positive_page_no_never_borrows_another_pages_reference(page_no):
    """Before N1 this returned ``'ref-page-3'`` for ``page_no=0`` and raised for ``-4``."""
    got = IngestionService._page_transform_ref(
        _context("ref-page-1", "ref-page-2", "ref-page-3"), page_no
    )
    assert got == IDENTITY_REF, "a non-positive page_no must fall back, not wrap"


def test_page_transform_ref_past_the_end_is_identity():
    assert IngestionService._page_transform_ref(_context("ref-page-1"), 2) == IDENTITY_REF


def test_page_transform_ref_without_tokens_is_identity():
    assert IngestionService._page_transform_ref(SimpleNamespace(tokens=()), 1) == IDENTITY_REF


def test_a_token_without_a_reference_falls_back_to_identity():
    assert IngestionService._page_transform_ref(_context(""), 1) == IDENTITY_REF


# -- 3. the upstream refusal this is the backstop for ---------------------------------


@pytest.mark.parametrize("page_no", [0, -1, -7])
def test_ingest_still_refuses_a_non_positive_page_no_before_the_pipeline(
    page_no, app_settings, demo_factory, tmp_path
):
    """The load stage rejects it as ``bad_page_no`` — N1 is the backstop, not the gate.

    Pinned here so the two halves cannot drift: if the upstream validator ever stops
    covering ``page_no < 1``, the indexer fix above is what keeps it from silently
    borrowing another page's evidence.
    """
    service = _service(app_settings, demo_factory, tmp_path)
    outcome = service.ingest(_request(page_no))

    assert outcome.status is None
    assert outcome.batch_id is None
    assert outcome.failed_stage == "load"
    assert outcome.failure_reason == "bad_page_no"
    assert _page_rows(demo_factory) == 0, "a refused request must not write any page row"
