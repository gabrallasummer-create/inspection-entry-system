"""Unit tests for the read-only evidence query service (T11 / T13 / T15 / T16 / T18 / T26).

Everything here is SYNTHETIC and runs against the throw-away database handed out by the
``demo_factory`` fixture. Two properties are asserted repeatedly because they are the
whole point of this service:

* it **reads only** — no business row is written, no failure state back-filled;
* it **leaks nothing** — no ``attempt_token``, no ``storage_prefix``, no absolute path.

Recorded rulings (decided by team-lead, kept here so the contract is not only implied
by assertions):

* **T15 · 0×0 页面口径**：``locatable`` 的语义是「可定位」，判据**只来自字段自身的 bbox**
  （非 null 且非退化），**不看页面尺寸**。页面尺寸属渲染层：``width/height == 0`` 时前端
  以「不渲染 <img>、不计算 scale」表达，即「locatable 但不可见」。查询服务**不**因此把
  ``locatable`` 置 false，也不做任何除零运算。
* **留白（未定义，不作为契约）**：SQLite 把 NaN 写入 REAL 列后读回为 NULL，故 ``bbox_*``
  为 NaN 的框会退化为 ``bbox=null``。这是**已记录的行为**，未经业务确认，本轮不改
  ``evidence_query_service``，也不把它当作已验证正确的契约。
"""

from collections.abc import Callable
from dataclasses import fields
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from src.application.evidence_query_service import (
    BatchView,
    DocumentView,
    EvidenceQueryService,
    FieldView,
    PageView,
    status_label,
)
from src.application.ingest_identity import image_ingest_identity
from src.infrastructure.db.extraction_tables import (
    ExtractedField,
    ScanBatch,
    ScanDocument,
    ScanPage,
)

NOW = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)
DETECTION_DATE = date(2026, 1, 15)

# ORIG-space pixel box on an 800x600 page (§8.3: pixels, never normalised ratios).
PIXEL_BOX = {"x": 100.0, "y": 200.0, "width": 300.0, "height": 150.0, "clipped": False}


def _digest(seed: str) -> str:
    return sha256(seed.encode("utf-8")).hexdigest()


def _field_defaults(page_id: str, field_id: str) -> dict[str, Any]:
    return {
        "id": field_id,
        "page_id": page_id,
        "field_name": "outer_diameter",
        "raw_text": "<0.05",
        "normalized_value": "0.05",
        "unit": "mm",
        "value_qualifier": "<",
        "value_uncertainty": None,
        "uncertainty_invalid": False,
        "confidence": 0.91,
        "bbox_x": PIXEL_BOX["x"],
        "bbox_y": PIXEL_BOX["y"],
        "bbox_width": PIXEL_BOX["width"],
        "bbox_height": PIXEL_BOX["height"],
        "bbox_clipped": False,
        "provider_bbox_raw_x": PIXEL_BOX["x"],
        "provider_bbox_raw_y": PIXEL_BOX["y"],
        "provider_bbox_raw_width": PIXEL_BOX["width"],
        "provider_bbox_raw_height": PIXEL_BOX["height"],
        "provider_bbox_space": "ORIG",
        "transform_ref": "identity",
        "provider": "mock",
        "provider_version": "synthetic-1",
        "source": "table_cell",
        "group_key": "pkg-1",
        "record_no": 1,
        "row_no": 1,
        "col_no": 2,
        "needs_review": False,
        "review_reasons": "[]",
        "anomalies": "[]",
        "suggestions": "[]",
        "model_bound_id": None,
        "model_state": None,
        "model_binding_basis": None,
        "model_template_applied": False,
        "model_evidence": None,
        "model_guard": None,
        "created_at": NOW,
        "updated_at": NOW,
    }


def seed_batch(
    factory: sessionmaker[Session],
    *,
    batch_id: str,
    pages: tuple[dict[str, Any], ...] = (),
    status: str = "reviewing",
    failed_stage: str | None = None,
    failure_reason: str | None = None,
    attempt_count: int = 1,
) -> None:
    """Insert one batch plus its single document (slot 0), pages and fields."""
    with factory() as session:
        session.add(
            ScanBatch(
                id=batch_id,
                source="upload",
                uploaded_by="local-demo",
                file_name="syn-page-1.png",
                file_digest=_digest(batch_id),
                ingest_identity=image_ingest_identity(_digest(batch_id)),
                digest_protocol="page-bundle-v1",
                byte_size=1024,
                page_count=len(pages),
                status=status,
                attempt_count=attempt_count,
                failed_stage=failed_stage,
                failure_reason=failure_reason,
                detection_date=DETECTION_DATE,
                detection_date_source="manual",
                trace_id=f"trace-{batch_id}",
                # Deliberately present in the row: it must never surface in a view.
                attempt_token=f"token-{batch_id}",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        document_id = f"{batch_id}-doc-0"
        session.add(
            ScanDocument(
                id=document_id,
                batch_id=batch_id,
                slot_no=0,
                file_name="syn-page-1.png",
                # Also deliberately present: never exposed on DocumentView.
                storage_prefix=f"{batch_id}/doc-0",
                mime="image/png",
                extension="png",
                byte_size=1024,
                page_count=len(pages),
                digest=_digest(batch_id),
                created_at=NOW,
                updated_at=NOW,
            )
        )
        for spec in pages:
            page_no = spec["page_no"]
            page_id = f"{batch_id}-page-{page_no}"
            orig_rel = f"{batch_id}/doc-0/orig/page-{page_no}.png"
            derived_rel = spec.get("derived_rel")
            session.add(
                ScanPage(
                    id=page_id,
                    document_id=document_id,
                    page_no=page_no,
                    orig_path=orig_rel,
                    page_digest=_digest(orig_rel),
                    byte_size=64,
                    derived_path=derived_rel,
                    derived_digest=None if derived_rel is None else _digest(str(derived_rel)),
                    params_digest=None if derived_rel is None else "pdigest",
                    dpi=300,
                    width=spec.get("width", 800),
                    height=spec.get("height", 600),
                    layout_type="table",
                    transform_ref="identity",
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            for index, overrides in enumerate(spec.get("fields", ())):
                values = _field_defaults(page_id, f"{page_id}-field-{index}")
                values.update(overrides)
                session.add(ExtractedField(**values))
        session.commit()


def _one_page(**overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {"page_no": 1}
    spec.update(overrides)
    return spec


# -- session lifecycle --------------------------------------------------------------


class _SessionSpy:
    """Wraps a real session so the test can see whether ``close()`` happened."""

    def __init__(self, real: Session) -> None:
        self._real = real
        self.closed = False

    def close(self) -> None:
        self.closed = True
        self._real.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class _FailingSession(_SessionSpy):
    """A session whose very first read explodes: the ``finally`` must still close it."""

    def get(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("synthetic database failure")

    def scalars(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("synthetic database failure")


def _spy_factory(
    factory: sessionmaker[Session], *, failing: bool = False
) -> tuple[Callable[[], Any], list[Any]]:
    spies: list[Any] = []

    def make() -> Any:
        real = factory()
        spy: _SessionSpy = _FailingSession(real) if failing else _SessionSpy(real)
        spies.append(spy)
        return spy

    return make, spies


def test_every_read_closes_its_session(demo_factory: sessionmaker[Session]) -> None:
    seed_batch(demo_factory, batch_id="batch-a", pages=(_one_page(fields=({},)),))
    factory, spies = _spy_factory(demo_factory)
    service = EvidenceQueryService(factory)

    assert service.get_batch("batch-a") is not None
    assert service.list_documents("batch-a")
    assert service.list_pages("batch-a")
    assert service.list_fields("batch-a", 1)
    assert service.get_orig_rel_path("batch-a", 1) is not None
    assert service.get_derived_rel_path("batch-a", 1) is None

    # One session per call, and every one of them was closed.
    assert len(spies) == 6
    assert [spy.closed for spy in spies] == [True] * 6


def test_session_is_closed_even_when_the_read_raises(demo_factory: sessionmaker[Session]) -> None:
    seed_batch(demo_factory, batch_id="batch-a", pages=(_one_page(),))
    factory, spies = _spy_factory(demo_factory, failing=True)
    service = EvidenceQueryService(factory)

    with pytest.raises(RuntimeError, match="synthetic database failure"):
        service.get_batch("batch-a")
    with pytest.raises(RuntimeError, match="synthetic database failure"):
        service.list_pages("batch-a")

    assert len(spies) == 2
    assert [spy.closed for spy in spies] == [True] * 2


# -- T11: an unknown batch yields empties, never a fabricated row -------------------


def test_unknown_batch_returns_none_and_empty_tuples(demo_factory: sessionmaker[Session]) -> None:
    seed_batch(demo_factory, batch_id="batch-a", pages=(_one_page(fields=({},)),))
    service = EvidenceQueryService(demo_factory)

    assert service.get_batch("nope") is None
    assert service.list_documents("nope") == ()
    assert service.list_pages("nope") == ()
    assert service.list_fields("nope", 1) == ()
    assert service.get_orig_rel_path("nope", 1) is None
    assert service.get_derived_rel_path("nope", 1) is None


def test_unknown_page_of_a_known_batch_yields_no_fields(
    demo_factory: sessionmaker[Session],
) -> None:
    seed_batch(demo_factory, batch_id="batch-a", pages=(_one_page(fields=({},)),))
    service = EvidenceQueryService(demo_factory)

    assert service.list_fields("batch-a", 9) == ()
    assert service.get_orig_rel_path("batch-a", 9) is None


# -- views carry no token, no prefix, no path ---------------------------------------


def test_views_expose_no_token_prefix_or_absolute_path(demo_factory: sessionmaker[Session]) -> None:
    seed_batch(
        demo_factory,
        batch_id="batch-a",
        pages=(
            _one_page(
                derived_rel="batch-a/doc-0/derived/page-1.pdigest.odigest.png",
                fields=({},),
            ),
        ),
    )
    service = EvidenceQueryService(demo_factory)

    batch = service.get_batch("batch-a")
    assert batch is not None
    assert "attempt_token" not in {field.name for field in fields(BatchView)}
    assert "storage_prefix" not in {field.name for field in fields(DocumentView)}

    document = service.list_documents("batch-a")[0]
    assert not hasattr(document, "storage_prefix")
    assert not hasattr(batch, "attempt_token")

    page = service.list_pages("batch-a")[0]
    assert not hasattr(page, "orig_path")
    assert not hasattr(page, "derived_path")


def test_batch_view_reports_control_state_as_recorded(demo_factory: sessionmaker[Session]) -> None:
    seed_batch(demo_factory, batch_id="batch-a", pages=(_one_page(),))
    service = EvidenceQueryService(demo_factory)

    batch = service.get_batch("batch-a")
    assert batch is not None
    assert batch.batch_id == "batch-a"
    assert batch.trace_id == "trace-batch-a"
    assert batch.status == "reviewing"
    assert batch.page_count == 1
    assert batch.detection_date == DETECTION_DATE
    assert batch.detection_date_source == "manual"
    assert batch.digest_protocol == "page-bundle-v1"
    assert batch.attempt_count == 1


# -- reading never writes (no back-filled failure state) ----------------------------


def test_querying_a_failed_batch_does_not_backfill_anything(
    demo_factory: sessionmaker[Session],
) -> None:
    seed_batch(
        demo_factory,
        batch_id="batch-a",
        pages=(_one_page(fields=({},)),),
        status="failed",
        failed_stage="ocr",
        failure_reason="provider_unavailable",
    )
    service = EvidenceQueryService(demo_factory)

    service.get_batch("batch-a")
    service.list_documents("batch-a")
    service.list_pages("batch-a")
    service.list_fields("batch-a", 1)
    service.get_orig_rel_path("batch-a", 1)

    with demo_factory() as session:
        row = session.get(ScanBatch, "batch-a")
        assert row is not None
        assert row.status == "failed"
        assert row.failed_stage == "ocr"
        assert row.failure_reason == "provider_unavailable"
        assert row.attempt_count == 1
        assert row.attempt_token == "token-batch-a"


# -- T13: a field without a box is not locatable ------------------------------------


def test_missing_bbox_is_not_locatable_and_carries_no_coordinates(
    demo_factory: sessionmaker[Session],
) -> None:
    seed_batch(
        demo_factory,
        batch_id="batch-a",
        pages=(
            _one_page(
                fields=(
                    {
                        "field_name": "unlocated",
                        "bbox_x": None,
                        "bbox_y": None,
                        "bbox_width": None,
                        "bbox_height": None,
                        "provider_bbox_raw_x": None,
                        "provider_bbox_raw_y": None,
                        "provider_bbox_raw_width": None,
                        "provider_bbox_raw_height": None,
                    },
                )
            ),
        ),
    )
    service = EvidenceQueryService(demo_factory)

    view = service.list_fields("batch-a", 1)[0]
    assert view.locatable is False
    assert view.bbox is None
    assert view.provider_bbox_raw is None
    assert view.bbox_space == "ORIG"


def test_degenerate_bbox_stays_auditable_but_is_not_locatable(
    demo_factory: sessionmaker[Session],
) -> None:
    """Zero-area, negative and non-finite boxes: present in the view, never drawable."""
    infinite = float("inf")
    for label, (width, height) in {
        "zero_width": (0.0, 150.0),
        "zero_height": (300.0, 0.0),
        "negative": (-5.0, 150.0),
        "non_finite": (infinite, 150.0),
    }.items():
        batch_id = f"batch-{label}"
        seed_batch(
            demo_factory,
            batch_id=batch_id,
            pages=(_one_page(fields=({"bbox_width": width, "bbox_height": height},)),),
        )
        service = EvidenceQueryService(demo_factory)
        view = service.list_fields(batch_id, 1)[0]
        assert view.locatable is False, label
        # The recorded box is still returned: evidence is never silently dropped.
        assert view.bbox is not None, label


def test_nan_box_survives_only_as_null_and_stays_unlocatable(
    demo_factory: sessionmaker[Session],
) -> None:
    """Documented SQLite behaviour: NaN round-trips as NULL, so the box disappears.

    Either way the outcome required by §8.4 is the same — nothing is drawn.
    """
    seed_batch(
        demo_factory,
        batch_id="batch-nan",
        pages=(_one_page(fields=({"bbox_width": float("nan")},)),),
    )
    service = EvidenceQueryService(demo_factory)

    view = service.list_fields("batch-nan", 1)[0]
    assert view.locatable is False


# -- T15: bbox is ORIG pixels, and a zero-size page never divides -------------------


def test_bbox_is_reported_in_orig_pixels(demo_factory: sessionmaker[Session]) -> None:
    seed_batch(demo_factory, batch_id="batch-a", pages=(_one_page(fields=({},)),))
    service = EvidenceQueryService(demo_factory)

    page = service.list_pages("batch-a")[0]
    view = service.list_fields("batch-a", 1)[0]
    assert (page.width, page.height) == (800, 600)
    assert view.locatable is True
    assert view.bbox == PIXEL_BOX
    assert view.bbox_space == "ORIG"
    # Not normalised: a ratio would have been 0.125 / 0.333 / 0.375 / 0.25.
    assert view.bbox is not None
    assert view.bbox["x"] != PIXEL_BOX["x"] / page.width
    assert view.provider_bbox_raw == {
        "x": PIXEL_BOX["x"],
        "y": PIXEL_BOX["y"],
        "width": PIXEL_BOX["width"],
        "height": PIXEL_BOX["height"],
    }


def test_zero_size_page_never_divides_and_is_flagged(demo_factory: sessionmaker[Session]) -> None:
    """§8.4 case ③: no scale is computable, so nothing may be drawn.

    The service exposes the true ``width``/``height`` (0) instead of raising, and the
    drawing gate a consumer must apply is ``locatable and width > 0 and height > 0``.
    """
    seed_batch(
        demo_factory, batch_id="batch-a", pages=(_one_page(width=0, height=0, fields=({},)),)
    )
    service = EvidenceQueryService(demo_factory)

    page = service.list_pages("batch-a")[0]
    view = service.list_fields("batch-a", 1)[0]
    assert (page.width, page.height) == (0, 0)
    # The field's own box is still valid — the blocker is the page, not the box.
    assert view.locatable is True
    gate = view.locatable and page.width > 0 and page.height > 0
    assert gate is False


# -- T16: numeric evidence keeps its text form --------------------------------------


def test_text_semantics_are_preserved_verbatim(demo_factory: sessionmaker[Session]) -> None:
    seed_batch(
        demo_factory,
        batch_id="batch-a",
        pages=(
            _one_page(
                fields=(
                    {
                        "field_name": "below_limit",
                        "raw_text": "<0.05",
                        "normalized_value": "0.05",
                        "value_qualifier": "<",
                        "value_uncertainty": None,
                    },
                    {
                        "field_name": "measured",
                        "raw_text": "12.5±0.1",
                        "normalized_value": "12.5",
                        "value_qualifier": "none",
                        "value_uncertainty": "0.1",
                    },
                    {
                        "field_name": "trailing_zeros",
                        "raw_text": "0.050",
                        "normalized_value": "0.050",
                        "value_qualifier": "none",
                    },
                )
            ),
        ),
    )
    service = EvidenceQueryService(demo_factory)
    below, measured, trailing = service.list_fields("batch-a", 1)

    assert below.raw_text == "<0.05"
    assert below.normalized_value == "0.05"
    assert below.value_qualifier == "<"
    # "<0.05" must never degrade into the bare number 0.05: the qualifier stays.
    assert isinstance(below.normalized_value, str)
    assert below.value_qualifier != "none"

    assert measured.raw_text == "12.5±0.1"
    assert measured.normalized_value == "12.5"
    assert measured.value_uncertainty == "0.1"
    assert measured.value_qualifier == "none"
    assert isinstance(measured.value_uncertainty, str)

    # A float round-trip would have collapsed this to "0.05".
    assert trailing.normalized_value == "0.050"


def test_json_text_columns_become_tuples(demo_factory: sessionmaker[Session]) -> None:
    seed_batch(
        demo_factory,
        batch_id="batch-a",
        pages=(
            _one_page(
                fields=(
                    {
                        "needs_review": True,
                        "review_reasons": '["low_confidence", "bbox_degenerate"]',
                        "anomalies": '["out_of_range"]',
                        "suggestions": '["check_unit"]',
                    },
                    {"review_reasons": "not-json", "anomalies": "[]", "suggestions": "[]"},
                )
            ),
        ),
    )
    service = EvidenceQueryService(demo_factory)
    first, second = service.list_fields("batch-a", 1)

    assert first.review_reasons == ("low_confidence", "bbox_degenerate")
    assert first.anomalies == ("out_of_range",)
    assert first.suggestions == ("check_unit",)
    # Unparsable text degrades to empty, it never raises and never leaks the raw text
    # of an arbitrary column.
    assert second.review_reasons == ()


def test_page_counts_split_total_and_review(demo_factory: sessionmaker[Session]) -> None:
    seed_batch(
        demo_factory,
        batch_id="batch-a",
        pages=(_one_page(fields=({}, {"needs_review": True}, {"needs_review": False})),),
    )
    service = EvidenceQueryService(demo_factory)

    page = service.list_pages("batch-a")[0]
    assert page.field_count == 3
    assert page.review_field_count == 1
    assert page.has_orig is True
    assert page.has_derived is False


# -- T18 / T26 ----------------------------------------------------------------------


def test_batches_cannot_reach_each_others_rows(demo_factory: sessionmaker[Session]) -> None:
    seed_batch(
        demo_factory,
        batch_id="batch-a",
        pages=(
            _one_page(
                page_no=1,
                derived_rel="batch-a/doc-0/derived/page-1.pd.od.png",
                fields=({"field_name": "a_only"},),
            ),
        ),
    )
    seed_batch(
        demo_factory,
        batch_id="batch-b",
        pages=(_one_page(page_no=1, fields=({"field_name": "b_only"},)),),
    )
    service = EvidenceQueryService(demo_factory)

    pages_a = service.list_pages("batch-a")
    pages_b = service.list_pages("batch-b")
    assert [page.page_id for page in pages_a] == ["batch-a-page-1"]
    assert [page.page_id for page in pages_b] == ["batch-b-page-1"]

    fields_a = service.list_fields("batch-a", 1)
    fields_b = service.list_fields("batch-b", 1)
    assert [field.field_name for field in fields_a] == ["a_only"]
    assert [field.field_name for field in fields_b] == ["b_only"]
    assert {field.field_id for field in fields_a}.isdisjoint({f.field_id for f in fields_b})

    assert service.get_orig_rel_path("batch-b", 1) == "batch-b/doc-0/orig/page-1.png"
    assert service.get_derived_rel_path("batch-a", 1) == "batch-a/doc-0/derived/page-1.pd.od.png"
    assert service.get_derived_rel_path("batch-b", 1) is None


def test_derived_accessor_returns_only_the_recorded_path(
    demo_factory: sessionmaker[Session],
) -> None:
    recorded = "batch-a/doc-0/derived/page-1.pdigest.odigest.png"
    seed_batch(
        demo_factory,
        batch_id="batch-a",
        pages=(_one_page(page_no=1, derived_rel=recorded), _one_page(page_no=2)),
    )
    service = EvidenceQueryService(demo_factory)

    assert service.get_derived_rel_path("batch-a", 1) == recorded
    assert service.get_derived_rel_path("batch-a", 2) is None
    # No directory or enumeration helper: the only path-shaped accessors are the two
    # recorded-path getters.
    public = [name for name in dir(service) if not name.startswith("_")]
    assert public == [
        "get_batch",
        "get_derived_rel_path",
        "get_orig_rel_path",
        "list_batches",
        "list_documents",
        "list_fields",
        "list_pages",
    ]


def test_status_label_buckets_follow_the_display_contract() -> None:
    assert status_label("uploaded") == "processing"
    assert status_label("preprocessing") == "processing"
    assert status_label("ocr") == "processing"
    assert status_label("reviewing") == "reviewing"
    assert status_label("done") == "done"
    assert status_label("failed") == "failed"
    # An unknown value never claims completion.
    assert status_label("whatever") == "processing"


def test_view_types_are_the_documented_ones(demo_factory: sessionmaker[Session]) -> None:
    seed_batch(demo_factory, batch_id="batch-a", pages=(_one_page(fields=({},)),))
    service = EvidenceQueryService(demo_factory)

    assert isinstance(service.get_batch("batch-a"), BatchView)
    assert isinstance(service.list_documents("batch-a")[0], DocumentView)
    assert isinstance(service.list_pages("batch-a")[0], PageView)
    assert isinstance(service.list_fields("batch-a", 1)[0], FieldView)
