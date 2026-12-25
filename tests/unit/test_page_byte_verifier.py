"""Pure-fake tests for the isolated ``PageByteVerifier`` candidate.

These tests call the verifier DIRECTLY with constructed in-memory inputs; they
do not rely on a reader/fixture raising on its own. No real filesystem, OCR,
database, network, or binary is touched. Run scope (per boundary doc): only this
file plus related format/static checks.
"""

from hashlib import sha256
from threading import Thread

import pytest

from src.infrastructure.storage.page_byte_verifier import (
    ROLE_DERIVED,
    ROLE_ORIG,
    ROLE_SOURCE,
    ActualRead,
    ExpectedPageIdentity,
    ManifestInput,
    ManifestRecord,
    PageByteVerifier,
    PageByteVerifyError,
)

MAX = 2_000_000
REL = "B/doc-1/orig/page-1.png"


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def _good_data(n: int = 10) -> bytes:
    return bytes((i % 256) for i in range(n))


def _other_data(n: int = 10) -> bytes:
    return bytes((255 - (i % 256)) for i in range(n))


def _expected(
    digest: str, length: int, rel: str = REL, role: str = ROLE_ORIG
) -> ExpectedPageIdentity:
    return ExpectedPageIdentity(
        batch_id="B",
        slot_no=1,
        page_no=1,
        extension="png",
        canonical_rel_path=rel,
        role=role,
        byte_length=length,
        expected_digest=digest,
    )


def _expected_custom(
    batch: str, slot: int, page: int, ext: str, rel: str, digest: str, length: int
) -> ExpectedPageIdentity:
    return ExpectedPageIdentity(
        batch_id=batch,
        slot_no=slot,
        page_no=page,
        extension=ext,
        canonical_rel_path=rel,
        role=ROLE_ORIG,
        byte_length=length,
        expected_digest=digest,
    )


def _record(
    rel: str,
    size: int,
    digest: str,
    role: str = ROLE_ORIG,
    page_no: int = 1,
    written_at: str = "2026-10-28T00:00:00+00:00",
) -> ManifestRecord:
    return ManifestRecord(
        manifest_version=1,
        rel_path=rel,
        page_no=page_no,
        role=role,
        byte_size=size,
        content_digest=digest,
        params_digest=None,
        written_at=written_at,
    )


def _manifest(records, truncated: bool = False) -> ManifestInput:
    return ManifestInput(records=tuple(records), truncated_tail=truncated)


def _actual(data: bytes, rel: str = REL) -> ActualRead:
    return ActualRead(rel_path=rel, data=data, byte_length=len(data))


def _happy() -> tuple[ExpectedPageIdentity, ManifestInput, ActualRead]:
    data = _good_data(10)
    d = _digest(data)
    return _expected(d, 10), _manifest([_record(REL, 10, d)]), _actual(data)


# --- happy ------------------------------------------------------------------


def test_happy():
    expected, manifest, actual = _happy()
    result = PageByteVerifier().verify(
        expected=expected, manifest=manifest, actual=actual, max_input_bytes=MAX
    )
    assert isinstance(result, object)
    assert result.content_digest == _digest(_good_data(10))
    assert result.byte_length == 10
    assert result.page_no == 1
    assert result.slot_no == 1
    assert result.role == ROLE_ORIG
    assert result.rel_path == REL


def test_stateless_reused_instance():
    v = PageByteVerifier()
    a = _happy()
    b = _happy()
    r1 = v.verify(expected=a[0], manifest=a[1], actual=a[2], max_input_bytes=MAX)
    r2 = v.verify(expected=b[0], manifest=b[1], actual=b[2], max_input_bytes=MAX)
    assert r1.content_digest == r2.content_digest


# --- identity / type / empty ------------------------------------------------


@pytest.mark.parametrize(
    "mut",
    [
        lambda e: ExpectedPageIdentity(
            "B", 1, 1, "png", "", ROLE_ORIG, 10, _digest(_good_data(10))
        ),
        lambda e: ExpectedPageIdentity(
            "", 1, 1, "png", REL, ROLE_ORIG, 10, _digest(_good_data(10))
        ),
        lambda e: ExpectedPageIdentity("B", 1, 1, "", REL, ROLE_ORIG, 10, _digest(_good_data(10))),
        lambda e: ExpectedPageIdentity("B", 1, 1, "png", REL, "", 10, _digest(_good_data(10))),
        lambda e: ExpectedPageIdentity("B", 1, 1, "png", REL, ROLE_ORIG, 10, ""),
    ],
)
def test_empty_fields(mut):
    bad = mut(None)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=bad, manifest=_happy()[1], actual=_happy()[2], max_input_bytes=MAX
        )
    assert exc.value.reason in {
        "empty_path",
        "empty_batch",
        "empty_extension",
        "empty_role",
        "empty_expected_digest",
    }


def test_illegal_digest():
    bad = ExpectedPageIdentity("B", 1, 1, "png", REL, ROLE_ORIG, 10, "z" * 64)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=bad, manifest=_happy()[1], actual=_happy()[2], max_input_bytes=MAX
        )
    assert exc.value.reason == "illegal_digest"


def test_absolute_path():
    bad = ExpectedPageIdentity(
        "B", 1, 1, "png", "/etc/passwd", ROLE_ORIG, 10, _digest(_good_data(10))
    )
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=bad, manifest=_happy()[1], actual=_happy()[2], max_input_bytes=MAX
        )
    assert exc.value.reason == "path_escape"


def test_relative_escape():
    bad = ExpectedPageIdentity("B", 1, 1, "png", "../x", ROLE_ORIG, 10, _digest(_good_data(10)))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=bad, manifest=_happy()[1], actual=_happy()[2], max_input_bytes=MAX
        )
    assert exc.value.reason == "path_escape"


def test_illegal_batch():
    bad = _expected_custom("B/x", 1, 1, "png", REL, _digest(_good_data(10)), 10)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=bad, manifest=_happy()[1], actual=_happy()[2], max_input_bytes=MAX
        )
    assert exc.value.reason == "illegal_batch"


def test_illegal_extension():
    bad = _expected_custom("B", 1, 1, "png.", REL, _digest(_good_data(10)), 10)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=bad, manifest=_happy()[1], actual=_happy()[2], max_input_bytes=MAX
        )
    assert exc.value.reason == "illegal_extension"


def test_over_limit_expected():
    d = _digest(_good_data(10))
    bad = ExpectedPageIdentity("B", 1, 1, "png", REL, ROLE_ORIG, MAX + 1, d)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=bad,
            manifest=_manifest([_record(REL, 10, d)]),
            actual=_actual(_good_data(10)),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "over_limit"


def test_over_limit_actual():
    data = _good_data(MAX + 5)
    d = _digest(data)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, len(data)),
            manifest=_manifest([_record(REL, len(data), d)]),
            actual=_actual(data),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "over_limit"


# --- strict types / ranges --------------------------------------------------


def test_max_is_bool():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d)]),
            actual=_actual(_good_data(10)),
            max_input_bytes=True,  # type: ignore[arg-type]
        )
    assert exc.value.reason == "type_error"


def test_slot_is_negative():
    d = _digest(_good_data(10))
    bad = _expected_custom("B", -1, 1, "png", REL, d, 10)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=bad, manifest=_happy()[1], actual=_happy()[2], max_input_bytes=MAX
        )
    assert exc.value.reason == "range_error"


def test_slot_is_bool():
    d = _digest(_good_data(10))
    bad = _expected_custom("B", True, 1, "png", REL, d, 10)  # type: ignore[arg-type]
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=bad, manifest=_happy()[1], actual=_happy()[2], max_input_bytes=MAX
        )
    assert exc.value.reason == "type_error"


def test_page_is_bool():
    d = _digest(_good_data(10))
    bad = _expected_custom("B", 1, True, "png", REL, d, 10)  # type: ignore[arg-type]
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=bad, manifest=_happy()[1], actual=_happy()[2], max_input_bytes=MAX
        )
    assert exc.value.reason == "type_error"


def test_page_is_zero():
    d = _digest(_good_data(10))
    bad = _expected_custom("B", 1, 0, "png", REL, d, 10)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=bad, manifest=_happy()[1], actual=_happy()[2], max_input_bytes=MAX
        )
    assert exc.value.reason == "range_error"


def test_truncated_tail_is_int():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d)], truncated=0),  # type: ignore[arg-type]
            actual=_actual(_good_data(10)),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "type_error"


def test_version_is_bool():
    d = _digest(_good_data(10))
    rec = ManifestRecord(
        manifest_version=True,  # type: ignore[arg-type]
        rel_path=REL,
        page_no=1,
        role=ROLE_ORIG,
        byte_size=10,
        content_digest=d,
        params_digest=None,
        written_at="2026-10-28T00:00:00+00:00",
    )
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([rec]),
            actual=_actual(_good_data(10)),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "type_error"


def test_actual_byte_length_bool():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d)]),
            actual=ActualRead(rel_path=REL, data=_good_data(10), byte_length=True),  # type: ignore[arg-type]
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "type_error"


def test_actual_byte_length_negative():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d)]),
            actual=ActualRead(rel_path=REL, data=_good_data(10), byte_length=-1),  # type: ignore[arg-type]
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "range_error"


# --- identity/path binding (cross-contradiction) ----------------------------


def test_slot_zero_legal():
    rel = "B/doc-0/orig/page-1.png"
    data = _good_data(10)
    d = _digest(data)
    exp = _expected_custom("B", 0, 1, "png", rel, d, 10)
    man = _manifest([_record(rel, 10, d)])
    act = _actual(data, rel=rel)
    result = PageByteVerifier().verify(expected=exp, manifest=man, actual=act, max_input_bytes=MAX)
    assert result.slot_no == 0
    assert result.rel_path == rel


def test_cross_batch_mismatch():
    data = _good_data(10)
    d = _digest(data)
    exp = _expected_custom("A", 1, 1, "png", "B/doc-1/orig/page-1.png", d, 10)
    man = _manifest([_record("B/doc-1/orig/page-1.png", 10, d)])
    act = _actual(data, rel="B/doc-1/orig/page-1.png")
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(expected=exp, manifest=man, actual=act, max_input_bytes=MAX)
    assert exc.value.reason == "path_identity_mismatch"


def test_cross_slot_mismatch():
    data = _good_data(10)
    d = _digest(data)
    exp = _expected_custom("B", 99, 1, "png", "B/doc-1/orig/page-1.png", d, 10)
    man = _manifest([_record("B/doc-1/orig/page-1.png", 10, d)])
    act = _actual(data, rel="B/doc-1/orig/page-1.png")
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(expected=exp, manifest=man, actual=act, max_input_bytes=MAX)
    assert exc.value.reason == "path_identity_mismatch"


def test_cross_page_mismatch():
    data = _good_data(10)
    d = _digest(data)
    exp = _expected_custom("B", 1, 2, "png", "B/doc-1/orig/page-1.png", d, 10)
    man = _manifest([_record("B/doc-1/orig/page-1.png", 10, d)])
    act = _actual(data, rel="B/doc-1/orig/page-1.png")
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(expected=exp, manifest=man, actual=act, max_input_bytes=MAX)
    assert exc.value.reason == "path_identity_mismatch"


def test_extension_mismatch():
    data = _good_data(10)
    d = _digest(data)
    exp = _expected_custom("B", 1, 1, "jpg", "B/doc-1/orig/page-1.png", d, 10)
    man = _manifest([_record("B/doc-1/orig/page-1.png", 10, d)])
    act = _actual(data, rel="B/doc-1/orig/page-1.png")
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(expected=exp, manifest=man, actual=act, max_input_bytes=MAX)
    assert exc.value.reason == "path_identity_mismatch"


# --- manifest completeness --------------------------------------------------


def test_manifest_missing():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record("OTHER/doc-1/orig/page-2.png", 10, d)]),
            actual=_actual(_good_data(10)),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "manifest_missing"


def test_manifest_truncated():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d)], truncated=True),
            actual=_actual(_good_data(10)),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "manifest_truncated"


def test_same_digest_duplicate_target_accepted():
    # Per v3.1 boundary / Codex receipt c69de166…: same rel_path + same digest +
    # identical safe fields is a benign (tolerated concurrent) duplicate and is
    # ACCEPTED (no longer rejected with manifest_duplicate). The earlier rejection
    # was a candidate limitation recorded in prior review; it is now relaxed.
    d = _digest(_good_data(10))
    result = PageByteVerifier().verify(
        expected=_expected(d, 10),
        manifest=_manifest([_record(REL, 10, d), _record(REL, 10, d)]),
        actual=_actual(_good_data(10)),
        max_input_bytes=MAX,
    )
    assert result.rel_path == REL
    assert result.content_digest == d


def test_manifest_conflict():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d), _record(REL, 10, "a" * 64)]),
            actual=_actual(_good_data(10)),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "manifest_conflict"


def test_role_mismatch():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d, role="derived")]),
            actual=_actual(_good_data(10)),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "role_mismatch"


def test_role_not_orig():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10, role="derived"),
            manifest=_manifest([_record(REL, 10, d, role="derived")]),
            actual=_actual(_good_data(10)),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "role_not_orig"


def test_page_mismatch():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d, page_no=2)]),
            actual=_actual(_good_data(10)),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "page_mismatch"


# --- path / length / actual ------------------------------------------------


def test_actual_path_mismatch():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d)]),
            actual=_actual(_good_data(10), rel="OTHER/x"),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "actual_path_mismatch"


def test_actual_not_bytes():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d)]),
            actual=ActualRead(rel_path=REL, data="not-bytes", byte_length=10),  # type: ignore[arg-type]
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "type_error"


def test_actual_len_field_mismatch():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d)]),
            actual=ActualRead(rel_path=REL, data=_good_data(10), byte_length=9),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "actual_len_field_mismatch"


def test_length_mismatch_expected_vs_record():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 9, d)]),
            actual=_actual(_good_data(10)),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "length_mismatch"


def test_length_mismatch_actual_vs_record():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d)]),
            actual=_actual(_good_data(9)),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "length_mismatch"


# --- digest ----------------------------------------------------------------


def test_digest_tamper_actual():
    d = _digest(_good_data(10))
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d)]),
            actual=_actual(_other_data(10)),  # same length, different content
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "digest_mismatch"


def test_digest_mismatch_manifest():
    data = _good_data(10)
    d = _digest(data)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, "a" * 64)]),  # fabricated record
            actual=_actual(data),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "digest_mismatch"


# --- concurrency: no shared mutable state ----------------------------------


def test_concurrency_distinct_pages():
    errors = []
    results = {}

    def work(page_no: int):
        try:
            data = _good_data(8 + page_no)
            d = _digest(data)
            rel = f"B/doc-1/orig/page-{page_no}.png"
            exp = _expected_custom("B", 1, page_no, "png", rel, d, len(data))
            man = _manifest([_record(rel, len(data), d, page_no=page_no)])
            act = _actual(data, rel=rel)
            r = PageByteVerifier().verify(
                expected=exp, manifest=man, actual=act, max_input_bytes=MAX
            )
            results[page_no] = r.page_no
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [Thread(target=work, args=(n,)) for n in range(1, 33)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, [type(e).__name__ for e in errors]
    assert results == {n: n for n in range(1, 33)}


# --- source role (page 0 sentinel) + batch component strictness -------------


def test_source_plus_orig_accept():
    data = _good_data(10)
    d = _digest(data)
    src_rel = "B/source/abc.pdf"
    src_rec = ManifestRecord(
        manifest_version=1,
        rel_path=src_rel,
        page_no=0,
        role=ROLE_SOURCE,
        byte_size=20,
        content_digest=_digest(_good_data(20)),
        params_digest=None,
        written_at="2026-10-28T00:00:00+00:00",
    )
    man = _manifest([src_rec, _record(REL, 10, d)])
    exp = _expected(d, 10)
    act = _actual(data)
    result = PageByteVerifier().verify(expected=exp, manifest=man, actual=act, max_input_bytes=MAX)
    assert result.rel_path == REL
    assert result.slot_no == 1
    assert result.page_no == 1
    assert result.role == ROLE_ORIG


def test_source_page_number_wrong():
    data = _good_data(10)
    d = _digest(data)
    src_rel = "B/source/abc.pdf"
    src_rec = ManifestRecord(
        manifest_version=1,
        rel_path=src_rel,
        page_no=1,
        role=ROLE_SOURCE,
        byte_size=20,
        content_digest=_digest(_good_data(20)),
        params_digest=None,
        written_at="2026-10-28T00:00:00+00:00",
    )
    man = _manifest([src_rec, _record(REL, 10, d)])
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=man,
            actual=_actual(data),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "role_page_mismatch"


def test_batch_dot_component():
    d = _digest(_good_data(10))
    bad = _expected_custom(".", 1, 1, "png", REL, d, 10)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=bad, manifest=_happy()[1], actual=_happy()[2], max_input_bytes=MAX
        )
    assert exc.value.reason == "illegal_batch"


def test_batch_trailing_newline():
    d = _digest(_good_data(10))
    bad = _expected_custom("B\n", 1, 1, "png", REL, d, 10)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=bad, manifest=_happy()[1], actual=_happy()[2], max_input_bytes=MAX
        )
    assert exc.value.reason == "illegal_batch"


def test_batch_with_dot_legal():
    rel = "B.2/doc-1/orig/page-1.png"
    data = _good_data(10)
    d = _digest(data)
    exp = _expected_custom("B.2", 1, 1, "png", rel, d, 10)
    man = _manifest([_record(rel, 10, d)])
    act = _actual(data, rel=rel)
    result = PageByteVerifier().verify(expected=exp, manifest=man, actual=act, max_input_bytes=MAX)
    assert result.rel_path == rel


# --- whole-manifest duplicate/conflict (incl. non-target records) -----------


def _src_record(rel: str, digest: str, size: int = 20) -> ManifestRecord:
    return ManifestRecord(
        manifest_version=1,
        rel_path=rel,
        page_no=0,
        role=ROLE_SOURCE,
        byte_size=size,
        content_digest=digest,
        params_digest=None,
        written_at="2026-10-28T00:00:00+00:00",
    )


def _der_record(rel: str, digest: str, page_no: int, size: int = 15) -> ManifestRecord:
    return ManifestRecord(
        manifest_version=1,
        rel_path=rel,
        page_no=page_no,
        role=ROLE_DERIVED,
        byte_size=size,
        content_digest=digest,
        params_digest=None,
        written_at="2026-10-28T00:00:00+00:00",
    )


def test_same_digest_duplicate_nontarget_source_accepted():
    # Non-target (source) same rel_path + same digest duplicates are benign too
    # (tolerated concurrent appends); verification still succeeds on the target.
    data = _good_data(10)
    d = _digest(data)
    src_rel = "B/source/abc.pdf"
    src_d = _digest(_good_data(20))
    man = _manifest([_src_record(src_rel, src_d), _src_record(src_rel, src_d), _record(REL, 10, d)])
    result = PageByteVerifier().verify(
        expected=_expected(d, 10),
        manifest=man,
        actual=_actual(data),
        max_input_bytes=MAX,
    )
    assert result.rel_path == REL
    assert result.role == ROLE_ORIG


def test_nontarget_samepath_conflict():
    data = _good_data(10)
    d = _digest(data)
    src_rel = "B/source/abc.pdf"
    man = _manifest(
        [
            _src_record(src_rel, _digest(_good_data(20))),
            _src_record(src_rel, _digest(_good_data(21))),
            _record(REL, 10, d),
        ]
    )
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=man,
            actual=_actual(data),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "manifest_conflict"


def test_multi_role_multi_path_normal():
    data = _good_data(10)
    d = _digest(data)
    src_rel = "B/source/abc.pdf"
    der_rel = "B/doc-1/derived/page-1.png"
    man = _manifest(
        [
            _src_record(src_rel, _digest(_good_data(20))),
            _der_record(der_rel, _digest(_good_data(15)), page_no=1),
            _record(REL, 10, d),
        ]
    )
    result = PageByteVerifier().verify(
        expected=_expected(d, 10),
        manifest=man,
        actual=_actual(data),
        max_input_bytes=MAX,
    )
    assert result.rel_path == REL
    assert result.role == ROLE_ORIG
    assert result.page_no == 1


# --- v3.1 duplicate/conflict policy (Codex receipt c69de166…) ---------------


def test_same_digest_written_at_differs_accepted():
    # Same rel_path + same digest + identical safe fields; written_at may differ
    # (audit time info) and must NOT cause rejection.
    data = _good_data(10)
    d = _digest(data)
    rec_a = _record(REL, 10, d, written_at="2026-10-28T00:00:00+00:00")
    rec_b = _record(REL, 10, d, written_at="2026-10-29T00:00:00+00:00")
    result = PageByteVerifier().verify(
        expected=_expected(d, 10),
        manifest=_manifest([rec_a, rec_b]),
        actual=_actual(data),
        max_input_bytes=MAX,
    )
    assert result.rel_path == REL
    assert result.content_digest == d


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: ManifestRecord(  # manifest_version
            manifest_version=2,
            rel_path=r.rel_path,
            page_no=r.page_no,
            role=r.role,
            byte_size=r.byte_size,
            content_digest=r.content_digest,
            params_digest=r.params_digest,
            written_at=r.written_at,
        ),
        lambda r: ManifestRecord(  # page_no
            manifest_version=r.manifest_version,
            rel_path=r.rel_path,
            page_no=2,
            role=r.role,
            byte_size=r.byte_size,
            content_digest=r.content_digest,
            params_digest=r.params_digest,
            written_at=r.written_at,
        ),
        lambda r: ManifestRecord(  # role
            manifest_version=r.manifest_version,
            rel_path=r.rel_path,
            page_no=r.page_no,
            role=ROLE_DERIVED,
            byte_size=r.byte_size,
            content_digest=r.content_digest,
            params_digest=r.params_digest,
            written_at=r.written_at,
        ),
        lambda r: ManifestRecord(  # byte_size
            manifest_version=r.manifest_version,
            rel_path=r.rel_path,
            page_no=r.page_no,
            role=r.role,
            byte_size=11,
            content_digest=r.content_digest,
            params_digest=r.params_digest,
            written_at=r.written_at,
        ),
        lambda r: ManifestRecord(  # params_digest
            manifest_version=r.manifest_version,
            rel_path=r.rel_path,
            page_no=r.page_no,
            role=r.role,
            byte_size=r.byte_size,
            content_digest=r.content_digest,
            params_digest="deadbeef",
            written_at=r.written_at,
        ),
    ],
)
def test_safe_field_conflict_rejected(mutate):
    # Any divergence among the five safe fields (manifest_version, page_no, role,
    # byte_size, params_digest) for the SAME rel_path + SAME digest is rejected
    # with manifest_duplicate_inconsistent (fail closed). written_at is excluded.
    data = _good_data(10)
    d = _digest(data)
    base = _record(REL, 10, d)
    other = mutate(base)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([base, other]),
            actual=_actual(data),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "manifest_duplicate_inconsistent"


def _mixed_three(rel, d_a, d_b, order):
    # Three records for one rel_path with digests following `order` ("a"/"b");
    # the two "a" entries are identical and the two "b" entries are identical.
    rec_a = _record(rel, 10, d_a)
    rec_b = _record(rel, 10, d_b)
    return [rec_a if x == "a" else rec_b for x in order]


def test_mixed_three_diff_digest_all_orders_rejected():
    # Three records for one rel_path with two distinct digests, in ANY order, must
    # be rejected due to the different digest (manifest_conflict). Covers every
    # permutation (A/B/A, A/A/B, B/A/A, …): the group has >1 distinct digest, so
    # the outcome is order-independent.
    data = _good_data(10)
    d = _digest(data)
    rel = "B/source/abc.pdf"
    d_a = _digest(_good_data(20))
    d_b = _digest(_good_data(21))
    for order in ("aba", "aab", "baa", "abb", "bab", "bba"):
        man = _manifest(_mixed_three(rel, d_a, d_b, order) + [_record(REL, 10, d)])
        with pytest.raises(PageByteVerifyError) as exc:
            PageByteVerifier().verify(
                expected=_expected(d, 10),
                manifest=man,
                actual=_actual(data),
                max_input_bytes=MAX,
            )
        assert exc.value.reason == "manifest_conflict", order


def test_mixed_three_diff_digest_with_aa_prime_all_orders_conflict():
    # Critical order-independence permutation (Codex read-only review): the group
    # holds A and A' sharing the SAME content_digest but DIFFERENT safe fields
    # (page_no here), plus B with a DIFFERENT digest. Because a different digest is
    # present, the outcome MUST be manifest_conflict for EVERY permutation,
    # independent of traversal order. A naive guard that checks safe-field
    # consistency before the different-digest check would mis-report A/A'/B as
    # manifest_duplicate_inconsistent (safe fields differ) while A'/A/B etc. would
    # surface the different digest first -- violating order-independence. All six
    # permutations of the three distinct records are asserted; every single record
    # is independently legal so no per-record type/scope error masks the case.
    data = _good_data(10)
    d = _digest(data)
    rel = "B/source/abc.pdf"
    d_a = _digest(_good_data(20))
    d_b = _digest(_good_data(21))
    rec_a = _record(rel, 10, d_a)  # A: page_no defaults to 1
    rec_ap = _record(rel, 10, d_a, page_no=2)  # A': same digest d_a, safe fields differ (page_no)
    rec_b = _record(rel, 10, d_b)  # B: different digest
    pool = {"a": rec_a, "p": rec_ap, "b": rec_b}
    for order in ("apb", "abp", "pab", "pba", "bap", "bpa"):
        man = _manifest([pool[c] for c in order] + [_record(REL, 10, d)])
        with pytest.raises(PageByteVerifyError) as exc:
            PageByteVerifier().verify(
                expected=_expected(d, 10),
                manifest=man,
                actual=_actual(data),
                max_input_bytes=MAX,
            )
        assert exc.value.reason == "manifest_conflict", order


def test_truncated_not_hidden_by_dedup():
    # A truncated tail must still be rejected even when the manifest also contains
    # a benign same-digest duplicate; dedup must not mask the truncation.
    data = _good_data(10)
    d = _digest(data)
    man = _manifest([_record(REL, 10, d), _record(REL, 10, d)], truncated=True)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=man,
            actual=_actual(data),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "manifest_truncated"


def test_type_error_not_hidden_by_dedup():
    # A malformed record (invalid content_digest) must still raise type_error even
    # alongside a duplicate; per-record checks run BEFORE dedup, so it is not masked.
    data = _good_data(10)
    d = _digest(data)
    bad = ManifestRecord(
        manifest_version=1,
        rel_path=REL,
        page_no=1,
        role=ROLE_ORIG,
        byte_size=10,
        content_digest="not-a-hex",
        params_digest=None,
        written_at="2026-10-28T00:00:00+00:00",
    )
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=_manifest([_record(REL, 10, d), bad]),
            actual=_actual(data),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "type_error"


# --- malformed containers (fail closed, no AttributeError) ------------------


def test_expected_none():
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=None, manifest=_happy()[1], actual=_happy()[2], max_input_bytes=MAX
        )
    assert exc.value.reason == "type_error"


def test_manifest_records_contains_none():
    d = _digest(_good_data(10))
    bad_manifest = ManifestInput(records=(_record(REL, 10, d), None), truncated_tail=False)
    with pytest.raises(PageByteVerifyError) as exc:
        PageByteVerifier().verify(
            expected=_expected(d, 10),
            manifest=bad_manifest,
            actual=_actual(_good_data(10)),
            max_input_bytes=MAX,
        )
    assert exc.value.reason == "type_error"
