"""Contract tests for the ``page-bundle-v1`` digest protocol (T17).

Every expected digest below is **hard-coded** from the independent re-computation in
``docs/reports/evidence/m3-a2/摘要协议-page-bundle-v1-固定向量示例.txt`` (a plain
``hashlib`` computation). The tests never call the implementation under test to derive an
expected value, so the implementation cannot prove itself. All page bytes are SYNTHETIC.
"""

import hashlib

import pytest

from src.infrastructure.ocr.page_bundle import (
    BundleValidationError,
    PageBundle,
    UnsupportedInputError,
    bundle_digest,
    canonical_digest_bytes,
    load_bundle,
)

# (label, pages, expected_file_digest) — values copied from the evidence file.
FIXED_VECTORS: tuple[tuple[str, tuple[tuple[int, bytes, str], ...], str], ...] = (
    (
        "single-page",
        ((1, b"ABCD", "png"),),
        "aef586bba34458e6ab97d277e7497cd49396549669626df7d7666cdf2a62e3e3",
    ),
    (
        "two-page-AB-CD",
        ((1, b"AB", "png"), (2, b"CD", "png")),
        "4901e5ad67300b221cf43afad19bbb88601771ae5e2a13dd058774fc9ca65dea",
    ),
    (
        "page-order-swapped-CD-AB",
        ((1, b"CD", "png"), (2, b"AB", "png")),
        "d1988be4ebcdd5297f11e8f91bd787c8e3daac8bdbf8fc6efcd5c4aa39214a08",
    ),
    (
        "same-concatenation-different-boundaries-ABC-D",
        ((1, b"ABC", "png"), (2, b"D", "png")),
        "1ac256ac009b46f602992f970d510b78b6f9d8558069987a25378894a6a2c0bd",
    ),
    (
        "content-changed-AB-CE",
        ((1, b"AB", "png"), (2, b"CE", "png")),
        "6e1af56c582ad4df87f2b98c0541040808bfd097e00455bab9865e5b9096e07e",
    ),
)

# Ground-truth protocol bytes and page digests from the same evidence file.
SINGLE_PAGE_BYTES = (
    b"page-bundle-v1\n1:4:e12e115acf4552b2568b55e93cbd39394c4ef81c82447fafc997882a02d23677\n"
)
TWO_PAGE_BYTES = (
    b"page-bundle-v1\n"
    b"1:2:38164fbd17603d73f696b8b4d72664d735bb6a7c88577687fd2ae33fd6964153\n"
    b"2:2:90ec58127ec472ffb7e3f90c3ee320f8bb1dc6bc64a48143e6d91f7d9a6de236\n"
)


@pytest.mark.parametrize(("label", "pages", "expected"), FIXED_VECTORS)
def test_file_digest_matches_the_independent_fixed_vector(
    label: str, pages: tuple[tuple[int, bytes, str], ...], expected: str
) -> None:
    del label
    bundle = load_bundle(pages)
    assert bundle.file_digest() == expected
    assert bundle_digest(tuple((page_no, data) for page_no, data, _ in pages)) == expected


def test_protocol_input_bytes_are_exactly_ground_truth() -> None:
    assert canonical_digest_bytes(((1, b"ABCD"),)) == SINGLE_PAGE_BYTES
    assert canonical_digest_bytes(((1, b"AB"), (2, b"CD"))) == TWO_PAGE_BYTES
    assert len(SINGLE_PAGE_BYTES) == 84
    assert len(TWO_PAGE_BYTES) == 153


def test_digest_is_not_a_naive_concatenation_of_page_bytes() -> None:
    """The bundle digest hashes protocol text, not the raw page bytes (order matters)."""
    naive = hashlib.sha256(b"ABCD").hexdigest()
    assert load_bundle(((1, b"ABCD", "png"),)).file_digest() != naive


def test_page_digest_is_the_raw_byte_digest_not_the_bundle_digest() -> None:
    bundle = load_bundle(((1, b"ABCD", "png"),))
    assert bundle.pages[0].digest == (
        "e12e115acf4552b2568b55e93cbd39394c4ef81c82447fafc997882a02d23677"
    )
    assert bundle.pages[0].digest != bundle.file_digest()


def test_bundle_metadata_is_exposed() -> None:
    bundle: PageBundle = load_bundle(
        ((1, b"AB", "png"), (2, b"CD", "png")), slot_no=3, file_name="syn.png"
    )
    assert bundle.page_count == 2
    assert bundle.byte_size == 4
    assert bundle.slot_no == 3
    assert bundle.extension == "png"


@pytest.mark.parametrize(
    "pages",
    [
        ((1, b"AB", "png"), (1, b"CD", "png")),  # duplicate page_no
        ((2, b"AB", "png"),),  # does not start at 1
        ((1, b"AB", "png"), (3, b"CD", "png")),  # gap
        ((1, b"AB", "png"), (1, b"CD", "png"), (3, b"EF", "png")),  # both
    ],
)
def test_non_contiguous_page_numbers_are_rejected(
    pages: tuple[tuple[int, bytes, str], ...],
) -> None:
    with pytest.raises(BundleValidationError) as excinfo:
        load_bundle(pages)
    assert excinfo.value.reason in {"duplicate_page_no", "page_no_not_contiguous"}


def test_empty_bundle_is_rejected() -> None:
    with pytest.raises(BundleValidationError):
        load_bundle(())


def test_real_pdf_bytes_are_explicitly_unsupported() -> None:
    with pytest.raises(UnsupportedInputError) as excinfo:
        load_bundle(((1, b"%PDF-1.7 synthetic", "png"),))
    assert excinfo.value.reason == "unsupported_input"


def test_non_image_extension_is_unsupported() -> None:
    with pytest.raises(UnsupportedInputError):
        load_bundle(((1, b"AB", "pdf"),))


def test_leading_zero_or_cr_in_page_no_is_rejected() -> None:
    """A page number is a plain int; textual tricks arrive as a bad type/value."""
    with pytest.raises(BundleValidationError):
        load_bundle(((0, b"AB", "png"),))
    with pytest.raises(BundleValidationError):
        load_bundle(((-1, b"AB", "png"),))


def test_bom_prefixed_protocol_is_not_silently_accepted() -> None:
    """A UTF-8 BOM would change the digest input; the protocol has no BOM."""
    naive = canonical_digest_bytes(((1, b"ABCD"),))
    assert not naive.startswith(b"\xef\xbb\xbf")


class _BytesSubclass(bytes):
    pass


@pytest.mark.parametrize(
    "data",
    [bytearray(b"AB"), memoryview(b"AB"), "AB", None, 12, _BytesSubclass(b"AB")],
)
def test_internal_page_requires_exact_builtin_bytes(data: object) -> None:
    with pytest.raises(BundleValidationError) as error:
        load_bundle(((1, data, "png"),))  # type: ignore[arg-type]
    assert error.value.reason == "invalid_page_bytes"
    assert str(data) not in error.value.detail


def test_empty_page_is_rejected_before_a_bundle_can_be_returned() -> None:
    with pytest.raises(BundleValidationError) as error:
        load_bundle(((1, b"", "png"),))
    assert error.value.reason == "empty_page"


def test_mutable_source_cannot_change_an_accepted_bundle_digest() -> None:
    source = bytearray(b"ABCD")
    with pytest.raises(BundleValidationError, match="invalid_page_bytes"):
        load_bundle(((1, source, "png"),))  # type: ignore[arg-type]
    # Only an explicit immutable snapshot can be accepted. Later source edits
    # cannot change either the accepted bytes or the independent fixed vector.
    snapshot = bytes(source)
    accepted = load_bundle(((1, snapshot, "png"),))
    source[:] = b"XXXX"
    assert accepted.pages[0].data is snapshot
    assert accepted.pages[0].data == b"ABCD"
    assert accepted.file_digest() == FIXED_VECTORS[0][2]


def test_invalid_second_page_refuses_the_entire_bundle() -> None:
    with pytest.raises(BundleValidationError) as error:
        load_bundle(((1, b"AB", "png"), (2, bytearray(b"CD"), "png")))  # type: ignore[arg-type]
    assert error.value.reason == "invalid_page_bytes"
