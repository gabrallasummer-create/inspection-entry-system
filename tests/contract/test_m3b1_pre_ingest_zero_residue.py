"""M3-b1 §5.7 domain A / §8.2: **end-to-end** proof that a pre-ingest refusal leaves nothing.

Why this file exists separately from ``test_pdf_upload_api.py``: that file's
``_Refused.assert_untouched`` snapshot compares ``scan_batch`` ids/counts and the storage
file set before and after. That is already strong, but it is **one business table and a
file set**, and the scope's wording is stricter (§8.2):

> pre-ingest 失败的「零残留」（5.7 域 A）：渲染失败后断言 ``scan_batch`` 控制行为 **0 行**
> （不只是「状态为 failed」）、**无业务行、无文件、无 manifest**；且响应不得暗示可 retry。

So every refusal here is asserted against the strongest form, over real HTTP:

1. **all four** business tables are empty — ``scan_batch`` / ``scan_document`` /
   ``scan_page`` / ``extracted_field`` — not merely "unchanged since the snapshot";
2. the storage root contains **zero files**, and ``manifest.jsonl`` is additionally
   globbed for by name. The second check is **redundant by design**: ``rglob("*")`` plus
   ``is_file()`` already matches a manifest, so it is not a stronger proof — it is kept
   so that "no manifest" reads as its own claim, and so a future rewrite of the file
   check (say, to a suffix allow-list) cannot silently drop it;
3. the envelope carries **no ``batch_id``** — a pre-ingest failure has no batch, so there
   is nothing to retry against;
4. **no user-visible string in the whole response** promises a retry — not just
   ``message`` / ``hint``, but every string field, including ``detail`` (which carries
   protocol semantics such as ``pdf_pagination`` / ``pdf_single_item_only`` and would
   therefore be a natural place for a ``retry_later`` value to slip in) and ``code``
   itself, **compared case-insensitively** so that ``RETRY_LATER`` is caught by the same
   entry as ``retry_later``.
   The ``Retry-After`` header is asserted absent too: it is the most direct
   protocol-level way to say "try again later", and no body scan would see it.

Everything is SYNTHETIC: the database and storage root live under ``tmp_path``.
"""

import base64
from contextlib import ExitStack
from pathlib import Path

import pytest
from conftest import authenticated_client
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from config.settings import Settings
from src.api import pdf_upload as pdf_upload_module
from src.infrastructure.db.extraction_tables import (
    ExtractedField,
    ScanBatch,
    ScanDocument,
    ScanPage,
)
from src.infrastructure.ocr.synthetic_pages import page_bytes
from src.infrastructure.pdf.pdf_renderer import (
    PdfBudgetExceeded,
    PdfEncryptedError,
    PdfMalformedError,
    PdfPageLimitExceeded,
    PdfRenderTimeout,
)
from src.infrastructure.pdf.synthetic_pdfs import pdf_bytes
from src.infrastructure.storage.local_storage import MANIFEST_NAME

DETECTION_DATE = "2026-01-15"
UPLOADS_URL = "/api/v1/uploads"

PDF_3 = "SYNTHETIC-PDF-3"
PAGE_1 = "SYNTHETIC-PAGE-1"

BUSINESS_TABLES = (ScanBatch, ScanDocument, ScanPage, ExtractedField)

# Words that would promise something this unit cannot deliver (§5.7 domain A).
# Matched **case-insensitively** (see ``_assert_clean_refusal``). The previous form listed
# ``"retry"`` and ``"Retry"`` side by side, which reads as if casing were handled while the
# comparison itself was still case-sensitive: ``RETRY_LATER`` and ``PLEASE RETRY`` both
# slipped through. ``code`` is conventionally SCREAMING_SNAKE_CASE, so the all-caps form is
# the realistic leak shape, not a corner case.
RETRY_WORDS = ("重试", "retry", "稍后再试", "自动恢复")


# -- harness --------------------------------------------------------------------------


@pytest.fixture
def clients(app_settings: Settings):
    """Factory of TestClients over the same throw-away DB/storage.

    ``pdf_ingest_enabled`` defaults to False, so the default client is the "capability
    OFF" world and ``on()`` builds the PDF world.
    """
    stack = ExitStack()

    def build(**overrides: object) -> TestClient:
        settings = app_settings.model_copy(update=overrides)
        client = authenticated_client(settings)
        return stack.enter_context(client)

    yield build
    stack.close()


def _off(clients) -> TestClient:
    return clients()


def _on(clients) -> TestClient:
    return clients(pdf_ingest_enabled=True)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _post(client: TestClient, pages: list[dict], **extra: object):
    return client.post(
        UPLOADS_URL, json={"detection_date": DETECTION_DATE, "pages": pages, **extra}
    )


def _pdf_page(file_name: str = "report.pdf", key: str = PDF_3) -> dict:
    return {"file_name": file_name, "data_base64": _b64(pdf_bytes(key))}


def _image_page(file_name: str = "p1.png", key: str = PAGE_1) -> dict:
    return {"file_name": file_name, "data_base64": _b64(page_bytes(key))}


def _storage_root(client: TestClient) -> Path:
    return Path(client.app.state.resources.storage.root)


# -- the zero-residue contract itself -------------------------------------------------


def _assert_zero_residue(client: TestClient, factory: sessionmaker[Session]) -> None:
    """§8.2: zero control rows, zero business rows, zero files, zero manifest."""
    with factory() as session:
        for table in BUSINESS_TABLES:
            rows = int(session.scalar(select(func.count()).select_from(table)) or 0)
            assert rows == 0, f"{table.__tablename__} has {rows} row(s) after a pre-ingest refusal"

    root = _storage_root(client)
    files = sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())
    assert files == [], f"storage is not empty after a pre-ingest refusal: {files}"
    # Redundant on purpose (see the module docstring): ``rglob("*") + is_file()`` already
    # matches a manifest. Kept so the "no manifest" claim stays legible on its own.
    assert not list(root.rglob(MANIFEST_NAME)), "a manifest was written for a refused upload"


class _StubResponse:
    """The three members ``_assert_clean_refusal`` reads, and nothing else.

    Used only by the counter-probe below, so the case-insensitivity of the retry scan can
    be exercised on ``code`` directly: in a real response ``code`` is *also* compared for
    equality with the expected value, so a ``code="RETRY_LATER"`` leak would be caught by
    that comparison first and would therefore prove nothing about the scan.
    """

    def __init__(self, body: dict[str, object]) -> None:
        self._body = body
        self.status_code = 400
        self.text = repr(body)
        self.headers: dict[str, str] = {}

    def json(self) -> dict[str, object]:
        return self._body


def _assert_clean_refusal(response, *, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code, body
    # A pre-ingest failure has no batch, so the envelope must not hand one out.
    assert "batch_id" not in body, "a refused upload must not name a batch to retry against"
    # Every user-visible string, not just message/hint. ``detail`` is protocol-visible
    # (pdf_pagination / pdf_single_item_only), and ``code`` is rendered too, so either
    # would be a natural place for a "retry later" to slip past a narrower scan.
    # Casefolded on both sides: a ``SCREAMING_SNAKE_CASE`` code such as ``RETRY_LATER``
    # must be caught by the same entry as ``retry_later``.
    for field, value in body.items():
        if not isinstance(value, str):
            continue
        normalized = value.casefold()
        for word in RETRY_WORDS:
            assert word.casefold() not in normalized, (
                f"response field {field!r} must not promise a retry "
                f"(found {word!r}, case-insensitive): {value!r}"
            )
    # The strongest protocol-level promise, and the one a body scan cannot see.
    assert "Retry-After" not in response.headers, (
        "a refused upload must not ask the client to come back later"
    )


def test_the_retry_scan_rejects_an_all_caps_code() -> None:
    """Counter-probe for the case-sensitivity hole: ``code="RETRY_LATER"`` must be caught.

    Kept as a permanent test rather than only as a one-off mutation because the hole it
    closes is invisible in every other test here: they all pass an expected ``code`` that
    is compared for equality, so a case-sensitive scan would never be exercised on the
    ``SCREAMING_SNAKE_CASE`` form that ``code`` actually takes.
    """
    for leaked in ("retry_later", "Retry_later", "RETRY_LATER", "PLEASE RETRY"):
        with pytest.raises(AssertionError):
            _assert_clean_refusal(_StubResponse({"code": leaked}), status=400, code=leaked)

    # And the probe is not simply always raising: a clean code passes.
    _assert_clean_refusal(
        _StubResponse({"code": "UNSUPPORTED_INPUT"}), status=400, code="UNSUPPORTED_INPUT"
    )


# -- 1. PDF pre-ingest refusals (capability ON) ---------------------------------------


def test_unregistered_pdf_bytes(clients, demo_factory):
    client = _on(clients)
    _assert_clean_refusal(
        _post(client, [{"file_name": "x.pdf", "data_base64": _b64(b"%PDF-1.4\ntrailer\n")}]),
        status=415,
        code="SYNTHETIC_FIXTURE_REQUIRED",
    )
    _assert_zero_residue(client, demo_factory)


def test_two_pdfs_in_one_request(clients, demo_factory):
    client = _on(clients)
    _assert_clean_refusal(
        _post(client, [_pdf_page("a.pdf"), _pdf_page("b.pdf")]),
        status=415,
        code="UNSUPPORTED_INPUT",
    )
    _assert_zero_residue(client, demo_factory)


def test_a_pdf_mixed_with_an_image_page(clients, demo_factory):
    client = _on(clients)
    _assert_clean_refusal(
        _post(client, [_pdf_page("a.pdf"), _image_page("p1.png")]),
        status=415,
        code="UNSUPPORTED_INPUT",
    )
    _assert_zero_residue(client, demo_factory)


def test_pdf_bytes_under_a_non_pdf_name(clients, demo_factory):
    """Declarative metadata must not contradict the mode the bytes put us in."""
    client = _on(clients)
    _assert_clean_refusal(
        _post(client, [_pdf_page("report.txt")]), status=415, code="UNSUPPORTED_INPUT"
    )
    _assert_zero_residue(client, demo_factory)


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
def test_renderer_failures(clients, demo_factory, monkeypatch, exc, status, code):
    """HONEST SCOPE NOTE: the registry gate runs first, so for *unregistered* bytes these
    five are unreachable over HTTP. They are exercised by injecting the failure past the
    gate; what is pinned here is the mapping **plus** the zero-residue guarantee."""

    def raiser(*_args: object, **_kwargs: object):
        raise exc

    client = _on(clients)
    monkeypatch.setattr(pdf_upload_module, "render_document", raiser)

    _assert_clean_refusal(_post(client, [_pdf_page()]), status=status, code=code)
    _assert_zero_residue(client, demo_factory)


def test_the_whole_document_renders_under_the_default_budget(clients, demo_factory):
    """Control for the test below: the same fixture is fine when the budget is not cut."""
    ok = _post(_on(clients), [_pdf_page("report.pdf")])
    assert ok.status_code == 201, ok.text
    assert [item["page_no"] for item in ok.json()["pages"]] == [1, 2, 3]


def test_a_failure_on_page_k_leaves_no_partial_pages(clients, demo_factory, app_settings):
    """§8.2「失败不假分页」/ §5.4: page 1 must not survive a failure at page 2.

    No seam is injected — the **real** renderer runs. The document bitmap budget is lowered
    to a value that page 1 alone fits but pages 1+2 do not, so the loop breaks at page 2
    with ``PdfBudgetExceeded``. Because the renderer accumulates pages in a local list and
    returns only when every page has rendered, nothing can leak out; the observable is a
    refusal plus zero residue.

    The control (``test_the_whole_document_renders_under_the_default_budget``) is what makes
    this mean "mid-document": with the default budget the same PDF yields all three pages,
    so a break here cannot be a failure that happened before page 1 ever rendered.
    """
    page_bitmap = 1240 * 1755  # A4 at 150 DPI, 8-bit gray — measured, see test_pdf_renderer
    assert app_settings.pdf_max_document_bitmap_bytes > 3 * page_bitmap, (
        "the default budget must comfortably hold all three pages for this control to mean anything"
    )

    # Subject: a budget that runs out on page 2. (The control lives in its own test so
    # that this one starts from a clean database — see the docstring above.)
    partial = clients(pdf_ingest_enabled=True, pdf_max_document_bitmap_bytes=page_bitmap + 1)
    _assert_clean_refusal(
        _post(partial, [_pdf_page("report.pdf")]),
        status=413,
        code="PDF_RENDER_BUDGET_EXCEEDED",
    )
    _assert_zero_residue(partial, demo_factory)


# -- 2. the capability OFF world keeps its original contract --------------------------


def test_capability_off_refusal(clients, demo_factory):
    client = _off(clients)
    _assert_clean_refusal(_post(client, [_pdf_page()]), status=415, code="UNSUPPORTED_INPUT")
    assert (
        client.post(
            UPLOADS_URL, json={"detection_date": DETECTION_DATE, "pages": [_pdf_page()]}
        ).json()["detail"]
        == "pdf_pagination"
    )
    _assert_zero_residue(client, demo_factory)


# -- 3. image-path pre-ingest refusals ------------------------------------------------


def test_unregistered_image_page(clients, demo_factory):
    client = _on(clients)
    _assert_clean_refusal(
        _post(client, [{"file_name": "x.png", "data_base64": _b64(b"not-a-registered-page")}]),
        status=415,
        code="SYNTHETIC_FIXTURE_REQUIRED",
    )
    _assert_zero_residue(client, demo_factory)


def test_unsupported_extension(clients, demo_factory):
    client = _on(clients)
    _assert_clean_refusal(
        _post(client, [{"file_name": "x.gif", "data_base64": _b64(page_bytes(PAGE_1))}]),
        status=415,
        code="UNSUPPORTED_INPUT",
    )
    _assert_zero_residue(client, demo_factory)


def test_a_page_that_is_not_base64(clients, demo_factory):
    client = _on(clients)
    _assert_clean_refusal(
        _post(client, [{"file_name": "x.png", "data_base64": "!!!not base64!!!"}]),
        status=400,
        code="INVALID_BASE64",
    )
    _assert_zero_residue(client, demo_factory)


def test_a_page_that_decodes_to_nothing(clients, demo_factory):
    client = _on(clients)
    _assert_clean_refusal(
        _post(client, [{"file_name": "x.png", "data_base64": ""}]),
        status=400,
        code="EMPTY_PAGE",
    )
    _assert_zero_residue(client, demo_factory)


def test_a_request_without_a_detection_date(clients, demo_factory):
    client = _on(clients)
    response = client.post(UPLOADS_URL, json={"pages": [_image_page()]})
    _assert_clean_refusal(response, status=400, code="DETECTION_DATE_REQUIRED")
    _assert_zero_residue(client, demo_factory)


def test_a_client_declared_trusted_field(clients, demo_factory):
    client = _on(clients)
    _assert_clean_refusal(
        _post(client, [_image_page()], declared_layout="table"),
        status=400,
        code="UNKNOWN_TRUSTED_FIELD",
    )
    _assert_zero_residue(client, demo_factory)


# -- 4. zero residue also means the world still works afterwards ----------------------


def test_a_valid_upload_still_succeeds_after_a_pre_render_refusal(clients, demo_factory):
    """No residue is only half the claim — the refusal must also leave nothing poisoned.

    A half-written manifest or a wedged control row would surface here, not in the
    "nothing was written" assertions above.

    SCOPE, stated precisely: the refusal used here is the **registry gate**, which fires
    *before* the renderer is ever called. So this proves a pre-render refusal does not
    poison the environment; the post-render (mid-document) case has its own test below,
    because a failure that happens after PDFium has already produced bitmaps is the one
    most likely to leave something behind.
    """
    client = _on(clients)

    _assert_clean_refusal(
        _post(client, [{"file_name": "x.pdf", "data_base64": _b64(b"%PDF-1.4\ntrailer\n")}]),
        status=415,
        code="SYNTHETIC_FIXTURE_REQUIRED",
    )
    _assert_zero_residue(client, demo_factory)

    ok = _post(client, [_pdf_page("report.pdf")])
    assert ok.status_code == 201, ok.text
    with demo_factory() as session:
        assert int(session.scalar(select(func.count()).select_from(ScanBatch)) or 0) == 1
        assert int(session.scalar(select(func.count()).select_from(ScanPage)) or 0) == 3


def test_a_valid_upload_still_succeeds_after_a_mid_document_render_failure(
    clients, demo_factory, app_settings
):
    """The recovery half of「失败不假分页」: a failure *inside* the render must not wedge
    the environment either.

    This is the case the reviewer asked for and the pre-render test cannot cover: PDFium
    has already produced page 1's bitmap when the document budget runs out on page 2. If
    anything were half-written — a manifest with one record, a control row stuck in a
    non-terminal state — the follow-up upload with an intact budget is where it shows.
    """
    page_bitmap = 1240 * 1755  # A4 at 150 DPI, 8-bit gray — measured, see test_pdf_renderer
    strict = clients(pdf_ingest_enabled=True, pdf_max_document_bitmap_bytes=page_bitmap + 1)

    _assert_clean_refusal(
        _post(strict, [_pdf_page("report.pdf")]),
        status=413,
        code="PDF_RENDER_BUDGET_EXCEEDED",
    )
    _assert_zero_residue(strict, demo_factory)

    # Same database, same storage root, intact budget: the very next upload must work.
    healthy = _on(clients)
    ok = _post(healthy, [_pdf_page("report.pdf")])
    assert ok.status_code == 201, ok.text
    assert [item["page_no"] for item in ok.json()["pages"]] == [1, 2, 3]
    with demo_factory() as session:
        assert int(session.scalar(select(func.count()).select_from(ScanBatch)) or 0) == 1
        assert int(session.scalar(select(func.count()).select_from(ScanPage)) or 0) == 3
