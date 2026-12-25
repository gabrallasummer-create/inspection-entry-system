"""M3-b1 single-PDF upload mode: the HTTP entry contract (scope §5.1 / §5.9 / D7).

Harness note — how the capability gets enabled
----------------------------------------------
Two ways were available: flip ``client.app.state.resources.settings.pdf_ingest_enabled``
in place, or build a **separate application** whose ``Settings`` carry the override. This
file uses the second, via the ``pdf_client`` factory below. Chosen because the capability
is genuinely a *start-time* setting (it gates whether the route will even plan a PDF), so
building an app per configuration exercises the real composition path
``Settings -> build_resources -> route`` and makes each test declare its own configuration
explicitly instead of relying on mutation order. The cost is a second engine over the same
throw-away SQLite file, which is harmless for SQLite.

Every refusal below is asserted twice: on the HTTP shape **and** on "zero residue" — no
batch row and no file — mirroring ``tests/contract/test_upload_api.py``'s ``_Refused``
pattern (reimplemented here rather than imported, so that file stays untouched).
"""

import base64
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path

import pytest
from conftest import authenticated_client
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from config.settings import Settings
from src.api import pdf_upload as pdf_upload_module
from src.application.ingestion_service import DEFAULT_SKIP_DPI
from src.infrastructure.db.extraction_tables import ScanBatch, ScanDocument, ScanPage
from src.infrastructure.ocr.synthetic_pages import page_bytes
from src.infrastructure.pdf.pdf_renderer import (
    PdfBudgetExceeded,
    PdfEncryptedError,
    PdfMalformedError,
    PdfPageLimitExceeded,
    PdfRenderTimeout,
)
from src.infrastructure.pdf.render_params import RenderParams
from src.infrastructure.pdf.synthetic_pdfs import all_documents, digest_of, pdf_bytes
from src.infrastructure.storage.local_storage import ROLE_SOURCE, LocalStorage

DETECTION_DATE = "2026-01-15"
UPLOADS_URL = "/api/v1/uploads"

PDF_3 = "SYNTHETIC-PDF-3"

PAGE_1 = "SYNTHETIC-PAGE-1"
PAGE_2 = "SYNTHETIC-PAGE-2"

# Measured, not assumed (tests/contract/test_pdf_renderer.py GOLDEN_A4_150DPI + the
# renderer module docstring): a 595 x 842 pt A4 page renders to ceil(595*150/72) x
# ceil(842*150/72) = 1240 x 1755 px, and page 2 of SYNTHETIC-PDF-3 carries /Rotate 90 so
# PDFium hands back the transposed box.
PORTRAIT = (1240, 1755)
LANDSCAPE = (1755, 1240)

# DPI deliberately below DEFAULT_SKIP_DPI (300) so the preprocess stage still runs.
OTHER_DPI = 200

# Any byte string that is a PDF by magic but is not in the registry.
UNREGISTERED_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
    b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>\nendobj\n"
    b"trailer\n<< /Root 1 0 R >>\n"
)


# -- fixtures -----------------------------------------------------------------------


@pytest.fixture
def pdf_client(app_settings: Settings):
    """Factory of TestClients over the same throw-away DB/storage, with PDF mode on.

    Overrides are applied with ``model_copy``. Each client is entered as a context manager
    so its ``lifespan`` really runs (that is what builds the resources the route reads),
    and every one is closed again when the test ends.
    """
    stack = ExitStack()

    def build(**overrides: object) -> TestClient:
        settings = app_settings.model_copy(update={"pdf_ingest_enabled": True, **overrides})
        client = authenticated_client(settings)
        return stack.enter_context(client)

    try:
        yield build
    finally:
        stack.close()


# -- helpers ------------------------------------------------------------------------


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _pdf_page(key: str = PDF_3, file_name: str = "report.pdf") -> dict[str, object]:
    return {"file_name": file_name, "data_base64": _b64(pdf_bytes(key))}


def _post_pdf(client, *, pages=None, detection_date: str | None = DETECTION_DATE, **extra: object):
    payload: dict[str, object] = {}
    if detection_date is not None:
        payload["detection_date"] = detection_date
    payload["pages"] = [_pdf_page()] if pages is None else list(pages)
    payload.update(extra)
    return client.post(UPLOADS_URL, json=payload)


def _storage_of(client: TestClient) -> LocalStorage:
    """The very ``LocalStorage`` instance serving this client — never a second guess."""
    storage: LocalStorage = client.app.state.resources.storage
    return storage


def _storage_root(client: TestClient) -> Path:
    return Path(_storage_of(client).root)


def _batch_count(factory: sessionmaker[Session]) -> int:
    with factory() as session:
        return int(session.scalar(select(func.count()).select_from(ScanBatch)) or 0)


def _batch_ids(factory: sessionmaker[Session]) -> set[str]:
    with factory() as session:
        return set(session.scalars(select(ScanBatch.id)).all())


def _storage_files(root: Path) -> set[str]:
    if not root.exists():
        return set()
    return {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()}


class _Refused:
    """Snapshot of the two places a refused upload must not have touched.

    Local copy of the pattern in ``tests/contract/test_upload_api.py``.
    """

    def __init__(self, factory: sessionmaker[Session], storage: Path) -> None:
        self.batches = _batch_ids(factory)
        self.count = _batch_count(factory)
        self.files = _storage_files(storage)

    def assert_untouched(self, factory: sessionmaker[Session], storage: Path) -> None:
        assert _batch_ids(factory) == self.batches, "a batch row was written"
        assert _batch_count(factory) == self.count
        assert _storage_files(storage) == self.files, "a file was written"


def _refused(factory: sessionmaker[Session], storage: Path) -> _Refused:
    return _Refused(factory, storage)


def _batch_row(factory: sessionmaker[Session], batch_id: str) -> ScanBatch:
    with factory() as session:
        row = session.get(ScanBatch, batch_id)
        assert row is not None
        return row


def _page_dpi(factory: sessionmaker[Session], batch_id: str) -> dict[int, int | None]:
    """``{page_no: dpi}`` of every stored page of a batch, read from ``scan_page``."""
    with factory() as session:
        rows = session.execute(
            select(ScanPage.page_no, ScanPage.dpi)
            .join(ScanDocument, ScanPage.document_id == ScanDocument.id)
            .where(ScanDocument.batch_id == batch_id)
        ).all()
    return {page_no: dpi for page_no, dpi in rows}


# -- 1. the capability is off by default --------------------------------------------


def test_pdf_is_refused_when_the_capability_is_disabled(api_client, demo_factory, app_settings):
    """Default settings: a PDF is still refused, and the refusal still says why."""
    before = _refused(demo_factory, Path(app_settings.storage_local_path))

    response = _post_pdf(api_client)

    assert response.status_code == 415, response.text
    body = response.json()
    assert body["code"] == "UNSUPPORTED_INPUT"
    assert body["detail"] == "pdf_pagination"
    # The hint is user-visible and this round changed it (from the image-path wording
    # "PDF 分页未实现" to "PDF 摄入未启用"), so it is pinned here rather than left to
    # drift silently: nothing else in the suite asserts it.
    assert body["hint"] == "PDF 摄入未启用，请改用已注册的合成 PNG 演示页"
    before.assert_untouched(demo_factory, Path(app_settings.storage_local_path))


# -- 2. happy path: one registered PDF -> its pages, in order, with real geometry -----


def test_registered_pdf_uploads_all_its_pages_with_measured_geometry(
    pdf_client, demo_factory, app_settings
):
    client = pdf_client()
    response = _post_pdf(client, pages=[_pdf_page(PDF_3, "three-pages.pdf")])

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["batch_id"]
    assert body["reused"] is False
    # A successful ingestion reaches a terminal non-failed status. Which one exactly is
    # decided by the frozen pipeline (the mock provider returns its fallback token set for
    # a rendered page, so nothing binds a model and the batch lands in review).
    # The ingestion succeeded (201, terminal, never ``failed``). It lands in ``reviewing``
    # — and that is NOT a property of the PDF path. ``_is_clean()`` needs a bound model, a
    # fully consumed template, a non-unknown layout and no residual ``not_validated``; the
    # frozen ``model_field_template`` schema has no ``range_min`` / ``range_max``, so
    # ``done`` is unreachable for a synthetic batch of *any* kind. Authoritative statement:
    # ``test_ingestion_pipeline.py::test_t2a_happy_path_is_reviewing_with_template_
    # partially_consumed``. Re-measured for this path: registering OCR fixtures for the
    # rendered pages' image_ref does not move it to ``done`` either — do not "fix" this
    # assertion by adding mock fixtures.
    assert body["status"] == "reviewing"
    assert body["failed_stage"] is None and body["failure_reason"] is None

    pages = body["pages"]
    assert len(pages) == 3, "every page of the source must appear exactly once, in order"
    assert [page["page_no"] for page in pages] == [1, 2, 3]
    geometry = [(page["width"], page["height"]) for page in pages]
    assert geometry == [PORTRAIT, LANDSCAPE, PORTRAIT], (
        "page 2 carries /Rotate 90, so PDFium returns the transposed raster"
    )
    assert _batch_count(demo_factory) == 1


# -- 3. exactly one item ------------------------------------------------------------


def test_two_pdfs_in_one_request_are_refused(pdf_client, demo_factory):
    client = pdf_client()
    before = _refused(demo_factory, _storage_root(client))

    response = _post_pdf(
        client,
        pages=[_pdf_page(PDF_3, "a.pdf"), _pdf_page("SYNTHETIC-PDF-1", "b.pdf")],
    )

    assert response.status_code == 415, response.text
    body = response.json()
    assert body["code"] == "UNSUPPORTED_INPUT"
    assert body["detail"] == "pdf_single_item_only"
    before.assert_untouched(demo_factory, _storage_root(client))


def test_a_pdf_cannot_be_mixed_with_an_image_page(pdf_client, demo_factory):
    """Mode is chosen from the bytes: PDF magic anywhere in the bundle means "PDF mode"."""
    client = pdf_client()
    before = _refused(demo_factory, _storage_root(client))

    response = _post_pdf(
        client,
        pages=[
            _pdf_page(PDF_3, "a.pdf"),
            {
                "file_name": "synthetic-page-1.png",
                "data_base64": _b64(page_bytes("SYNTHETIC-PAGE-1")),
            },
        ],
    )

    assert response.status_code == 415, response.text
    body = response.json()
    assert body["code"] == "UNSUPPORTED_INPUT"
    assert body["detail"] == "pdf_single_item_only"
    before.assert_untouched(demo_factory, _storage_root(client))


# -- 4. the registry gate runs before rendering --------------------------------------


def test_unregistered_pdf_bytes_are_refused(pdf_client, demo_factory, monkeypatch):
    """Registered fixtures only — and refused *before* anything is rendered.

    The call counter is the load-bearing part of this test. ``UNREGISTERED_PDF`` is a
    perfectly renderable document (measured: 1 page, 417 x 417 px at 150 DPI), so a gate
    that ran *after* rendering would still answer 415 with the same code and the same zero
    residue. Asserting "the renderer was never called" is what actually pins the ordering.
    """
    client = pdf_client()
    before = _refused(demo_factory, _storage_root(client))
    registered = {document.source_digest for document in all_documents()}
    assert digest_of(UNREGISTERED_PDF) not in registered, "fixture must really be unregistered"

    calls: list[bytes] = []
    real_render = pdf_upload_module.render_document

    def counting(data: bytes, params: object = None, budgets: object = None, **kwargs: object):
        calls.append(data)
        return real_render(data, params, budgets, **kwargs)

    monkeypatch.setattr(pdf_upload_module, "render_document", counting)

    response = _post_pdf(
        client,
        pages=[{"file_name": "handmade.pdf", "data_base64": _b64(UNREGISTERED_PDF)}],
    )

    assert response.status_code == 415, response.text
    assert response.json()["code"] == "SYNTHETIC_FIXTURE_REQUIRED"
    assert calls == [], "the registry gate must run before the renderer is ever called"
    before.assert_untouched(demo_factory, _storage_root(client))


# -- 5. the batch keeps the *uploaded* file name -------------------------------------


def test_batch_file_name_is_the_uploaded_pdf_name(pdf_client, demo_factory):
    client = pdf_client()

    response = _post_pdf(client, pages=[_pdf_page(PDF_3, "line-3-report.pdf")])
    assert response.status_code == 201, response.text

    row = _batch_row(demo_factory, response.json()["batch_id"])
    # Not a rendered page name, and not the fixture key: what the client actually sent.
    assert row.file_name == "line-3-report.pdf"


# -- 6. provenance is computed by the server -----------------------------------------


def test_provenance_digests_are_server_computed(pdf_client, demo_factory, app_settings):
    client = pdf_client()
    data = pdf_bytes(PDF_3)

    response = _post_pdf(client, pages=[_pdf_page(PDF_3, "report.pdf")])
    assert response.status_code == 201, response.text

    row = _batch_row(demo_factory, response.json()["batch_id"])
    # Never echo a client value: both are recomputed from what actually arrived.
    assert row.source_digest == sha256(data).hexdigest() == digest_of(data)
    assert row.render_params_digest == RenderParams(dpi=app_settings.pdf_render_dpi).digest()
    assert row.source_digest is not None
    assert row.render_params_digest is not None


@pytest.mark.parametrize("field", ["source_digest", "render_params_digest"])
def test_client_declared_provenance_is_refused(pdf_client, demo_factory, field):
    """Cross-reference: the other trusted-field refusals live in
    ``tests/contract/test_upload_api.py::test_client_supplied_trusted_bundle_fields_
    are_refused``; the two provenance fields were NOT in its parameter list, so they are
    pinned here instead of duplicated there."""
    client = pdf_client()
    declared = sha256(pdf_bytes(PDF_3)).hexdigest()

    response = _post_pdf(client, **{field: declared})

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "UNKNOWN_TRUSTED_FIELD"
    assert _batch_count(demo_factory) == 0


# -- 7. the source document is stored, and registered --------------------------------


def test_source_file_is_stored_under_a_digest_keyed_path_and_manifested(pdf_client, demo_factory):
    client = pdf_client()
    data = pdf_bytes(PDF_3)

    response = _post_pdf(client, pages=[_pdf_page(PDF_3, "report.pdf")])
    assert response.status_code == 201, response.text

    batch_id = response.json()["batch_id"]
    source_digest = digest_of(data)
    storage = _storage_of(client)
    rel_path = f"{batch_id}/source/{source_digest}.pdf"
    assert storage.exists(rel_path), "the uploaded source itself must be kept"
    assert (Path(storage.root) / rel_path).read_bytes() == data

    report = storage.verify_manifest(batch_id)
    assert report.complete, report.issues
    source_records = [record for record in report.records if record.role == ROLE_SOURCE]
    assert len(source_records) == 1
    assert source_records[0].rel_path == rel_path
    assert source_records[0].content_digest == source_digest


def test_render_dpi_is_carried_onto_every_stored_page(pdf_client, demo_factory, app_settings):
    """The renderer's DPI must reach ``scan_page.dpi`` — asserted on the stored column.

    An earlier version of this test asserted "the manifest has a ``derived`` record"
    instead, which is a **false-positive guard**: ``_stage_preprocess`` only skips when
    ``preprocess`` is in ``request.skip_request``, and this route always passes ``()``, so
    that assertion is green even with ``dpi=None``. It measured nothing. The persisted
    column is the thing that has to cross the boundary, so that is what is pinned here.
    """
    client = pdf_client()

    response = _post_pdf(client, pages=[_pdf_page(PDF_3, "report.pdf")])
    assert response.status_code == 201, response.text

    dpi_by_page = _page_dpi(demo_factory, response.json()["batch_id"])
    assert dpi_by_page == {
        1: app_settings.pdf_render_dpi,
        2: app_settings.pdf_render_dpi,
        3: app_settings.pdf_render_dpi,
    }
    # 150 < DEFAULT_SKIP_DPI (300): a PDF batch is not "already preprocessed".
    assert app_settings.pdf_render_dpi < DEFAULT_SKIP_DPI


# -- 8 / 9. renderer failure taxonomy ------------------------------------------------


def _raise(exc: Exception):
    def raiser(*_args: object, **_kwargs: object) -> None:
        raise exc

    return raiser


@pytest.mark.parametrize(
    ("exc", "status", "code"),
    [
        (PdfMalformedError("broken"), 415, "PDF_MALFORMED"),
        (PdfEncryptedError("password"), 415, "PDF_ENCRYPTED"),
        (PdfPageLimitExceeded("too many"), 413, "PAGE_COUNT_EXCEEDED"),
        (PdfBudgetExceeded("too big"), 413, "PDF_RENDER_BUDGET_EXCEEDED"),
        (PdfRenderTimeout("too slow"), 413, "PDF_RENDER_TIMEOUT"),
    ],
)
def test_renderer_failures_map_to_stable_http_codes(
    pdf_client, demo_factory, monkeypatch, exc, status, code
):
    """HONEST SCOPE NOTE: because the registry gate runs first, none of these five paths is
    reachable over HTTP for **unregistered** bytes — and a registered fixture renders fine.
    They are therefore defence-in-depth, exercised here by injecting the failure past the
    gate with ``monkeypatch``. What the assertions really pin is the mapping table."""
    client = pdf_client()
    before = _refused(demo_factory, _storage_root(client))
    monkeypatch.setattr(pdf_upload_module, "render_document", _raise(exc))

    response = _post_pdf(client)

    assert response.status_code == status, response.text
    assert response.json()["code"] == code
    before.assert_untouched(demo_factory, _storage_root(client))


def test_timeout_refusal_claims_no_termination(pdf_client, monkeypatch):
    """The two timeouts are an observed deadline, not a cancellation (§5.9 / round 4)."""
    client = pdf_client()
    monkeypatch.setattr(pdf_upload_module, "render_document", _raise(PdfRenderTimeout("too slow")))

    body = _post_pdf(client).json()

    assert body["code"] == "PDF_RENDER_TIMEOUT"
    # It must say: exceeded the configured budget, request rejected.
    assert "预算" in body["message"] and "拒绝" in body["message"]
    assert "预算" in body["hint"] and "拒绝" in body["hint"]
    # It must NOT claim the render was stopped — Python cannot interrupt one that already
    # started inside PDFium.
    for forbidden in ("终止渲染", "强制终止", "停止渲染", "取消渲染", "已回滚"):
        assert forbidden not in body["message"]
        assert forbidden not in body["hint"]


# -- 10. identity: reuse, and one identity per (source, render params) ----------------


def test_same_pdf_and_params_reuse_the_batch_while_other_params_mint_a_new_one(
    pdf_client, demo_factory
):
    client = pdf_client()

    first = _post_pdf(client, pages=[_pdf_page(PDF_3, "report.pdf")])
    assert first.status_code == 201, first.text
    first_id = first.json()["batch_id"]

    second = _post_pdf(client, pages=[_pdf_page(PDF_3, "report.pdf")])
    assert second.status_code == 200, second.text
    assert second.json()["reused"] is True
    assert second.json()["batch_id"] == first_id
    assert _batch_count(demo_factory) == 1, "reuse never creates a second control row"

    # Same source, different render parameters -> different rendered bytes -> new identity.
    other_dpi_client = pdf_client(pdf_render_dpi=OTHER_DPI)
    third = _post_pdf(other_dpi_client, pages=[_pdf_page(PDF_3, "report.pdf")])

    assert third.status_code == 201, third.text
    third_id = third.json()["batch_id"]
    assert third_id != first_id
    assert third.json()["reused"] is False

    row = _batch_row(demo_factory, third_id)
    assert row.render_params_digest == RenderParams(dpi=OTHER_DPI).digest()
    assert row.render_params_digest != _batch_row(demo_factory, first_id).render_params_digest
    # The fresh batch got its own source file, and that batch's manifest is complete.
    report = _storage_of(other_dpi_client).verify_manifest(third_id)
    assert report.complete, report.issues
    assert _storage_of(other_dpi_client).exists(
        f"{third_id}/source/{digest_of(pdf_bytes(PDF_3))}.pdf"
    )


# -- cross-check: the image path is untouched by any of this --------------------------


def test_an_image_upload_still_works_through_the_split_entry(api_client, demo_factory):
    """Refactoring ``_bundle_pages`` must not have changed the image mode's behaviour."""
    response = api_client.post(
        UPLOADS_URL,
        json={
            "detection_date": DETECTION_DATE,
            "pages": [
                {
                    "file_name": "synthetic-page-1.png",
                    "data_base64": _b64(page_bytes("SYNTHETIC-PAGE-1")),
                }
            ],
        },
    )

    assert response.status_code == 201, response.text
    assert response.json()["pages"][0]["page_no"] == 1
    # Measured here on purpose: this is a *registered* synthetic image page and it still
    # lands in ``reviewing``, which is what makes the ``reviewing`` in the PDF happy-path
    # test a property of the frozen pipeline rather than of the PDF mode.
    assert response.json()["status"] == "reviewing"
    assert _batch_count(demo_factory) == 1
    row = _batch_row(demo_factory, response.json()["batch_id"])
    # Image mode carries no PDF provenance.
    assert row.source_digest is None
    assert row.render_params_digest is None


def test_a_failed_source_write_is_repaired_by_the_next_upload(
    pdf_client,
    demo_factory,
    monkeypatch,
):
    """A lost source file must be recoverable by re-uploading, not be lost forever.

    The write happens after the control row exists, so it can fail on its own. Skipping it
    on the reuse path would make that failure permanent: the batch would keep no source
    file, and ``verify_manifest`` would still report complete because the source was never
    registered in the first place. This pins the self-healing behaviour instead.
    """

    def refuse_write_source(*_args: object, **_kwargs: object) -> object:
        raise OSError("simulated storage failure")

    monkeypatch.setattr(LocalStorage, "write_source", refuse_write_source)
    client = pdf_client()

    failed = _post_pdf(client, pages=[_pdf_page(PDF_3, "report.pdf")])
    assert failed.status_code == 500, failed.text
    assert failed.json()["code"] == "TERMINAL_STATE_UNCONFIRMED"
    source_digest = digest_of(pdf_bytes(PDF_3))
    assert not list(Path(_storage_root(client)).rglob("source/*.pdf")), "no source may exist yet"

    monkeypatch.undo()  # storage healthy again
    repaired = _post_pdf(client, pages=[_pdf_page(PDF_3, "report.pdf")])
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["reused"] is True

    batch_id = repaired.json()["batch_id"]
    assert _storage_of(client).exists(f"{batch_id}/source/{source_digest}.pdf"), (
        "the re-upload must repair the missing source file"
    )
    assert _batch_count(demo_factory) == 1


# -- 13. the image path with the capability ON ----------------------------------------


def test_the_image_path_is_unaffected_by_having_the_capability_on(
    pdf_client, demo_factory, monkeypatch
):
    """Enabling PDF ingestion must not change the image path at all."""
    client = pdf_client()
    root = _storage_root(client)

    single = client.post(
        UPLOADS_URL,
        json={
            "detection_date": DETECTION_DATE,
            "pages": [{"file_name": "p1.png", "data_base64": _b64(page_bytes(PAGE_1))}],
        },
    )
    assert single.status_code == 201, single.text
    assert [item["page_no"] for item in single.json()["pages"]] == [1]

    pair = client.post(
        UPLOADS_URL,
        json={
            "detection_date": DETECTION_DATE,
            "pages": [
                {"file_name": "p1.png", "data_base64": _b64(page_bytes(PAGE_1))},
                {"file_name": "p2.png", "data_base64": _b64(page_bytes(PAGE_2))},
            ],
        },
    )
    assert pair.status_code == 201, pair.text
    assert [item["page_no"] for item in pair.json()["pages"]] == [1, 2]

    before = _refused(demo_factory, root)
    unregistered = client.post(
        UPLOADS_URL,
        json={
            "detection_date": DETECTION_DATE,
            "pages": [
                {"file_name": "p1.png", "data_base64": _b64(page_bytes(PAGE_1))},
                {"file_name": "bogus.png", "data_base64": _b64(b"not a registered page")},
            ],
        },
    )
    assert unregistered.status_code == 415, unregistered.text
    assert unregistered.json()["code"] == "SYNTHETIC_FIXTURE_REQUIRED"
    before.assert_untouched(demo_factory, root)
