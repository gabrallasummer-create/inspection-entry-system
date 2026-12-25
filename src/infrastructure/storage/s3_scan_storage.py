"""S3-backed write-once scan storage reusing LocalStorage path and manifest contracts."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

from src.infrastructure.storage.local_storage import (
    MANIFEST_VERSION,
    ROLE_DERIVED,
    ROLE_ORIG,
    ROLE_SOURCE,
    SOURCE_EXTENSIONS,
    SOURCE_PAGE_NO,
    LocalStorage,
    ManifestConflictError,
    ManifestRecord,
    ManifestTruncatedError,
    PathConflictError,
    SourceExtensionError,
    StorageError,
    StoredFile,
    sha256_hex,
)
from src.infrastructure.storage.protocol import ObjectStorage, validate_object_key
from src.infrastructure.storage.s3_storage import S3ErrorCode, S3Storage, S3StorageError


def _default_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class ScanStorage(Protocol):
    """Common scan-storage interface satisfied by LocalStorage and S3ScanStorage."""

    @staticmethod
    def storage_prefix(batch_id: str, slot_no: int) -> str: ...

    @classmethod
    def orig_rel_path(cls, batch_id: str, slot_no: int, page_no: int, extension: str) -> str: ...

    @classmethod
    def derived_rel_path(
        cls,
        batch_id: str,
        slot_no: int,
        page_no: int,
        params_digest: str,
        output_digest: str,
        extension: str,
    ) -> str: ...

    @classmethod
    def source_rel_path(cls, batch_id: str, source_digest: str, extension: str) -> str: ...

    def write_orig(
        self, batch_id: str, slot_no: int, page_no: int, extension: str, data: bytes
    ) -> StoredFile: ...

    def write_derived(
        self,
        batch_id: str,
        slot_no: int,
        page_no: int,
        extension: str,
        data: bytes,
        params_digest: str,
    ) -> StoredFile: ...

    def write_source(self, batch_id: str, extension: str, data: bytes) -> StoredFile: ...

    def read_file(self, rel_path: str) -> bytes: ...


class S3ScanStorage:
    """ObjectStorage-backed write-once scan storage with JSONL manifest verification."""

    def __init__(
        self,
        objects: ObjectStorage,
        *,
        now: Callable[[], datetime] = _default_now,
    ) -> None:
        self._objects = objects
        self._now = now

    @staticmethod
    def storage_prefix(batch_id: str, slot_no: int) -> str:
        return LocalStorage.storage_prefix(batch_id, slot_no)

    @classmethod
    def orig_rel_path(cls, batch_id: str, slot_no: int, page_no: int, extension: str) -> str:
        return LocalStorage.orig_rel_path(batch_id, slot_no, page_no, extension)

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
        return LocalStorage.derived_rel_path(
            batch_id, slot_no, page_no, params_digest, output_digest, extension
        )

    @classmethod
    def source_rel_path(cls, batch_id: str, source_digest: str, extension: str) -> str:
        return LocalStorage.source_rel_path(batch_id, source_digest, extension)

    @staticmethod
    def manifest_rel_path(batch_id: str) -> str:
        return LocalStorage.manifest_rel_path(batch_id)

    def write_orig(
        self, batch_id: str, slot_no: int, page_no: int, extension: str, data: bytes
    ) -> StoredFile:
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
        output_digest = sha256_hex(data)
        rel = self.derived_rel_path(
            batch_id, slot_no, page_no, params_digest, output_digest, extension
        )
        return self._write_once(
            batch_id, rel, data, role=ROLE_DERIVED, page_no=page_no, params_digest=params_digest
        )

    def write_source(self, batch_id: str, extension: str, data: bytes) -> StoredFile:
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
        validate_object_key(rel_path)
        digest = sha256_hex(data)
        reused = False
        try:
            existing_bytes = self._objects.get_bytes(rel_path)
        except S3StorageError as exc:
            if exc.code is not S3ErrorCode.NOT_FOUND:
                raise StorageError(str(exc)) from exc
            self._objects.put_bytes(rel_path, data)
        else:
            existing_digest = sha256_hex(existing_bytes)
            if existing_digest != digest:
                raise PathConflictError(
                    f"{rel_path!r}: existing content_digest {existing_digest} != new {digest}"
                )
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
            rel_path=rel_path,
            content_digest=digest,
            byte_size=len(data),
            role=role,
            reused=reused,
        )

    def _append_manifest(self, batch_id: str, record: ManifestRecord) -> None:
        rel = self.manifest_rel_path(batch_id)
        validate_object_key(rel)
        try:
            raw = self._objects.get_bytes(rel)
        except S3StorageError as exc:
            if exc.code is not S3ErrorCode.NOT_FOUND:
                raise StorageError(str(exc)) from exc
            raw = b""
        else:
            if raw and not raw.endswith(b"\n"):
                raise ManifestTruncatedError(f"{rel!r} ends with an incomplete line")
            for existing in LocalStorage._parse_records(raw):
                if existing.rel_path == record.rel_path:
                    if existing.content_digest != record.content_digest:
                        raise ManifestConflictError(
                            f"{record.rel_path!r}: manifest has {existing.content_digest} "
                            f"but a different content_digest {record.content_digest} was requested"
                        )
                    return
        updated = raw + (record.to_json() + "\n").encode("utf-8")
        try:
            self._objects.put_bytes(rel, updated)
        except S3StorageError as exc:
            raise StorageError(str(exc)) from exc

    def read_file(self, rel_path: str) -> bytes:
        validate_object_key(rel_path)
        try:
            return self._objects.get_bytes(rel_path)
        except S3StorageError as exc:
            if exc.code is S3ErrorCode.NOT_FOUND:
                raise FileNotFoundError(rel_path) from exc
            raise StorageError(str(exc)) from exc

    def probe_health(self) -> None:
        self._objects.probe_health()

    def close(self) -> None:
        if isinstance(self._objects, S3Storage):
            self._objects.close()
