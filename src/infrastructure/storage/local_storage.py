"""Local, append-only storage for originals, derived artifacts and ``manifest.jsonl``.

Guarantees enforced here (scope §8):

* **write-once** — a file is created with ``open(path, "xb")``. When the path already
  exists its ``content_digest`` is recomputed: equal => reuse (not an error), different
  => refuse, never overwrite;
* **deterministic slot paths** that use only ``batch_id`` + ``slot_no`` + ``page_no`` +
  digests, never a rolled-back DB primary key:
  ``<batch_id>/doc-<slot_no>/orig/page-<n>.<ext>``,
  ``<batch_id>/doc-<slot_no>/derived/page-<n>.<params_digest>.<output_digest>.<ext>`` and
  (since M3-b1) ``<batch_id>/source/<source_digest>.<ext>``;
* **append-only ``manifest.jsonl``** — one complete JSON object per line, LF-terminated,
  never overwritten. A same-path record with a different digest is refused. The
  "already registered?" check is read-then-append, so **two writers racing on the same
  first write can each append their own line for one path**; both lines are identical by
  construction (same path ⇒ same digest) and ``verify_manifest`` de-duplicates on
  ``rel_path``, so ``complete`` stays True. Duplicate lines are therefore tolerated, not
  relied upon;
* **fail-closed recovery boundary** — a truncated tail, an unregistered file, a missing
  file or a digest mismatch is reported, never auto-repaired, auto-deleted or truncated;
* **path safety** — ``..``, absolute paths and symlink escapes are refused.

Physical file digests are named ``content_digest`` in the manifest: ``orig`` ->
``page_digest``, ``derived`` -> ``output_digest``. The bundle digest is never stored
here.
"""

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from src.infrastructure.storage.protocol import (
    ObjectStorage,
    validate_object_key,
)
from src.infrastructure.storage.protocol import PathEscapeError as PathEscapeError
from src.infrastructure.storage.protocol import StorageError as StorageError

MANIFEST_VERSION = 1
MANIFEST_NAME = "manifest.jsonl"

ROLE_ORIG = "orig"
ROLE_DERIVED = "derived"
# M3-b1 (D6-1): the uploaded source document itself, before any rendering. It is neither
# one page (``orig``) nor a transform output (``derived``), so reusing either contract
# would produce a semantically wrong path — hence its own role.
ROLE_SOURCE = "source"

ORIG_DIR = "orig"
DERIVED_DIR = "derived"
SOURCE_DIR = "source"

# The source role exists for today's single non-image input format. Keeping the list here
# stops the role from silently becoming "any extension the caller likes".
SOURCE_EXTENSIONS = ("pdf",)

# The manifest carries one record per line and every record has an integer ``page_no``.
# A source document is not a page, so it is registered at page 0 — a sentinel meaning
# "whole document", never "page zero".
#
# HAZARD, deliberately written down (measured, not hypothetical): page-oriented code
# indexes with ``page_no - 1`` (``_page_transform_ref``, ``ingestion_service.py``), and
# ``page_no=0`` would evaluate to ``tokens[-1]`` — silently binding the LAST page with no
# error at all. Source records must therefore never enter page-oriented indexing; always
# discriminate on ``role``, never on ``page_no``. Today nothing consumes manifest records
# outside this module, so nothing can trip it — but the trap is armed for whoever does.
SOURCE_PAGE_NO = 0


class PathConflictError(StorageError):
    """An existing file at the same path holds different content (never overwritten)."""


class SourceExtensionError(StorageError):
    """The source role was asked to store an extension it does not cover."""


class ManifestConflictError(StorageError):
    """The manifest already registers this path with a different ``content_digest``."""


class ManifestTruncatedError(StorageError):
    """The manifest ends with an incomplete line; appending would corrupt history."""


@dataclass(frozen=True, slots=True)
class StoredFile:
    """Outcome of a write-once store operation."""

    rel_path: str
    content_digest: str
    byte_size: int
    role: str
    reused: bool


@dataclass(frozen=True, slots=True)
class ManifestRecord:
    """One parsed ``manifest.jsonl`` line."""

    manifest_version: int
    rel_path: str
    page_no: int
    role: str
    byte_size: int
    content_digest: str
    params_digest: str | None
    written_at: str

    def to_json(self) -> str:
        return json.dumps(
            {
                "manifest_version": self.manifest_version,
                "rel_path": self.rel_path,
                "page_no": self.page_no,
                "role": self.role,
                "byte_size": self.byte_size,
                "content_digest": self.content_digest,
                "params_digest": self.params_digest,
                "written_at": self.written_at,
            },
            ensure_ascii=False,
            sort_keys=True,
        )


@dataclass(frozen=True, slots=True)
class ManifestIssue:
    """One fail-closed finding; the caller reports, it never auto-fixes."""

    kind: str
    rel_path: str
    detail: str


@dataclass(frozen=True, slots=True)
class ManifestReport:
    """Result of verifying a batch's manifest against the files on disk."""

    records: tuple[ManifestRecord, ...]
    complete: bool
    issues: tuple[ManifestIssue, ...]


@dataclass(frozen=True, slots=True)
class ManifestRead:
    """Raw manifest parse: the complete records plus a truncated-tail marker."""

    records: tuple[ManifestRecord, ...]
    truncated_tail: bool


def _default_now() -> datetime:
    return datetime.now(UTC)


def sha256_hex(data: bytes) -> str:
    """Lowercase hex SHA-256; the single digest primitive used everywhere here."""
    return sha256(data).hexdigest()


def _resolve_under_root(storage_root: Path, rel_path: str) -> Path:
    """Resolve a path under the root, refusing any escape or symlink."""
    candidate = Path(rel_path)
    if candidate.is_absolute():
        raise PathEscapeError(f"absolute path refused: {rel_path!r}")
    if ".." in candidate.parts:
        raise PathEscapeError(f"parent traversal refused: {rel_path!r}")
    root = storage_root.resolve()
    current = root
    for part in candidate.parts:
        current = current / part
        if current.is_symlink():
            raise PathEscapeError(f"symlink refused: {rel_path!r}")
    target = root / candidate
    resolved = target.resolve()
    if resolved != root and root not in resolved.parents:
        raise PathEscapeError(f"escapes storage root: {rel_path!r}")
    return target


class LocalStorage:
    """Write-once storage under a single root, with an append-only JSONL manifest."""

    def __init__(self, root: Path, *, now: Callable[[], datetime] = _default_now) -> None:
        self._root = Path(root)
        self._now = now

    @property
    def root(self) -> Path:
        return self._root

    # -- path construction (metadata is never part of a path) -------------------------

    @staticmethod
    def storage_prefix(batch_id: str, slot_no: int) -> str:
        """Directory prefix ``<batch_id>/doc-<slot_no>/`` (a directory, not a file)."""
        return f"{batch_id}/doc-{slot_no}"

    @classmethod
    def orig_rel_path(cls, batch_id: str, slot_no: int, page_no: int, extension: str) -> str:
        return f"{cls.storage_prefix(batch_id, slot_no)}/{ORIG_DIR}/page-{page_no}.{extension}"

    @classmethod
    def derived_rel_path(
        cls,
        batch_id: str,
        slot_no: int,
        page_no: int,
        params_digest: str,
        output_digest: str,
        extension: str,
    ) -> str:
        return (
            f"{cls.storage_prefix(batch_id, slot_no)}/{DERIVED_DIR}/"
            f"page-{page_no}.{params_digest}.{output_digest}.{extension}"
        )

    @classmethod
    def source_rel_path(cls, batch_id: str, source_digest: str, extension: str) -> str:
        """Path of the uploaded source document itself: ``<batch_id>/source/<digest>.<ext>``.

        Keyed by ``source_digest`` rather than by page number or transform parameters,
        because a source document has neither.
        """
        return f"{batch_id}/{SOURCE_DIR}/{source_digest}.{extension}"

    @staticmethod
    def manifest_rel_path(batch_id: str) -> str:
        return f"{batch_id}/{MANIFEST_NAME}"

    # -- path safety ------------------------------------------------------------------

    def _resolve_under_root(self, rel_path: str) -> Path:
        return _resolve_under_root(self._root, rel_path)

    # -- write once -------------------------------------------------------------------

    def write_orig(
        self, batch_id: str, slot_no: int, page_no: int, extension: str, data: bytes
    ) -> StoredFile:
        """Write the read-only original page and register its ``content_digest``."""
        rel = self.orig_rel_path(batch_id, slot_no, page_no, extension)
        return self._write_once(
            batch_id, rel, data, role=ROLE_ORIG, page_no=page_no, params_digest=None
        )

    def write_derived(
        self,
        batch_id: str,
        slot_no: int,
        page_no: int,
        extension: str,
        data: bytes,
        params_digest: str,
    ) -> StoredFile:
        """Write a derived page; its ``output_digest`` is ``SHA256(data)`` and enters the path."""
        output_digest = sha256_hex(data)
        rel = self.derived_rel_path(
            batch_id, slot_no, page_no, params_digest, output_digest, extension
        )
        return self._write_once(
            batch_id, rel, data, role=ROLE_DERIVED, page_no=page_no, params_digest=params_digest
        )

    def write_source(self, batch_id: str, extension: str, data: bytes) -> StoredFile:
        """Store the uploaded source document itself (D6-1), registered in the manifest.

        Write-once and manifest-registration are inherited from ``_write_once``; the
        registration is what keeps ``verify_manifest`` honest — anything under the batch
        directory that the manifest does not list is reported as ``unregistered_file``
        and makes the report incomplete (§5.14).
        """
        if extension not in SOURCE_EXTENSIONS:
            raise SourceExtensionError(
                f"source role accepts {SOURCE_EXTENSIONS!r}, got {extension!r}"
            )
        source_digest = sha256_hex(data)
        rel = self.source_rel_path(batch_id, source_digest, extension)
        return self._write_once(
            batch_id,
            rel,
            data,
            role=ROLE_SOURCE,
            page_no=SOURCE_PAGE_NO,
            params_digest=None,
        )

    def _write_once(
        self,
        batch_id: str,
        rel_path: str,
        data: bytes,
        *,
        role: str,
        page_no: int,
        params_digest: str | None,
    ) -> StoredFile:
        target = self._resolve_under_root(rel_path)
        digest = sha256_hex(data)
        target.parent.mkdir(parents=True, exist_ok=True)
        reused = False
        try:
            with target.open("xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError:
            existing = sha256_hex(target.read_bytes())
            if existing != digest:
                raise PathConflictError(
                    f"{rel_path!r}: existing content_digest {existing} != new {digest}"
                ) from None
            reused = True
        record = ManifestRecord(
            manifest_version=MANIFEST_VERSION,
            rel_path=rel_path,
            page_no=page_no,
            role=role,
            byte_size=len(data),
            content_digest=digest,
            params_digest=params_digest,
            written_at=self._now().isoformat(),
        )
        self._append_manifest(batch_id, record)
        return StoredFile(
            rel_path=rel_path, content_digest=digest, byte_size=len(data), role=role, reused=reused
        )

    # -- manifest ---------------------------------------------------------------------

    def _append_manifest(self, batch_id: str, record: ManifestRecord) -> None:
        rel = self.manifest_rel_path(batch_id)
        path = self._resolve_under_root(rel)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
        else:
            raw = path.read_bytes()
            if raw and not raw.endswith(b"\n"):
                # Never continue writing onto a truncated tail (fail-closed).
                raise ManifestTruncatedError(f"{rel!r} ends with an incomplete line")
            for existing in self._parse_records(raw):
                if existing.rel_path == record.rel_path:
                    if existing.content_digest != record.content_digest:
                        raise ManifestConflictError(
                            f"{record.rel_path!r}: manifest has {existing.content_digest} "
                            f"but a different content_digest {record.content_digest} was requested"
                        )
                    return  # identical record already present -> reuse, no rewrite
        with path.open("ab") as handle:
            handle.write((record.to_json() + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())

    @staticmethod
    def _parse_records(raw: bytes) -> list[ManifestRecord]:
        if not raw:
            return []
        text = raw.decode("utf-8")
        lines = text.split("\n")
        # A complete line always ends with LF, so the last split element (either the
        # empty string after a trailing LF, or a truncated partial line) is dropped.
        complete = lines[:-1]
        records: list[ManifestRecord] = []
        for line in complete:
            if not line:
                continue
            payload = json.loads(line)
            records.append(
                ManifestRecord(
                    manifest_version=int(payload["manifest_version"]),
                    rel_path=str(payload["rel_path"]),
                    page_no=int(payload["page_no"]),
                    role=str(payload["role"]),
                    byte_size=int(payload["byte_size"]),
                    content_digest=str(payload["content_digest"]),
                    params_digest=payload.get("params_digest"),
                    written_at=str(payload["written_at"]),
                )
            )
        return records

    def read_manifest(self, batch_id: str) -> ManifestRead:
        """Parse the manifest, marking a truncated tail when the last line is partial."""
        rel = self.manifest_rel_path(batch_id)
        path = self._resolve_under_root(rel)
        if not path.exists():
            return ManifestRead(records=(), truncated_tail=False)
        raw = path.read_bytes()
        return ManifestRead(
            records=tuple(self._parse_records(raw)),
            truncated_tail=bool(raw) and not raw.endswith(b"\n"),
        )

    def verify_manifest(self, batch_id: str) -> ManifestReport:
        """Verify the manifest against disk: complete records + recomputed digests.

        Detect and report (never auto-fix): a truncated tail, a missing file, a digest
        mismatch, and files present under the batch directory but not registered.
        """
        read = self.read_manifest(batch_id)
        issues: list[ManifestIssue] = []
        registered: set[str] = set()
        for record in read.records:
            registered.add(record.rel_path)
            file_path = self._resolve_under_root(record.rel_path)
            if not file_path.exists():
                issues.append(ManifestIssue("missing_file", record.rel_path, "not on disk"))
                continue
            actual = sha256_hex(file_path.read_bytes())
            if actual != record.content_digest:
                issues.append(
                    ManifestIssue(
                        "digest_mismatch",
                        record.rel_path,
                        f"disk {actual} != {record.content_digest}",
                    )
                )
        if read.truncated_tail:
            issues.append(
                ManifestIssue(
                    "truncated_tail", self.manifest_rel_path(batch_id), "last line incomplete"
                )
            )
        for unregistered in sorted(self._scan_files(batch_id) - registered):
            issues.append(
                ManifestIssue("unregistered_file", unregistered, "present but not registered")
            )
        return ManifestReport(records=read.records, complete=not issues, issues=tuple(issues))

    def _scan_files(self, batch_id: str) -> set[str]:
        """Relative paths of every real file under the batch directory (manifest excluded)."""
        root = self._root.resolve()
        batch_dir = self._resolve_under_root(batch_id)
        manifest_rel = self.manifest_rel_path(batch_id)
        found: set[str] = set()
        if not batch_dir.exists():
            return found
        for path in batch_dir.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            rel = str(path.resolve().relative_to(root))
            if rel == manifest_rel:
                continue  # the manifest is not a tracked artifact
            found.add(rel)
        return found

    def read_file(self, rel_path: str) -> bytes:
        """Read a stored file, enforcing the same path safety as a write."""
        return self._resolve_under_root(rel_path).read_bytes()

    def exists(self, rel_path: str) -> bool:
        return self._resolve_under_root(rel_path).exists()


class LocalObjectStorage(ObjectStorage):
    """Mutable byte objects under a dedicated, trusted local root."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def _target(self, key: str) -> Path:
        validate_object_key(key)
        return _resolve_under_root(self._root, key)

    def put_bytes(self, key: str, data: bytes) -> None:
        target = self._target(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        staged: Path | None = None
        try:
            with NamedTemporaryFile(dir=target.parent, delete=False) as handle:
                staged = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            staged.replace(target)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)

    def get_bytes(self, key: str) -> bytes:
        return self._target(key).read_bytes()

    def delete(self, key: str) -> None:
        self._target(key).unlink(missing_ok=True)

    def probe_health(self) -> None:
        with os.scandir(self._root) as entries:
            next(entries, None)
