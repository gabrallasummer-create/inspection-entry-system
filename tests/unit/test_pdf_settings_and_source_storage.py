"""A3 (settings) + A4 (``write_source``) contract tests for M3-b1.

A3 is configuration-only, so what matters here is that every budget is observable and
fail-closed, and that adding them did not quietly move an existing M3-a2 default.

A4 is the D6-1 storage role. The load-bearing property is not "a file got written" but
that the file is **registered in the manifest**: ``verify_manifest`` reports any file
under the batch directory that the manifest does not list as ``unregistered_file`` and
makes the report incomplete (measured in scope §5.14). Every path must be under
``tmp_path``; ``var/storage`` is never touched.
"""

import concurrent.futures
from dataclasses import replace

import pytest
from pydantic import ValidationError

from config.settings import Settings
from src.application.ingestion_service import DEFAULT_SKIP_DPI, IngestionService, _StageContext
from src.domain.extraction.transform import IDENTITY_REF
from src.domain.extraction.types import BBoxSpace, OcrResult
from src.infrastructure.storage.local_storage import (
    ROLE_SOURCE,
    SOURCE_EXTENSIONS,
    SOURCE_PAGE_NO,
    LocalStorage,
    PathEscapeError,
    SourceExtensionError,
    StorageError,
)

# A hand-written minimal single-page PDF: enough structure for pypdfium2 to open it, but
# this test never renders it — it only exercises the storage role.
SYNTHETIC_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
    b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>\nendobj\n"
    b"trailer\n<< /Root 1 0 R >>\n"
)

BATCH = "synth-batch-1"


def _ocr_result(page_no: int, transform_ref: str) -> OcrResult:
    """Minimal provider output for one page; only ``transform_ref`` matters here."""
    return OcrResult(
        page_no=page_no,
        tokens=(),
        provider="synthetic",
        provider_version="1",
        bbox_space=BBoxSpace.ORIG,
        transform_ref=transform_ref,
    )


@pytest.fixture
def storage(tmp_path) -> LocalStorage:
    return LocalStorage(tmp_path / "storage")


# -- A3: configuration ----------------------------------------------------------------


def test_pdf_capability_is_off_by_default() -> None:
    """The PDF path must not silently become reachable by installing an extra dependency."""
    assert Settings(app_env="test").pdf_ingest_enabled is False


def test_b2_render_budgets_take_their_approved_values() -> None:
    settings = Settings(app_env="test")
    assert settings.pdf_render_dpi == 150
    assert settings.pdf_render_max_dpi == 300
    assert settings.pdf_max_page_pixels == 20_000_000
    assert settings.pdf_max_document_bitmap_bytes == 128 * 1024 * 1024
    assert settings.pdf_page_render_timeout_seconds == 5.0
    assert settings.pdf_document_render_timeout_seconds == 60.0


def test_default_dpi_sits_below_the_preprocess_skip_threshold() -> None:
    """§5.12: at the default DPI a PDF batch must NOT skip the preprocess stage."""
    assert Settings(app_env="test").pdf_render_dpi < DEFAULT_SKIP_DPI
    # The configurable ceiling is allowed to reach the threshold; only the default matters.
    assert Settings(app_env="test").pdf_render_max_dpi >= DEFAULT_SKIP_DPI


def test_existing_image_side_defaults_did_not_move() -> None:
    """A3 must add fields, never rewrite agreed M3-a2 values."""
    settings = Settings(app_env="test")
    assert settings.ingestion_max_pages == 200
    assert settings.ingestion_max_file_bytes == 50_000_000
    assert settings.ingestion_allowed_extensions == ("png", "jpg", "jpeg", "tif")
    assert settings.ingestion_max_batch_attempts == 2
    assert settings.ingestion_max_stage_attempts == 2


def test_budgets_are_reachable_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("PDF_INGEST_ENABLED", "true")
    monkeypatch.setenv("PDF_RENDER_DPI", "200")
    monkeypatch.setenv("PDF_MAX_DOCUMENT_BITMAP_BYTES", "4096")
    settings = Settings(app_env="test")
    assert settings.pdf_ingest_enabled is True
    assert settings.pdf_render_dpi == 200
    assert settings.pdf_max_document_bitmap_bytes == 4096


@pytest.mark.parametrize(
    "values",
    [
        {"pdf_render_dpi": 600},  # above PDF_RENDER_MAX_DPI
        {"pdf_render_dpi": 71},  # below the documented floor
        {"pdf_max_page_pixels": 0},
        {"pdf_max_document_bitmap_bytes": 0},
        {"pdf_page_render_timeout_seconds": 0},
        {"pdf_document_render_timeout_seconds": -1},
    ],
)
def test_bad_budget_configuration_fails_closed(values) -> None:
    with pytest.raises(ValidationError):
        Settings(app_env="test", **values)


def test_dpi_ceiling_is_the_single_source_of_truth() -> None:
    """Raising the ceiling must be enough; the pair is validated together, not hardcoded."""
    settings = Settings(app_env="test", pdf_render_max_dpi=600, pdf_render_dpi=400)
    assert settings.pdf_render_dpi == 400
    with pytest.raises(ValueError, match="exceeds PDF_RENDER_MAX_DPI"):
        Settings(app_env="test", pdf_render_max_dpi=300, pdf_render_dpi=400)


# -- A4: write_source -----------------------------------------------------------------


def test_write_source_stores_under_a_digest_keyed_path(storage: LocalStorage) -> None:
    stored = storage.write_source(BATCH, "pdf", SYNTHETIC_PDF)
    assert stored.role == ROLE_SOURCE
    assert stored.reused is False
    assert stored.byte_size == len(SYNTHETIC_PDF)
    assert stored.rel_path == f"{BATCH}/source/{stored.content_digest}.pdf"
    assert storage.read_file(stored.rel_path) == SYNTHETIC_PDF


def test_write_source_registers_in_the_manifest(storage: LocalStorage) -> None:
    """The §5.14 property: a source file must never be an unregistered file."""
    stored = storage.write_source(BATCH, "pdf", SYNTHETIC_PDF)
    read = storage.read_manifest(BATCH)
    assert len(read.records) == 1
    record = read.records[0]
    assert record.role == ROLE_SOURCE
    assert record.rel_path == stored.rel_path
    assert record.content_digest == stored.content_digest
    assert record.params_digest is None  # the source is nobody's derived output
    assert record.page_no == 0  # whole-document sentinel, not page zero
    report = storage.verify_manifest(BATCH)
    assert report.complete, report.issues
    assert report.issues == ()


def test_same_source_twice_is_a_reuse_not_a_duplicate(storage: LocalStorage) -> None:
    first = storage.write_source(BATCH, "pdf", SYNTHETIC_PDF)
    second = storage.write_source(BATCH, "pdf", SYNTHETIC_PDF)
    assert second.reused is True
    assert second.rel_path == first.rel_path
    assert len(storage.read_manifest(BATCH).records) == 1
    assert storage.verify_manifest(BATCH).complete


def test_a_different_source_gets_its_own_path_and_record(storage: LocalStorage) -> None:
    other = SYNTHETIC_PDF + b"\n% another synthetic revision\n"
    first = storage.write_source(BATCH, "pdf", SYNTHETIC_PDF)
    second = storage.write_source(BATCH, "pdf", other)
    assert first.rel_path != second.rel_path
    assert len(storage.read_manifest(BATCH).records) == 2
    assert storage.verify_manifest(BATCH).complete


def test_pages_and_source_coexist_without_confusing_the_manifest(
    storage: LocalStorage,
) -> None:
    """The source role must not collide with the per-page roles in one batch."""
    page = storage.write_orig(BATCH, 0, 1, "png", b"AB")
    source = storage.write_source(BATCH, "pdf", SYNTHETIC_PDF)
    assert page.rel_path != source.rel_path
    roles = {record.role for record in storage.read_manifest(BATCH).records}
    assert roles == {ROLE_SOURCE, "orig"}
    assert storage.verify_manifest(BATCH).complete


@pytest.mark.parametrize("extension", ["png", "", "PDF", "pdfx"])
def test_only_the_registered_source_extension_is_accepted(
    storage: LocalStorage, extension: str
) -> None:
    assert extension not in SOURCE_EXTENSIONS
    with pytest.raises(SourceExtensionError):
        storage.write_source(BATCH, extension, SYNTHETIC_PDF)
    assert not storage.exists(f"{BATCH}/source")


def test_source_bytes_are_never_written_through_the_page_role(storage: LocalStorage) -> None:
    """§5.14 prohibition made testable: no source bytes may live at an ``orig`` path."""
    stored = storage.write_source(BATCH, "pdf", SYNTHETIC_PDF)
    assert "/source/" in stored.rel_path
    assert not stored.rel_path.endswith((".png", ".jpg", ".jpeg", ".tif"))


# -- behaviours pinned after independent verification ---------------------------------
#
# The items below are behaviours an independent review probed and found unspecified. None
# of them is blocked; the point is to make the *current* behaviour explicit so a later
# change has to announce itself.


def test_an_empty_source_is_stored_as_is(storage: LocalStorage) -> None:
    """Storage stores bytes; deciding that a PDF may be empty happens before it gets here.

    §5.4/§5.7 put pre-ingest validation ahead of any write, so by the time
    ``write_source`` runs the source has already parsed and rendered. The layer therefore
    deliberately does not duplicate that validation — it is not a format validator.
    """
    stored = storage.write_source(BATCH, "pdf", b"")
    assert stored.byte_size == 0
    assert storage.read_file(stored.rel_path) == b""
    assert storage.verify_manifest(BATCH).complete


@pytest.mark.parametrize("batch_id", ["../escape", "/abs", "..", "", "a/../../b", "//double"])
def test_a_batch_id_that_escapes_the_root_is_refused(storage: LocalStorage, batch_id: str) -> None:
    with pytest.raises(PathEscapeError):
        storage.write_source(batch_id, "pdf", SYNTHETIC_PDF)
    if storage.root.exists():
        assert not any(storage.root.iterdir()), "nothing may escape the storage root"


def test_a_tampered_source_is_reported_and_not_silently_accepted(storage: LocalStorage) -> None:
    stored = storage.write_source(BATCH, "pdf", SYNTHETIC_PDF)
    (storage.root / stored.rel_path).write_bytes(b"tampered")
    report = storage.verify_manifest(BATCH)
    assert not report.complete
    assert [issue.kind for issue in report.issues] == ["digest_mismatch"]


def test_concurrent_first_writes_may_duplicate_manifest_lines_but_stay_verifiable(
    storage: LocalStorage,
) -> None:
    """``_append_manifest`` is read-then-append, so racing writers can each append a line.

    Pinned deliberately: duplicate lines for one path are identical (same path ⇒ same
    digest) and ``verify_manifest`` de-duplicates on ``rel_path``, so the report stays
    complete. Improving this belongs to the storage layer as a whole, not to the source
    role, so the behaviour is recorded rather than silently changed.
    """
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(storage.write_source, BATCH, "pdf", SYNTHETIC_PDF) for _ in range(8)]
        landed: list = []
        refusals = 0
        for future in futures:
            try:
                landed.append(future.result())
            except StorageError:
                # Documented consequence of create-then-write not being atomic: a loser
                # can read the winner's file while it is still empty and see a different
                # digest (PathConflictError). It writes nothing of its own, so it leaves
                # no residue. Which loser trips over which interleave is timing-dependent,
                # so every interleaving is tolerated here — what must hold is the state.
                refusals += 1
    assert landed, "at least one writer must land the file"
    assert sum(1 for stored in landed if not stored.reused) == 1, "exactly one real write"
    records = storage.read_manifest(BATCH).records
    rel_paths = {record.rel_path for record in records}
    assert len(rel_paths) == 1, "still exactly one registered path"
    if len(records) > 1:
        assert len({record.content_digest for record in records}) == 1, (
            "duplicate lines, if any, carry the same digest"
        )
    assert storage.verify_manifest(BATCH).complete
    # Losers never wrote anything, so their refusal leaves no unregistered file behind.
    assert len(landed) + refusals == 8


def test_page_zero_is_only_ever_the_source_and_never_a_page(storage: LocalStorage) -> None:
    """Two records can share ``page_no == 0``; only ``role`` tells them apart."""
    storage.write_orig(BATCH, 0, 0, "png", b"AB")  # page_no=0 is legal for the page role
    storage.write_source(BATCH, "pdf", SYNTHETIC_PDF)
    zero_pages = [r.role for r in storage.read_manifest(BATCH).records if r.page_no == 0]
    assert sorted(zero_pages) == ["orig", ROLE_SOURCE]
    # A consumer must therefore discriminate on role, never on page_no.
    assert SOURCE_PAGE_NO == 0


def test_feeding_page_zero_into_page_indexing_no_longer_binds_the_last_page() -> None:
    """N1, now CLOSED — this is the hazard site where it was first documented.

    ``_page_transform_ref`` indexes ``tokens[page_no - 1]``, so page 0 used to evaluate to
    ``tokens[-1]`` — the LAST page — with no error at all, and a large negative raised
    ``IndexError``. This test originally asserted that unfixed behaviour to keep the trap
    visible; the lookup is now bounded at both ends by ``_at_1based``, so it asserts the
    fixed behaviour instead. ``SOURCE_PAGE_NO`` (0) is still perfectly legal for a storage
    manifest record — see the test above — which is exactly why the indexer, not the
    caller, has to reject it. Broader coverage lives in
    ``tests/contract/test_m3b1_n1_page_no_bound.py``.
    """
    context = _StageContext(
        request=None,  # type: ignore[arg-type]  # none of these five are read here
        bundle=None,  # type: ignore[arg-type]
        file_digest="",
        batch_id="",
        slot_no=0,
    )
    context = replace(context, tokens=tuple(_ocr_result(n, f"t-{n}") for n in (1, 2, 3)))
    transform = IngestionService._page_transform_ref  # the page-oriented lookup under test
    assert transform(context, 1) == "t-1"
    # A non-positive page_no must fall back to the identity transform, never wrap.
    assert transform(context, SOURCE_PAGE_NO) == IDENTITY_REF  # was "t-3" before the fix
    assert transform(context, -1) == IDENTITY_REF
    assert transform(context, -4) == IDENTITY_REF  # was IndexError before the fix
