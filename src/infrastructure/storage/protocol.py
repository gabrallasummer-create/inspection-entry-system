"""Byte-object storage for a caller-managed namespace."""

from pathlib import PureWindowsPath
from typing import Protocol
from unicodedata import category


class StorageError(Exception):
    """Base class for storage-layer refusals."""


class PathEscapeError(StorageError):
    """An unsafe relative path, object key or symlink."""


class ObjectStorage(Protocol):
    def put_bytes(self, key: str, data: bytes) -> None:
        """Create or replace an object."""
        ...

    def get_bytes(self, key: str) -> bytes:
        """Return the complete object bytes, raising on failure."""
        ...

    def delete(self, key: str) -> None:
        """Delete an object."""
        ...

    def probe_health(self) -> None:
        """Check read access to the storage namespace, raising on failure."""
        ...


def validate_object_key(key: str) -> None:
    """Require an unambiguous relative key shared by the local and S3 backends."""
    if (
        any(part in {"", ".", ".."} for part in key.split("/"))
        or "\\" in key
        or PureWindowsPath(key).drive
        or any(category(char) in {"Cc", "Cs"} for char in key)
    ):
        raise PathEscapeError("invalid object key")
