"""N2: an ``ingest_identity`` may only be derived from **server-computed** digests.

The hole this file exists to close was measured, not imagined. Before this change:

* ``"A" * 64`` and ``"a" * 64`` describe the same 32 bytes, but hash to two different
  identities — one logical source would occupy two rows and the unique constraint would
  not see them as the same thing;
* ``"ZZZZZZZZ"`` and ``"aa"`` were accepted outright.

So the admissible shape is pinned exactly: 64 lowercase hex characters, produced by
``hashlib.sha256(...).hexdigest()`` and nothing else. A client is never allowed to declare
either provenance value.

The rule is enforced in two independent places — request construction and derivation — and
this file pins **both**, because one of them can be bypassed without the other noticing.

Everything here is SYNTHETIC: no database, no storage, no network, no filesystem writes.
"""

from __future__ import annotations

import hashlib

import pytest

from src.application.ingest_identity import (
    image_ingest_identity,
    ingest_identity,
    is_trusted_digest,
    pdf_ingest_identity,
    require_trusted_digest,
)
from src.application.ingestion_service import IngestionRequest, PageInput

_HEX_A = "a" * 64
_HEX_B = "b" * 64

# Each entry is a value that must never be hashed into an identity, plus why.
_UNTRUSTED: tuple[tuple[object, str], ...] = (
    ("A" * 64, "correct length, wrong case — the measured identity fork"),
    ("a" * 63, "one character short"),
    ("a" * 65, "one character long"),
    ("", "empty"),
    ("aa", "far too short"),
    ("ZZZZZZZZ", "not hexadecimal at all"),
    ("a" * 63 + "g", "non-hex tail character"),
    ("a" * 64 + "\n", "trailing newline, e.g. a digest read from a text file"),
    ("a" * 64 + " ", "trailing space"),
    ("a" * 32, "half a digest"),
    ("0x" + "a" * 62, "prefixed hex literal"),
    (None, "absent value (provenance must be omitted, not passed as None here)"),
    (123, "wrong type"),
    (b"a" * 64, "bytes, not str"),
)

_UNTRUSTED_IDS = [reason for _value, reason in _UNTRUSTED]


def _expected_pdf_identity(source_digest: str, render_params_digest: str) -> str:
    """Recompute the PDF identity from first principles: sha256("pdf" US + s + US + r)."""
    payload = (
        b"pdf\x1f" + source_digest.encode("ascii") + b"\x1f" + render_params_digest.encode("ascii")
    )
    return hashlib.sha256(payload).hexdigest()


def _request(
    *,
    source_digest: str | None = None,
    render_params_digest: str | None = None,
) -> IngestionRequest:
    return IngestionRequest(
        pages=(
            PageInput(
                page_no=1,
                data=b"ABC",
                extension="png",
                image_ref="SYNTHETIC-PAGE-1",
                dpi=None,
                layout_hint="table",
                width=0,
                height=0,
            ),
        ),
        file_name="syn.png",
        uploaded_by="synth-user",
        source_digest=source_digest,
        render_params_digest=render_params_digest,
    )


# -- the shape predicate ---------------------------------------------------------------


def test_a_real_sha256_digest_is_trusted() -> None:
    assert is_trusted_digest(hashlib.sha256(b"anything").hexdigest()) is True
    assert is_trusted_digest(_HEX_A) is True
    assert is_trusted_digest(_HEX_B) is True


@pytest.mark.parametrize(("value", "reason"), _UNTRUSTED, ids=_UNTRUSTED_IDS)
def test_is_trusted_digest_rejects_everything_else(value: object, reason: str) -> None:
    assert is_trusted_digest(value) is False, reason


@pytest.mark.parametrize(("value", "reason"), _UNTRUSTED, ids=_UNTRUSTED_IDS)
def test_require_trusted_digest_raises_on_untrusted(value: object, reason: str) -> None:
    with pytest.raises(ValueError, match="must be a server-computed SHA-256 digest"):
        require_trusted_digest(value, "source_digest")


def test_require_trusted_digest_returns_the_value_unchanged() -> None:
    assert require_trusted_digest(_HEX_A, "source_digest") == _HEX_A


# -- derivation layer -------------------------------------------------------------------


def test_image_identity_matches_independent_recomputation() -> None:
    assert image_ingest_identity(_HEX_A) == hashlib.sha256(b"img\x1f" + b"a" * 64).hexdigest()


@pytest.mark.parametrize(("value", "reason"), _UNTRUSTED, ids=_UNTRUSTED_IDS)
def test_image_identity_rejects_untrusted_file_digest(value: object, reason: str) -> None:
    with pytest.raises(ValueError, match="file_digest"):
        image_ingest_identity(value)  # type: ignore[arg-type]


def test_pdf_identity_matches_independent_recomputation() -> None:
    assert pdf_ingest_identity(_HEX_A, _HEX_B) == _expected_pdf_identity(_HEX_A, _HEX_B)


@pytest.mark.parametrize(("value", "reason"), _UNTRUSTED, ids=_UNTRUSTED_IDS)
def test_pdf_identity_rejects_untrusted_source_digest(value: object, reason: str) -> None:
    with pytest.raises(ValueError, match="source_digest"):
        pdf_ingest_identity(value, _HEX_B)  # type: ignore[arg-type]


@pytest.mark.parametrize(("value", "reason"), _UNTRUSTED, ids=_UNTRUSTED_IDS)
def test_pdf_identity_rejects_untrusted_render_params_digest(value: object, reason: str) -> None:
    with pytest.raises(ValueError, match="render_params_digest"):
        pdf_ingest_identity(_HEX_A, value)  # type: ignore[arg-type]


def test_case_alone_cannot_fork_one_source_into_two_identities() -> None:
    """The measured N2 failure: ``"A"*64`` must not silently become a second identity."""
    lower = pdf_ingest_identity(_HEX_A, _HEX_B)
    with pytest.raises(ValueError):
        pdf_ingest_identity(_HEX_A.upper(), _HEX_B)
    # And there is exactly one admissible spelling of that source.
    assert lower == _expected_pdf_identity(_HEX_A, _HEX_B)
    assert pdf_ingest_identity(_HEX_A, _HEX_B) == lower


def test_dispatch_rejects_untrusted_provenance_even_without_a_request_object() -> None:
    """The derivation layer is the backstop for callers who bypass ``IngestionRequest``."""
    with pytest.raises(ValueError, match="source_digest"):
        ingest_identity(_HEX_A, "ZZZZZZZZ", _HEX_B)
    with pytest.raises(ValueError, match="render_params_digest"):
        ingest_identity(_HEX_A, _HEX_A, "aa")


def test_dispatch_still_refuses_half_provenance_before_shape() -> None:
    """Half-provenance is reported as half-provenance, even when the one value is malformed."""
    with pytest.raises(ValueError, match="must be supplied together"):
        ingest_identity(_HEX_A, _HEX_A, None)
    with pytest.raises(ValueError, match="must be supplied together"):
        ingest_identity(_HEX_A, None, _HEX_B)


def test_dispatch_image_mode_is_unchanged() -> None:
    assert ingest_identity(_HEX_A, None, None) == image_ingest_identity(_HEX_A)


# -- request layer ----------------------------------------------------------------------


@pytest.mark.parametrize(("value", "reason"), _UNTRUSTED, ids=_UNTRUSTED_IDS)
def test_request_rejects_untrusted_source_digest(value: object, reason: str) -> None:
    with pytest.raises(ValueError, match="source_digest"):
        _request(source_digest=value, render_params_digest=_HEX_B)  # type: ignore[arg-type]


@pytest.mark.parametrize(("value", "reason"), _UNTRUSTED, ids=_UNTRUSTED_IDS)
def test_request_rejects_untrusted_render_params_digest(value: object, reason: str) -> None:
    with pytest.raises(ValueError, match="render_params_digest"):
        _request(source_digest=_HEX_A, render_params_digest=value)  # type: ignore[arg-type]


def test_request_accepts_server_shaped_provenance() -> None:
    request = _request(source_digest=_HEX_A, render_params_digest=_HEX_B)
    assert request.source_digest == _HEX_A
    assert request.render_params_digest == _HEX_B


def test_request_accepts_omitted_provenance_for_the_image_path() -> None:
    request = _request()
    assert request.source_digest is None
    assert request.render_params_digest is None


def test_request_reports_half_provenance_before_shape() -> None:
    with pytest.raises(ValueError, match="must be supplied together"):
        _request(source_digest=_HEX_A)
    with pytest.raises(ValueError, match="must be supplied together"):
        _request(render_params_digest=_HEX_B)


def test_request_and_derivation_agree_on_exactly_one_identity() -> None:
    """Both layers must admit the same value and produce the same key — no silent divergence."""
    request = _request(source_digest=_HEX_A, render_params_digest=_HEX_B)
    assert request.source_digest is not None and request.render_params_digest is not None
    assert (
        ingest_identity("ignored-for-pdf-mode", request.source_digest, request.render_params_digest)
        == pdf_ingest_identity(_HEX_A, _HEX_B)
        == _expected_pdf_identity(_HEX_A, _HEX_B)
    )
