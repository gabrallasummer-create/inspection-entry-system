"""Synthetic page-bundle loading and the single content-digest protocol ``page-bundle-v1``.

Every supported input (a single image included) is normalised into a **page bundle**:
an ordered set of pages plus bundle-level metadata (``slot_no``, ``page_no``,
``byte_size``, extension). This module performs **no IO** — it works on in-memory
bytes handed in by the caller, so the digest protocol is a pure function.

The digest protocol (scope §10.0, frozen, D7) is:

* the digest input is UTF-8 **without BOM**, every line terminated by ``LF`` (the last
  line included);
* line 1 is the literal ``page-bundle-v1``;
* then, in ascending ``page_no`` order, ``<decimal page_no>:<decimal byte_length>:<64
  lowercase hex page_digest>``;
* no spaces, no CR, no leading zeros, and no other fields;
* ``file_digest`` (the *bundle* digest) is ``SHA-256`` of exactly those bytes.

Naming discipline: the bundle digest is ``file_digest``; a page's raw byte digest is
``page_digest``. They are never mixed.
"""

import hashlib
import re
from dataclasses import dataclass

# The frozen protocol identifier; a change must bump the version (scope D7).
DIGEST_PROTOCOL = "page-bundle-v1"

# Image extensions only — a real PDF is explicitly unsupported (scope §10.0).
ALLOWED_EXTENSIONS: tuple[str, ...] = ("png", "jpg", "jpeg", "tif")

PDF_MAGIC = b"%PDF"

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_EXTENSION = re.compile(r"^[A-Za-z0-9]{1,16}$")


class BundleError(Exception):
    """Base class for bundle input problems (non-retryable, ``load`` stage)."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


class BundleValidationError(BundleError):
    """The bundle structure is illegal (duplicate/gap page numbers, bad extension)."""


class UnsupportedInputError(BundleError):
    """The input type is not supported at all (e.g. a real PDF)."""


def page_digest(data: bytes) -> str:
    """SHA-256 of a page's raw bytes, lowercase hex (``page_digest``, not ``file_digest``)."""
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, slots=True)
class BundlePage:
    """One page: contiguous ``page_no`` (1..N) plus its raw bytes and extension."""

    page_no: int
    data: bytes
    extension: str

    @property
    def byte_length(self) -> int:
        return len(self.data)

    @property
    def digest(self) -> str:
        """This page's ``page_digest`` — SHA-256 of the raw bytes."""
        return page_digest(self.data)


@dataclass(frozen=True, slots=True)
class PageBundle:
    """An ordered, validated page bundle plus bundle-level metadata."""

    slot_no: int
    file_name: str
    pages: tuple[BundlePage, ...]

    @property
    def page_count(self) -> int:
        return len(self.pages)

    @property
    def byte_size(self) -> int:
        return sum(page.byte_length for page in self.pages)

    @property
    def extension(self) -> str:
        """Extension of the first page (a single-bundle upload shares one extension)."""
        return self.pages[0].extension

    def digest_bytes(self) -> bytes:
        """The exact protocol bytes whose SHA-256 is the bundle ``file_digest``."""
        return canonical_digest_bytes(tuple((page.page_no, page.data) for page in self.pages))

    def file_digest(self) -> str:
        """The ``page-bundle-v1`` bundle digest (lowercase hex)."""
        return hashlib.sha256(self.digest_bytes()).hexdigest()


def canonical_digest_bytes(pages: tuple[tuple[int, bytes], ...]) -> bytes:
    """Build the protocol input bytes from ``(page_no, data)`` pairs.

    The pairs are ordered by ``page_no`` here, so the digest is order-sensitive on the
    *declared* page numbers and preserved page bytes, and never on metadata.
    """
    ordered = sorted(pages, key=lambda item: item[0])
    parts: list[bytes] = [f"{DIGEST_PROTOCOL}\n".encode()]
    for page_no, data in ordered:
        digest = page_digest(data)
        parts.append(f"{page_no}:{len(data)}:{digest}\n".encode())
    return b"".join(parts)


def bundle_digest(pages: tuple[tuple[int, bytes], ...]) -> str:
    """Bundle digest of raw ``(page_no, data)`` pairs (convenience for tests/tools)."""
    return hashlib.sha256(canonical_digest_bytes(pages)).hexdigest()


def verify_digest_text(text: str) -> str:
    """Validate a protocol text and return its ``SHA-256`` — an independent checker.

    Used by tests to re-derive expected values without calling the bundle builder.
    """
    raw = text.encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def load_bundle(
    pages: tuple[tuple[int, bytes, str], ...],
    *,
    slot_no: int = 0,
    file_name: str = "",
    allowed_extensions: tuple[str, ...] = ALLOWED_EXTENSIONS,
    max_pages: int | None = None,
    max_file_bytes: int | None = None,
) -> PageBundle:
    """Validate raw ``(page_no, bytes, extension)`` triples into a :class:`PageBundle`.

    Rejects, with a stable ``reason``:

    * ``invalid_page_bytes`` / ``empty_page`` — not immutable builtin bytes / no data;
    * ``unsupported_input`` — a non-allow-listed extension or real PDF bytes;
    * ``duplicate_page_no`` / ``page_gap`` / ``page_no_not_contiguous`` — page numbers
      that are not exactly ``1..N``;
    * ``page_count_exceeded`` / ``file_too_large`` — configured ceilings.
    """
    if not pages:
        raise BundleValidationError("empty_bundle", "bundle must contain at least one page")

    normalised: list[BundlePage] = []
    for page_no, data, extension in pages:
        # An annotation/frozen container does not freeze bytearray or custom objects.
        # Reject instead of coercing: the validated identity must refer to these bytes.
        if type(data) is not bytes:
            raise BundleValidationError("invalid_page_bytes", "page data must be builtin bytes")
        if not data:
            raise BundleValidationError("empty_page", "page data must not be empty")
        ext = extension.lower().lstrip(".")
        if not _EXTENSION.match(ext):
            raise BundleValidationError("bad_extension", f"{extension!r}")
        if ext not in allowed_extensions:
            raise UnsupportedInputError("unsupported_input", f"extension {ext!r} not allowed")
        if data.startswith(PDF_MAGIC):
            raise UnsupportedInputError("unsupported_input", "real PDF bytes are not supported")
        if not isinstance(page_no, int) or page_no < 1:
            raise BundleValidationError("bad_page_no", f"{page_no!r}")
        normalised.append(BundlePage(page_no=page_no, data=data, extension=ext))

    numbers = sorted(page.page_no for page in normalised)
    if len(set(numbers)) != len(numbers):
        raise BundleValidationError("duplicate_page_no", f"{numbers!r}")
    expected = list(range(1, len(numbers) + 1))
    if numbers != expected:
        raise BundleValidationError(
            "page_no_not_contiguous", f"expected {expected!r} got {numbers!r}"
        )

    ordered = tuple(sorted(normalised, key=lambda page: page.page_no))
    if max_pages is not None and len(ordered) > max_pages:
        raise BundleValidationError("page_count_exceeded", f"{len(ordered)} > {max_pages}")
    total = sum(page.byte_length for page in ordered)
    if max_file_bytes is not None and total > max_file_bytes:
        raise BundleValidationError("file_too_large", f"{total} > {max_file_bytes}")

    return PageBundle(slot_no=slot_no, file_name=file_name, pages=ordered)


def mime_for_extension(extension: str) -> str:
    """Deterministic MIME for an allow-listed extension (synthetic, no sniffing)."""
    return {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "tif": "image/tiff",
    }.get(extension.lower().lstrip("."), "application/octet-stream")


def is_hex64(value: str) -> bool:
    """Whether ``value`` is a lowercase 64-char hex digest string."""
    return bool(_HEX64.match(value))
