"""Offline one-attempt intent for the fixed identifier/date experiment.

No transport or production authorization exists here. The exclusive sentinel
is scoped to one owner-only directory on a local filesystem supporting O_EXCL
and fsync. Same-account deletion/replacement, multiple directories, malicious
OS/filesystem behavior, and systems lacking durable fsync are outside the model.
A future runner must not send before a successful, independently reviewed
integration, and must recheck identity at its own send boundary.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from src.adapters.wps.identity_date_probe_candidate import MARKER, candidate_body

ATTEMPT_NAME = ".x20-identity-date-probe-v1.attempt"
_CANDIDATE_BYTES = json.dumps(candidate_body(), sort_keys=True, separators=(",", ":")).encode()
_RECORD = (
    json.dumps(
        {
            "schema": 1,
            "marker": MARKER,
            "candidate_sha256": hashlib.sha256(_CANDIDATE_BYTES).hexdigest(),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    + b"\n"
)


class AttemptState(StrEnum):
    PREPARED_OFFLINE = "PREPARED_OFFLINE"
    RECONCILE_ONLY = "RECONCILE_ONLY"
    STOP_UNTRUSTED = "STOP_UNTRUSTED"


@dataclass(frozen=True, slots=True)
class AttemptResult:
    state: AttemptState
    # Even a newly durable sentinel is never a WPS authorization.
    production_authorized: bool = False


def _same_directory(path: Path, directory_fd: int) -> bool:
    opened = os.fstat(directory_fd)
    visible = os.stat(path, follow_symlinks=False)
    return (
        stat.S_ISDIR(opened.st_mode)
        and stat.S_ISDIR(visible.st_mode)
        and opened.st_uid == os.getuid()
        and stat.S_IMODE(opened.st_mode) == 0o700
        and (opened.st_dev, opened.st_ino) == (visible.st_dev, visible.st_ino)
    )


def _same_record(directory_fd: int, fd: int) -> bool:
    opened = os.fstat(fd)
    visible = os.stat(ATTEMPT_NAME, dir_fd=directory_fd, follow_symlinks=False)
    return (
        stat.S_ISREG(opened.st_mode)
        and stat.S_ISREG(visible.st_mode)
        and opened.st_uid == os.getuid()
        and stat.S_IMODE(opened.st_mode) == 0o600
        and opened.st_nlink == 1
        and opened.st_size == len(_RECORD)
        and (opened.st_dev, opened.st_ino) == (visible.st_dev, visible.st_ino)
    )


def _check_contents(directory_fd: int, fd: int) -> bool:
    if not _same_record(directory_fd, fd):
        return False
    os.lseek(fd, 0, os.SEEK_SET)
    content = bytearray()
    while len(content) < len(_RECORD) + 1:
        part = os.read(fd, len(_RECORD) + 1 - len(content))
        if not part:
            break
        content.extend(part)
    return bytes(content) == _RECORD and _same_record(directory_fd, fd)


def _prepare_in_directory(path: Path, directory_fd: int) -> AttemptState:
    if not _same_directory(path, directory_fd):
        return AttemptState.STOP_UNTRUSTED
    try:
        fd = os.open(
            ATTEMPT_NAME,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=directory_fd,
        )
        created = True
    except FileExistsError:
        fd = os.open(ATTEMPT_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        created = False
    try:
        if created:
            offset = 0
            while offset < len(_RECORD):
                written = os.write(fd, _RECORD[offset:])
                if written <= 0:
                    return AttemptState.STOP_UNTRUSTED
                offset += written
            if not _check_contents(directory_fd, fd) or not _same_directory(path, directory_fd):
                return AttemptState.STOP_UNTRUSTED
            os.fsync(fd)
            os.fsync(directory_fd)
            if not _check_contents(directory_fd, fd) or not _same_directory(path, directory_fd):
                return AttemptState.STOP_UNTRUSTED
            return AttemptState.PREPARED_OFFLINE
        if _check_contents(directory_fd, fd) and _same_directory(path, directory_fd):
            return AttemptState.RECONCILE_ONLY
        return AttemptState.STOP_UNTRUSTED
    finally:
        os.close(fd)


def prepare_attempt(directory: Path) -> AttemptResult:
    """Atomically prepare one offline attempt; existing or doubtful means no reattempt.

    First successful creation is not permission to send. After any failed or
    uncertain create/sync, the caller must stop; this function never deletes the
    sentinel. A valid existing sentinel always means read-only reconciliation,
    even if no response or write occurred. A crash before the function returns
    success must not be followed by sending on that invocation.
    """
    result = AttemptState.STOP_UNTRUSTED
    directory_fd: int | None = None
    try:
        directory_fd = os.open(
            directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
        result = _prepare_in_directory(directory, directory_fd)
    except OSError:
        result = AttemptState.STOP_UNTRUSTED
    finally:
        if directory_fd is not None:
            try:
                os.close(directory_fd)
            except OSError:
                result = AttemptState.STOP_UNTRUSTED
    return AttemptResult(result)
