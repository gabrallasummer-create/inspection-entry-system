"""D7: a **real** encrypted PDF fixture — refused, and never decrypted.

Why this file exists
--------------------
``test_pdf_upload_api.py::test_renderer_failures_map_to_stable_http_codes`` already covers
``PdfEncryptedError``, but it does so by injecting the exception into the renderer seam.
That proves the HTTP mapping and nothing else: a seam cannot distinguish "the renderer
classifies encryption correctly" from "the test asserts that it does". D7 asked for a real
encrypted fixture, and this is it.

``SYNTHETIC-PDF-ENCRYPTED`` carries a **real R2 Standard Security Handler** and PDFium's own
parser refuses it with ``FPDF_ERR_PASSWORD`` — measured, not assumed: a document that
merely *looks* encrypted, or that PDFium quietly opens anyway, would make every test here
vacuous. No password is ever supplied by the application.

Round 9 reopened D7 because the first version was a look-alike: 20-byte ``/O`` / ``/U``
(R=2 mandates 32) and a **plaintext** content stream. Section 3 below pins the bytes that
make it real, and records up front the trap that made round 9's version pass anyway:
**PDFium's error code cannot tell those cases apart.** Measured, all three of "real R2",
"32-byte ``/O``/``/U`` but streams in the clear", and round 9's "20-byte, streams in the
clear" answer ``FPDF_ERR_PASSWORD`` (4); only an unknown ``/Filter`` answers
``FPDF_ERR_SECURITY`` (5). So the error code proves "the handler parsed and authentication
failed" — it is *not* evidence that the bytes are encrypted. The bytes themselves are.

Round 10 then found two **dictionary** defects in an otherwise-correct cipher: ``/Length 40``
under ``/V 1`` (that entry is defined only for V=2/3) and ``/P -1`` (bits 1-2 are reserved
and must be 0, so the legal "everything permitted" value under R=2 is ``-4``). Both are
invisible to every reader that tolerates them — which is the same lesson again: a fixture
that only has to be *refused* cannot be validated by the refusal. Section 3 pins the
dictionary byte by byte.

What must hold (§8.2:799, and §8.3's "本单只验证『拒绝』，永不验证解密"):

* encrypted input gets its own error code and leaves **zero residue**;
* **no decryption is attempted** — the refusal is final, not a prompt for a password.

Everything is SYNTHETIC: the database and the storage root live under ``tmp_path``.
"""

import ast
import base64
import hashlib
import inspect
import re
from contextlib import ExitStack
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
import pytest
from conftest import authenticated_client
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from config.settings import Settings
from src.infrastructure.db.extraction_tables import (
    ExtractedField,
    ScanBatch,
    ScanDocument,
    ScanPage,
)
from src.infrastructure.pdf import pdf_renderer
from src.infrastructure.pdf.pdf_renderer import PdfEncryptedError, render_document
from src.infrastructure.pdf.render_params import RenderParams
from src.infrastructure.pdf.synthetic_pdfs import (
    _ENCRYPTED_PDF_SPECS,
    _STANDARD_PADDING,
    ENCRYPTED_DOCUMENT_ID,
    ENCRYPTED_OWNER_PASSWORD,
    ENCRYPTED_PERMISSIONS,
    ENCRYPTED_USER_PASSWORD,
    _encryption_key,
    _object_key,
    _owner_entry,
    _pad_password,
    _rc4,
    _user_entry,
    digest_of,
    encrypted_documents,
    is_registered_digest,
    pdf_bytes,
)
from src.infrastructure.storage.local_storage import MANIFEST_NAME

DETECTION_DATE = "2026-01-15"
UPLOADS_URL = "/api/v1/uploads"
ENCRYPTED_KEY = "SYNTHETIC-PDF-ENCRYPTED"

BUSINESS_TABLES = (ScanBatch, ScanDocument, ScanPage, ExtractedField)

# §8.3: decryption is never on the table, so the response must not offer a second attempt
# or suggest that supplying something would help — the same "no implied retry" rule the
# pre-ingest refusals carry. Note the hint legitimately *mentions* 密码 in order to say no
# password is accepted, so the word itself is not banned; only invitations are.
RETRY_WORDS = ("重试", "retry", "稍后再试", "自动恢复")


# -- harness --------------------------------------------------------------------------


@pytest.fixture
def pdf_client(app_settings: Settings):
    stack = ExitStack()

    def build(**overrides: object) -> TestClient:
        settings = app_settings.model_copy(update={"pdf_ingest_enabled": True, **overrides})
        return stack.enter_context(authenticated_client(settings))

    try:
        yield build
    finally:
        stack.close()


def _post(client: TestClient, key: str, file_name: str = "locked.pdf"):
    return client.post(
        UPLOADS_URL,
        json={
            "detection_date": DETECTION_DATE,
            "pages": [
                {"file_name": file_name, "data_base64": base64.b64encode(pdf_bytes(key)).decode()}
            ],
        },
    )


def _assert_zero_residue(client: TestClient, factory, storage_root: Path) -> None:
    """The strongest form: four business tables empty, no files, no manifest."""
    with factory() as session:
        for table in BUSINESS_TABLES:
            count = int(session.scalar(select(func.count()).select_from(table)) or 0)
            assert count == 0, f"{table.__name__} has {count} row(s) after a refusal"

    files = sorted(str(p.relative_to(storage_root)) for p in storage_root.rglob("*") if p.is_file())
    assert files == [], f"storage is not empty after an encrypted refusal: {files}"
    assert not list(storage_root.rglob(MANIFEST_NAME)), "a manifest was written for a refusal"


def _storage_root(client: TestClient) -> Path:
    return Path(client.app.state.resources.storage.root)


# -- 1. the fixture itself must really be encrypted -----------------------------------


def test_the_encrypted_fixture_is_refused_by_the_renderer_not_by_a_seam():
    """The whole point of D7: real bytes, real parser, no injection."""
    data = pdf_bytes(ENCRYPTED_KEY)
    with pytest.raises(PdfEncryptedError):
        render_document(data, RenderParams())


def test_the_encrypted_fixture_is_registered():
    """It must clear the registry gate, otherwise it never reaches the renderer.

    Without this, a green refusal could just be the registry gate rejecting an unknown
    fixture — which is a different code path entirely (see the control test below).
    """
    assert is_registered_digest(digest_of(pdf_bytes(ENCRYPTED_KEY)))
    assert [document.key for document in encrypted_documents()] == [ENCRYPTED_KEY]


# -- 2. the refusal over HTTP ---------------------------------------------------------


def test_an_encrypted_pdf_upload_is_refused_with_its_own_code(pdf_client, demo_factory):
    client = pdf_client()
    response = _post(client, ENCRYPTED_KEY)
    assert response.status_code == 415, response.text
    body = response.json()
    assert body["code"] == "PDF_ENCRYPTED", body
    assert "batch_id" not in body, "a refused upload must not name a batch to retry against"

    # §8.3: no decryption, ever. The hint is protocol-visible and states the policy.
    assert "解密" in body["hint"], body["hint"]
    for field, value in body.items():
        if not isinstance(value, str):
            continue
        normalized = value.casefold()
        for word in RETRY_WORDS:
            assert word.casefold() not in normalized, (
                f"response field {field!r} must not invite a second attempt "
                f"(found {word!r}): {value!r}"
            )

    _assert_zero_residue(client, demo_factory, _storage_root(client))


def test_the_encrypted_refusal_is_the_renderer_not_the_registry_gate(pdf_client, demo_factory):
    """Control: an unregistered PDF is refused *earlier*, with a different code.

    This is what keeps the previous test honest — both are 415, so without this a change
    that stopped the encrypted fixture from being registered would still show
    ``415`` and pass, while exercising a completely different refusal.
    """
    client = pdf_client()
    locked = _post(client, ENCRYPTED_KEY)
    stranger = client.post(
        UPLOADS_URL,
        json={
            "detection_date": DETECTION_DATE,
            "pages": [
                {
                    "file_name": "stranger.pdf",
                    "data_base64": base64.b64encode(b"%PDF-1.4\ntrailer\n").decode(),
                }
            ],
        },
    )
    assert locked.status_code == 415 and locked.json()["code"] == "PDF_ENCRYPTED"
    assert stranger.status_code == 415
    assert stranger.json()["code"] == "SYNTHETIC_FIXTURE_REQUIRED", stranger.text
    _assert_zero_residue(client, demo_factory, _storage_root(client))


def test_a_healthy_pdf_still_uploads_alongside_the_encrypted_fixture(pdf_client, demo_factory):
    """The refusal must not poison the environment (the recovery half of zero residue)."""
    client = pdf_client()
    assert _post(client, ENCRYPTED_KEY).status_code == 415
    _assert_zero_residue(client, demo_factory, _storage_root(client))

    healthy = _post(client, "SYNTHETIC-PDF-3", file_name="report.pdf")
    assert healthy.status_code == 201, healthy.text
    assert [item["page_no"] for item in healthy.json()["pages"]] == [1, 2, 3]


# -- 3. "encrypted" has to mean the bytes, not just the dictionary --------------------


def _handler_source() -> str:
    data = pdf_bytes(ENCRYPTED_KEY)
    start = data.index(b"/Filter /Standard")
    return data[start : data.index(b"endobj", start)].decode("latin-1")


def test_the_security_handler_dictionary_is_spec_conformant():
    """Round 9's finding #1 (32-byte entries) plus round 10's two dictionary findings.

    * R=2 mandates **32-byte** ``/O`` and ``/U``. The reopened fixture carried 20 bytes
      each, and every refusal test above stays green either way — asserting the length is
      what stops a regression to a filler dictionary.
    * ``/Length`` is defined **only when V is 2 or 3** (PDF 1.7 Table 20). Under ``/V 1``
      it must not be present: V=1 already *is* 40-bit RC4, so writing ``/Length 40`` there
      is not a redundancy, it is an entry the spec does not define for this version.
    * ``/P`` must be ``-4`` (0xFFFFFFFC); see the dedicated permissions test below for why
      ``-1`` is wrong.

    Asserting the *dictionary* is what carries this section: none of it is observable in
    PDFium's behaviour (measured — see the module docstring), so none of it can be pinned
    from the refusal side.
    """
    handler = _handler_source()
    assert "/V 1" in handler and "/R 2" in handler, handler
    # Round 10 finding A: /Length under /V 1 is undefined, not merely redundant.
    assert "/Length" not in handler, f"/Length is only defined for V=2/3: {handler}"
    # Round 10 finding B: /P is rendered from the constant, so this pins both at once.
    assert f"/P {ENCRYPTED_PERMISSIONS}" in handler, handler
    assert "/P -1" not in handler, "-1 sets the reserved bits that must stay 0"

    owner_match = re.search(r"/O <([0-9a-fA-F]+)>", handler)
    user_match = re.search(r"/U <([0-9a-fA-F]+)>", handler)
    assert owner_match is not None and user_match is not None, handler
    owner = bytes.fromhex(owner_match.group(1))
    user = bytes.fromhex(user_match.group(1))
    assert len(owner) == 32, f"/O is {len(owner)} bytes, R=2 requires 32"
    assert len(user) == 32, f"/U is {len(user)} bytes, R=2 requires 32"
    assert owner != user, "/O and /U are derived by different algorithms and must differ"

    trailer = pdf_bytes(ENCRYPTED_KEY)
    tail = trailer[trailer.rindex(b"trailer") :].decode("latin-1")
    ids = re.findall(r"<([0-9a-fA-F]{32})>", tail)
    assert len(ids) == 2 and ids[0] == ids[1], f"/ID must carry two equal elements: {tail}"
    assert ids[0] == ENCRYPTED_DOCUMENT_ID.hex(), "/ID seeds the key, so it must be the constant"


def test_the_permissions_value_is_a_legal_r2_bit_pattern():
    """Round 10's finding B, stated as the bit rule rather than as a magic number.

    PDF 1.7 Table 22: bits 1-2 are reserved and **must be 0**; for R=2, bits 7-32 are
    reserved and **must be 1**. ``-1`` is 0xFFFFFFFF — it sets the reserved zeros too, so
    it is not a legal pattern even though every real reader accepts it. Pinning the rule
    rather than the literal means the test still says something if the constant is ever
    changed to another "everything permitted" spelling.
    """
    unsigned = ENCRYPTED_PERMISSIONS & 0xFFFFFFFF
    assert unsigned & 0b0011 == 0, f"reserved bits 1-2 must be 0, got {unsigned:#034b}"
    assert unsigned & 0xFFFFFFFC == 0xFFFFFFFC, (
        f"for R=2 the reserved bits 7-32 must be 1, got {unsigned:#034b}"
    )
    assert ENCRYPTED_PERMISSIONS == -4, "0xFFFFFFFC is the R=2 'everything permitted' value"

    # And the dictionary must agree with the key derivation: /P is an input to Algorithm 2,
    # so a dictionary value that differs from the constant would silently fork the fixture.
    assert f"/P {ENCRYPTED_PERMISSIONS}" in _handler_source()


def test_the_content_stream_is_ciphertext_under_its_own_object_key():
    """Round 9's finding #2: the stream must really be encrypted, not merely labelled."""
    data = pdf_bytes(ENCRYPTED_KEY)
    plaintext = _ENCRYPTED_PDF_SPECS[ENCRYPTED_KEY][0].content

    # (1) Structural counter-proof: nothing of the drawing survives in the clear.
    assert b"SYNTHETIC PDF ENCRYPTED" not in data, "the caption must not survive in the clear"
    assert plaintext not in data, "the content stream itself must not survive in the clear"

    # (2) It is keyed content, not filler: it decrypts back under its own object key.
    key = _encryption_key(
        ENCRYPTED_USER_PASSWORD,
        _owner_entry(ENCRYPTED_OWNER_PASSWORD, ENCRYPTED_USER_PASSWORD),
        ENCRYPTED_PERMISSIONS,
        ENCRYPTED_DOCUMENT_ID,
    )
    body = data[data.index(b"stream\n") + len(b"stream\n") : data.index(b"\nendstream")]
    assert len(body) == len(plaintext), "RC4 is a stream cipher: the length is preserved"
    # One page -> object 4 is the content stream (build_pdf: 1 catalog, 2 tree, 3 page).
    assert _rc4(_object_key(key, 4, 0), body) == plaintext

    # (3) A different object key must *not* recover it, so the keying is load-bearing
    #     rather than "any RC4 pass would do".
    assert _rc4(_object_key(key, 5, 0), body) != plaintext


def test_rc4_is_the_real_cipher_pinned_by_published_vectors():
    """The cipher is pinned by vectors from outside this repository.

    Everything else in this section is self-referential by nature (we wrote both the
    encryption and the check), so the one part that *can* be checked externally is checked
    externally.
    """
    assert _rc4(b"Key", b"Plaintext").hex() == "bbf316e8d940af0ad3"
    assert _rc4(b"Wiki", b"pedia").hex() == "1021bf0420"
    assert _rc4(b"Secret", b"Attack at dawn").hex() == "45a01f645fc35b383552544b9bf5"


def test_the_derived_entries_obey_the_spec_round_trips():
    """Algorithms 3 and 4 stated as properties, so a transcription slip shows up."""
    owner = _owner_entry(ENCRYPTED_OWNER_PASSWORD, ENCRYPTED_USER_PASSWORD)
    # Algorithm 3: whoever holds the *owner* password decrypts /O back to pad(user).
    owner_key = hashlib.md5(_pad_password(ENCRYPTED_OWNER_PASSWORD)).digest()[:5]
    assert _rc4(owner_key, owner) == _pad_password(ENCRYPTED_USER_PASSWORD)

    key = _encryption_key(
        ENCRYPTED_USER_PASSWORD, owner, ENCRYPTED_PERMISSIONS, ENCRYPTED_DOCUMENT_ID
    )
    # Algorithm 4 (R=2): /U is the standard padding encrypted under the document key.
    assert len(_user_entry(key)) == 32
    assert _rc4(key, _user_entry(key)) == _STANDARD_PADDING

    # /ID is an input to the key (Algorithm 2), not decoration.
    other = _encryption_key(ENCRYPTED_USER_PASSWORD, owner, ENCRYPTED_PERMISSIONS, b"\x00" * 16)
    assert other != key, "dropping /ID from the key derivation must change the key"


def test_pdfium_answers_with_a_password_class_error_and_why_that_is_not_the_whole_evidence():
    """The measured refusal, kept honest about its own limits.

    This pins what PDFium does; it is deliberately **not** offered as proof of encryption,
    because it cannot be: the 20-byte look-alike of round 9 answers exactly the same code.
    """
    with pytest.raises(pdfium.PdfiumError) as caught:
        pdfium.PdfDocument(pdf_bytes(ENCRYPTED_KEY))
    assert caught.value.err_code == pdfium_c.FPDF_ERR_PASSWORD
    assert caught.value.err_code != pdfium_c.FPDF_ERR_FORMAT, (
        "a format-class error would mean the handler itself is malformed"
    )


def test_nothing_on_the_application_side_can_supply_a_password():
    """§8.3: the refusal is final — there is no password parameter to fill in.

    The fixture *has* a user password (an empty one would let a reader open the document),
    so the thing worth pinning is that no application code path could ever pass one.
    """
    assert "password" not in inspect.signature(render_document).parameters
    source = Path(pdf_renderer.__file__).read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            assert not any(kw.arg == "password" for kw in node.keywords), (
                "the renderer must never hand a password to PDFium"
            )
