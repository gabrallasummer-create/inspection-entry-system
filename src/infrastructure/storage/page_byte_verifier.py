"""Offline page-byte verifier (stdlib-only, pure-fake testable).


It is deliberately self-contained: it does NOT import other project internals (no
LocalStorage, no OCR, no DB, no filesystem). It verifies that a caller-supplied
independent expected identity, a complete manifest input, and already-obtained
in-memory bytes are mutually consistent.

BINDING (defense against identity/path contradiction): the expected canonical
relative path is reconstructed from the validated identity components using the
real storage format ``<batch>/doc-<slot>/orig/page-<n>.<ext>`` and compared
strictly to the supplied ``canonical_rel_path``. Any mismatch (cross-batch,
cross-slot, cross-page, or wrong extension) is rejected, so a self-consistent
(path, digest) triple cannot pass when the identity fields contradict it.

STRICT TYPES/RANGES: every field of ``expected``, ``manifest`` and ``actual`` is
type- and range-checked. ``bool`` is rejected where ``int``/``str``/``bytes`` is
required; ``truncated_tail`` must be a real ``bool`` (not ``0``/``1``). Invalid
input raises a fixed, desensitized ``PageByteVerifyError`` carrying only a stable
``reason`` string — never the offending value.

ADAPTATION DISCLOSURE: the local ``ManifestRecord`` / ``ManifestInput``
dataclasses mirror ``local_storage.ManifestRecord`` and ``local_storage.ManifestRead``
field-for-field. The adapter maps EACH record of a real ``ManifestRead`` into
``ManifestRecord`` and the whole ``ManifestRead`` into ``ManifestInput``; those
mappings are exercised only with pure-fake in-memory objects. Real storage and
business paths are NOT verified here.
The verifier never opens files; it cannot prove atomic path safety, filesystem
integrity, business-input membership, or OCR correctness.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256

ROLE_ORIG = "orig"
ROLE_DERIVED = "derived"
ROLE_SOURCE = "source"
MANIFEST_VERSION = 1

# Roles that may legitimately appear in a complete manifest. A source document is
# not a page, so it is registered at page 0 (a sentinel meaning "whole document").
# Orig/derived pages are 1-based. Any other role is rejected.
VALID_ROLES = frozenset({ROLE_ORIG, ROLE_DERIVED, ROLE_SOURCE})

_HEX = frozenset("0123456789abcdef")
# Use ``fullmatch`` (not anchored ``^...$`` + ``match``) so a trailing newline or
# other control character cannot slip through ``$``; ``.``/``..`` are rejected
# explicitly as illegal single components.
_BATCH_RE = re.compile(r"[A-Za-z0-9._-]+")
_EXT_RE = re.compile(r"[A-Za-z0-9]+")


@dataclass(frozen=True, slots=True)
class ExpectedPageIdentity:
    """Caller-supplied immutable expected identity.

    ``expected_digest`` must come from an independent trusted source: a
    previously-verified bundle page digest (``BundlePage.digest``) or the
    write-time ``StoredFile.content_digest``. It is NEVER derived from the file
    being read or its own manifest line.

    ``slot_no`` is a non-negative integer (0 is allowed; the upload path and
    ``ingestion_service`` default it to 0). ``page_no`` is 1-based.
    """

    batch_id: str
    slot_no: int
    page_no: int
    extension: str
    canonical_rel_path: str
    role: str
    byte_length: int
    expected_digest: str


@dataclass(frozen=True, slots=True)
class ManifestRecord:
    """Mirrors ``local_storage.ManifestRecord`` field-for-field.

    The adapter maps EACH record of a real ``ManifestRead`` into this type
    (``ManifestRecord``), and maps the whole ``ManifestRead`` into ``ManifestInput``.
    Those mappings are exercised only with pure-fake in-memory objects. Real storage
    and business paths are NOT verified here.
    """

    manifest_version: int
    rel_path: str
    page_no: int
    role: str
    byte_size: int
    content_digest: str
    params_digest: str | None
    written_at: str


@dataclass(frozen=True, slots=True)
class ManifestInput:
    """The COMPLETE manifest state, not a single context-free record.

    ``truncated_tail`` mirrors ``local_storage.ManifestRead.truncated_tail``:
    ``read_manifest`` returns this marker and does NOT necessarily raise on a
    truncated tail.
    """

    records: tuple[ManifestRecord, ...]
    truncated_tail: bool


@dataclass(frozen=True, slots=True)
class ActualRead:
    """Already-obtained in-memory bytes plus the path they were read from."""

    rel_path: str
    data: bytes
    byte_length: int


@dataclass(frozen=True, slots=True)
class VerifiedPage:
    rel_path: str
    content_digest: str
    byte_length: int
    page_no: int
    slot_no: int
    role: str


class PageByteVerifyError(Exception):
    """Fail-closed rejection with a stable ``reason`` (no offending bytes in msg)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _is_valid_sha256(value: str) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in _HEX for c in value)


def _is_unsafe_path(path: str) -> bool:
    if not isinstance(path, str) or not path:
        return True
    if path.startswith(("/", "\\")):
        return True
    parts = path.replace("\\", "/").split("/")
    return ".." in parts


def _require_int_nonneg(name: str, value: int) -> None:
    if type(value) is not int or isinstance(value, bool):
        raise PageByteVerifyError("type_error")
    if value < 0:
        raise PageByteVerifyError("range_error")


def _require_int_pos(name: str, value: int) -> None:
    if type(value) is not int or isinstance(value, bool):
        raise PageByteVerifyError("type_error")
    if value < 1:
        raise PageByteVerifyError("range_error")


def _require_instance(obj: object, cls: type, name: str) -> None:
    # Guard against malformed callers (e.g. None or a wrong dataclass) so we
    # always fail closed with a stable reason instead of an AttributeError.
    if not isinstance(obj, cls):
        raise PageByteVerifyError("type_error")


def _canonical_rel_path(batch_id: str, slot_no: int, page_no: int, extension: str) -> str:
    return f"{batch_id}/doc-{slot_no}/orig/page-{page_no}.{extension}"


def _check_identity(expected: ExpectedPageIdentity, max_input_bytes: int) -> None:
    _require_int_pos("max", max_input_bytes)
    for field in (
        expected.batch_id,
        expected.extension,
        expected.canonical_rel_path,
        expected.role,
        expected.expected_digest,
    ):
        if type(field) is not str:
            raise PageByteVerifyError("type_error")
    if not expected.batch_id:
        raise PageByteVerifyError("empty_batch")
    if not _BATCH_RE.fullmatch(expected.batch_id) or expected.batch_id in (".", ".."):
        raise PageByteVerifyError("illegal_batch")
    if not expected.extension:
        raise PageByteVerifyError("empty_extension")
    if not _EXT_RE.fullmatch(expected.extension):
        raise PageByteVerifyError("illegal_extension")
    if not expected.canonical_rel_path:
        raise PageByteVerifyError("empty_path")
    if not expected.role:
        raise PageByteVerifyError("empty_role")
    if not expected.expected_digest:
        raise PageByteVerifyError("empty_expected_digest")
    if not _is_valid_sha256(expected.expected_digest):
        raise PageByteVerifyError("illegal_digest")
    _require_int_nonneg("slot_no", expected.slot_no)
    _require_int_pos("page_no", expected.page_no)
    _require_int_pos("byte_length", expected.byte_length)
    if expected.byte_length > max_input_bytes:
        raise PageByteVerifyError("over_limit")
    if _is_unsafe_path(expected.canonical_rel_path):
        raise PageByteVerifyError("path_escape")
    expected_rel = _canonical_rel_path(
        expected.batch_id, expected.slot_no, expected.page_no, expected.extension
    )
    if expected.canonical_rel_path != expected_rel:
        raise PageByteVerifyError("path_identity_mismatch")


def _check_manifest_input(manifest: ManifestInput) -> None:
    if type(manifest.truncated_tail) is not bool:
        raise PageByteVerifyError("type_error")
    if type(manifest.records) is not tuple:
        raise PageByteVerifyError("type_error")
    for r in manifest.records:
        if not isinstance(r, ManifestRecord):
            raise PageByteVerifyError("type_error")
        if type(r.manifest_version) is not int or isinstance(r.manifest_version, bool):
            raise PageByteVerifyError("type_error")
        if r.manifest_version < 1:
            raise PageByteVerifyError("range_error")
        if type(r.rel_path) is not str or not r.rel_path:
            raise PageByteVerifyError("type_error")
        if type(r.role) is not str or not r.role:
            raise PageByteVerifyError("type_error")
        if r.role not in VALID_ROLES:
            raise PageByteVerifyError("illegal_role")
        if type(r.page_no) is not int or isinstance(r.page_no, bool):
            raise PageByteVerifyError("type_error")
        # Source is the whole document (page 0 sentinel); orig/derived are 1-based.
        # Discriminate on role, never on page_no alone.
        if r.role == ROLE_SOURCE:
            if r.page_no != 0:
                raise PageByteVerifyError("role_page_mismatch")
        elif r.page_no < 1:
            raise PageByteVerifyError("range_error")
        if type(r.byte_size) is not int or isinstance(r.byte_size, bool):
            raise PageByteVerifyError("type_error")
        if r.byte_size < 1:
            raise PageByteVerifyError("range_error")
        if type(r.content_digest) is not str or not _is_valid_sha256(r.content_digest):
            raise PageByteVerifyError("type_error")
        if not (r.params_digest is None or type(r.params_digest) is str):
            raise PageByteVerifyError("type_error")
        if type(r.written_at) is not str:
            raise PageByteVerifyError("type_error")

    # Duplicate/conflict resolution (AFTER all per-record checks above). For each
    # rel_path group we FIRST decide whether the group contains MORE THAN ONE
    # distinct content_digest -> manifest_conflict (a genuine byte inconsistency,
    # order-independent: A/B/A and A/A(changed)/B both resolve to conflict). Only
    # when all digests are equal do we require the five safe fields
    # (manifest_version, page_no, role, byte_size, params_digest) to be identical
    # across the group; a divergence is manifest_duplicate_inconsistent (fail
    # closed). Identical digests AND identical safe fields are a benign duplicate
    # (e.g. a tolerated concurrent same-digest append) and are allowed. written_at
    # is audit time info and may differ per record (each still type-checked above).
    # See boundary doc item 2 / Codex receipt c69de166….
    def _safe_fields(r: ManifestRecord) -> tuple[int, int, str, int, str | None]:
        return (
            r.manifest_version,
            r.page_no,
            r.role,
            r.byte_size,
            r.params_digest,
        )

    by_rel: dict[str, list[ManifestRecord]] = {}
    for r in manifest.records:
        by_rel.setdefault(r.rel_path, []).append(r)
    for group in by_rel.values():
        if len({r.content_digest for r in group}) > 1:
            raise PageByteVerifyError("manifest_conflict")
        first = _safe_fields(group[0])
        for r in group[1:]:
            if _safe_fields(r) != first:
                raise PageByteVerifyError("manifest_duplicate_inconsistent")


def _check_actual(actual: ActualRead, max_input_bytes: int) -> None:
    if type(actual.rel_path) is not str or not actual.rel_path:
        raise PageByteVerifyError("type_error")
    if not isinstance(actual.data, bytes):
        raise PageByteVerifyError("type_error")
    if type(actual.byte_length) is not int or isinstance(actual.byte_length, bool):
        raise PageByteVerifyError("type_error")
    if actual.byte_length < 0:
        raise PageByteVerifyError("range_error")
    if actual.byte_length > max_input_bytes:
        raise PageByteVerifyError("over_limit")


def _resolve_record(expected: ExpectedPageIdentity, manifest: ManifestInput) -> ManifestRecord:
    if manifest.truncated_tail:
        raise PageByteVerifyError("manifest_truncated")
    matches = tuple(r for r in manifest.records if r.rel_path == expected.canonical_rel_path)
    if not matches:
        raise PageByteVerifyError("manifest_missing")
    # Different digests for the same rel_path are a genuine conflict (already
    # rejected at the manifest level; kept defensive here). Same-digest
    # duplicates are benign and consistent (guaranteed by _check_manifest_input),
    # so verification proceeds with the first match.
    if len(matches) > 1 and len({r.content_digest for r in matches}) > 1:
        raise PageByteVerifyError("manifest_conflict")
    return matches[0]


def _check_record(record: ManifestRecord, expected: ExpectedPageIdentity) -> None:
    if record.manifest_version != MANIFEST_VERSION:
        raise PageByteVerifyError("manifest_bad_version")
    if record.role != expected.role:
        raise PageByteVerifyError("role_mismatch")
    if record.role != ROLE_ORIG:
        raise PageByteVerifyError("role_not_orig")
    if record.page_no != expected.page_no:
        raise PageByteVerifyError("page_mismatch")
    if record.rel_path != expected.canonical_rel_path:
        raise PageByteVerifyError("path_mismatch")
    if record.byte_size != expected.byte_length:
        raise PageByteVerifyError("length_mismatch")


class PageByteVerifier:
    """Stateless, offline page-byte verifier.

    Performs a three-way field-by-field comparison across the caller-supplied
    expected identity, the complete manifest input, and the actual in-memory
    bytes. It holds no mutable state, so concurrent calls are independent.
    """

    def verify(
        self,
        *,
        expected: ExpectedPageIdentity,
        manifest: ManifestInput,
        actual: ActualRead,
        max_input_bytes: int,
    ) -> VerifiedPage:
        _require_instance(expected, ExpectedPageIdentity, "expected")
        _require_instance(manifest, ManifestInput, "manifest")
        _require_instance(actual, ActualRead, "actual")
        _check_identity(expected, max_input_bytes)
        _check_manifest_input(manifest)
        _check_actual(actual, max_input_bytes)
        record = _resolve_record(expected, manifest)
        _check_record(record, expected)

        # Actual read object validation + triple length equality.
        # (non-bytes ``actual.data`` is already rejected as ``type_error`` in
        # ``_check_actual``; ``_check_identity`` guarantees ``canonical_rel_path``
        # is a valid relative path, so this equality is a final cross-check.)
        if actual.rel_path != expected.canonical_rel_path:
            raise PageByteVerifyError("actual_path_mismatch")
        actual_len = len(actual.data)
        if actual.byte_length != actual_len:
            raise PageByteVerifyError("actual_len_field_mismatch")
        if actual_len != expected.byte_length:
            raise PageByteVerifyError("length_mismatch")
        if actual_len != record.byte_size:
            raise PageByteVerifyError("length_mismatch")
        if actual_len > max_input_bytes:
            raise PageByteVerifyError("over_limit")

        # Mandatory recomputation: actual bytes SHA-256 must equal BOTH the
        # independent expected digest and the manifest content_digest.
        actual_sha = sha256(actual.data).hexdigest()
        if actual_sha != expected.expected_digest:
            raise PageByteVerifyError("digest_mismatch")
        if record.content_digest != expected.expected_digest:
            raise PageByteVerifyError("digest_mismatch")
        if record.content_digest != actual_sha:
            raise PageByteVerifyError("digest_mismatch")

        return VerifiedPage(
            rel_path=expected.canonical_rel_path,
            content_digest=actual_sha,
            byte_length=actual_len,
            page_no=expected.page_no,
            slot_no=expected.slot_no,
            role=expected.role,
        )
