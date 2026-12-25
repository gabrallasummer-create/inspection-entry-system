"""Pure-fake tests for the isolated adapter (v2 plan, Codex implementation notes).

No real storage I/O: ``data`` is supplied in-memory and real dataclasses
(``local_storage.ManifestRecord`` / ``ManifestRead``) are used only as
construction sources. The v5d candidate verifier is exercised end-to-end on the
mapped inputs.

Duplicate policy (updated per v3.1 boundary / Codex receipt c69de166…): real
storage tolerates concurrent same-path same-digest duplicate lines; the candidate
now ACCEPTS such benign duplicates (same ``rel_path`` + same ``content_digest`` +
identical safe fields) and only rejects a different digest (``manifest_conflict``)
or a safe-field divergence (``manifest_duplicate_inconsistent``). Earlier review
recorded that the candidate previously rejected ANY same-``rel_path`` duplicate;
that limitation is now relaxed for benign same-digest duplicates. The candidate is
still NOT claimed compatible with all legal real manifests beyond this defined scope.
"""

import hashlib
from pathlib import Path

import pytest

from src.infrastructure.storage.local_storage import ManifestRead, ManifestRecord
from src.infrastructure.storage.page_byte_adapter import (
    build_actual_from_read,
    manifest_read_to_input,
)
from src.infrastructure.storage.page_byte_verifier import (
    ActualRead,
    ExpectedPageIdentity,
    ManifestInput,
    PageByteVerifier,
    PageByteVerifyError,
)

REL = "B/doc-1/orig/page-1.png"
MAX = 10_000_000


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _good_data(n: int = 10) -> bytes:
    return bytes((i % 256) for i in range(n))


def _expected(digest: str, length: int, rel: str = REL) -> ExpectedPageIdentity:
    return ExpectedPageIdentity(
        batch_id="B",
        slot_no=1,
        page_no=1,
        extension="png",
        canonical_rel_path=rel,
        role="orig",
        byte_length=length,
        expected_digest=digest,
    )


def _real_orig_record(rel: str, size: int, digest: str, page_no: int = 1) -> ManifestRecord:
    return ManifestRecord(
        manifest_version=1,
        rel_path=rel,
        page_no=page_no,
        role="orig",
        byte_size=size,
        content_digest=digest,
        params_digest=None,
        written_at="2026-10-28T00:00:00+00:00",
    )


def _real_source_record(rel: str, size: int, digest: str) -> ManifestRecord:
    return ManifestRecord(
        manifest_version=1,
        rel_path=rel,
        page_no=0,
        role="source",
        byte_size=size,
        content_digest=digest,
        params_digest=None,
        written_at="2026-10-28T00:00:00+00:00",
    )


def _assert_record_fields(
    r,
    *,
    manifest_version,
    rel_path,
    page_no,
    role,
    byte_size,
    content_digest,
    params_digest,
    written_at,
):
    # Assert each of the 8 ManifestRecord fields explicitly, in definition order,
    # so the mapping cannot silently drop or reorder a field.
    assert r.manifest_version == manifest_version
    assert r.rel_path == rel_path
    assert r.page_no == page_no
    assert r.role == role
    assert r.byte_size == byte_size
    assert r.content_digest == content_digest
    assert r.params_digest == params_digest
    assert r.written_at == written_at


def test_manifest_read_to_input_preserves_records_and_tail():
    data = _good_data(10)
    d = _digest(data)
    src_d = _digest(_good_data(20))
    src = _real_source_record("B/source/abc.pdf", 20, src_d)
    rec = _real_orig_record(REL, 10, d)
    real = ManifestRead(records=(src, rec), truncated_tail=False)
    mapped = manifest_read_to_input(real)
    assert isinstance(mapped, ManifestInput)
    assert len(mapped.records) == 2
    # Direct truncated_tail assertion (False and True both map verbatim).
    assert mapped.truncated_tail is False
    true_mapped = manifest_read_to_input(ManifestRead(records=(rec,), truncated_tail=True))
    assert true_mapped.truncated_tail is True
    # All 8 fields, in definition order, for BOTH records.
    _assert_record_fields(
        mapped.records[0],
        manifest_version=1,
        rel_path="B/source/abc.pdf",
        page_no=0,
        role="source",
        byte_size=20,
        content_digest=src_d,
        params_digest=None,
        written_at="2026-10-28T00:00:00+00:00",
    )
    _assert_record_fields(
        mapped.records[1],
        manifest_version=1,
        rel_path=REL,
        page_no=1,
        role="orig",
        byte_size=10,
        content_digest=d,
        params_digest=None,
        written_at="2026-10-28T00:00:00+00:00",
    )


def test_real_record_accepted_by_verifier():
    data = _good_data(10)
    d = _digest(data)
    real = ManifestRead(records=(_real_orig_record(REL, 10, d),), truncated_tail=False)
    mapped = manifest_read_to_input(real)
    # expected_digest is computed from the same in-memory data (write-time
    # self-computed, NOT an independent third-party cert) — matching how the
    # candidate is fed in the isolated test.
    actual = build_actual_from_read(REL, data)
    result = PageByteVerifier().verify(
        expected=_expected(d, 10), manifest=mapped, actual=actual, max_input_bytes=MAX
    )
    assert result.rel_path == REL
    assert result.slot_no == 1
    assert result.page_no == 1
    assert result.role == "orig"


def test_source_page_zero_mapped():
    data = _good_data(10)
    d = _digest(data)
    src = _real_source_record("B/source/abc.pdf", 20, _digest(_good_data(20)))
    real = ManifestRead(records=(src, _real_orig_record(REL, 10, d)), truncated_tail=False)
    mapped = manifest_read_to_input(real)
    result = PageByteVerifier().verify(
        expected=_expected(d, 10),
        manifest=mapped,
        actual=build_actual_from_read(REL, data),
        max_input_bytes=MAX,
    )
    assert result.role == "orig"


def test_truncated_tail_mapped_rejected():
    data = _good_data(10)
    d = _digest(data)
    real = ManifestRead(records=(_real_orig_record(REL, 10, d),), truncated_tail=True)
    mapped = manifest_read_to_input(real)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=mapped,
            actual=build_actual_from_read(REL, data),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "manifest_truncated"


def test_build_actual_from_read_length():
    data = _good_data(12)
    ar = build_actual_from_read("B/doc-1/orig/page-1.png", data)
    assert isinstance(ar, ActualRead)
    assert ar.rel_path == "B/doc-1/orig/page-1.png"
    assert ar.data == data
    assert ar.byte_length == len(data)


def test_adapter_does_not_open_file(monkeypatch):
    # Prove the adapter opens no file during the tested call: intercept the
    # builtin ``open`` and ``pathlib.Path.open`` for the duration of this test
    # window and assert neither is invoked. The adapter only wraps caller-supplied
    # bytes; it never opens a path itself.
    opened = []

    def _record_open(*args, **kwargs):
        opened.append((args, kwargs))
        raise AssertionError("unexpected file open during adapter call")

    monkeypatch.setattr("builtins.open", _record_open)
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: _record_open())

    data = _good_data(7)
    ar = build_actual_from_read("B/doc-2/orig/page-3.png", data)
    assert ar.data == data
    assert ar.byte_length == 7
    assert opened == [], "adapter must not open any file in the call window"


def test_version_passthrough():
    data = _good_data(10)
    d = _digest(data)
    rec_other = ManifestRecord(
        manifest_version=2,
        rel_path="B/doc-1/derived/page-1.png",
        page_no=1,
        role="derived",
        byte_size=15,
        content_digest=_digest(_good_data(15)),
        params_digest=None,
        written_at="2026-10-28T00:00:00+00:00",
    )
    real = ManifestRead(records=(rec_other, _real_orig_record(REL, 10, d)), truncated_tail=False)
    mapped = manifest_read_to_input(real)
    # version passed through unchanged; v5d still applies its own policy.
    assert mapped.records[0].manifest_version == 2
    assert mapped.records[1].manifest_version == 1


def test_duplicate_same_digest_accepted_via_manifest_read():
    # Policy updated per v3.1 boundary / Codex receipt c69de166…: real storage
    # tolerates concurrent same-path same-digest duplicate lines; the candidate now
    # ACCEPTS this benign duplicate instead of rejecting it. This test maps a real
    # ManifestRead (two identical source lines + one orig) through the adapter and
    # asserts verification succeeds, confirming the adapter mapping and the
    # verifier's agreed duplicate policy are consistent end-to-end. (Earlier review
    # recorded that the candidate previously rejected ANY same-rel_path duplicate;
    # that limitation is now relaxed for benign same-digest duplicates.)
    data = _good_data(10)
    d = _digest(data)
    dup_digest = _digest(_good_data(20))
    src_rel = "B/source/abc.pdf"
    recs = (
        _real_source_record(src_rel, 20, dup_digest),
        _real_source_record(src_rel, 20, dup_digest),  # identical rel_path + digest
        _real_orig_record(REL, 10, d),
    )
    real = ManifestRead(records=recs, truncated_tail=False)
    mapped = manifest_read_to_input(real)
    result = PageByteVerifier().verify(
        expected=_expected(d, 10),
        manifest=mapped,
        actual=build_actual_from_read(REL, data),
        max_input_bytes=MAX,
    )
    assert result.rel_path == REL
    assert result.role == "orig"
