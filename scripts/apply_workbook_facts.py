"""Read two local JSON files and emit an unpublished fact projection to stdout."""

from __future__ import annotations

import argparse
import os
import stat
import sys
from collections.abc import Sequence
from typing import NoReturn

from src.application.inspection_workbook_facts import (
    WorkbookFactsError,
    apply_confirmed_workbook_facts,
)

_LIMIT = 8 * 1024 * 1024
_EXIT = {
    "USAGE": 2,
    "INPUT_FILE": 3,
    "INPUT_JSON": 4,
    "BINDING": 5,
    "FACTS_INVALID": 6,
    "OUTPUT_LIMIT": 7,
}


class _Usage(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _Usage from None


def _file(path: str) -> str:
    """Walk with directory descriptors; never follow a symlink in any component.

    Comparing component inode/metadata detects observed replacement. This is not a
    sandbox against arbitrary malicious local filesystem mutation after observation.
    """
    if not path or "://" in path or "\x00" in path:
        raise WorkbookFactsError("INPUT_FILE")
    descriptors: list[int] = []
    try:
        absolute = os.path.abspath(path)
        parts = absolute.split(os.sep)[1:]
        if not parts or any(not c or c in (".", "..") for c in parts):
            raise WorkbookFactsError("INPUT_FILE")
        directory = os.open(os.sep, os.O_RDONLY | os.O_DIRECTORY)
        descriptors.append(directory)
        for component in parts[:-1]:
            before = os.stat(component, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISDIR(before.st_mode):
                raise WorkbookFactsError("INPUT_FILE")
            fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            descriptors.append(fd)
            after = os.fstat(fd)
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise WorkbookFactsError("INPUT_FILE")
            directory = fd
        name = parts[-1]
        before = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or before.st_size > _LIMIT:
            raise WorkbookFactsError("INPUT_FILE")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        descriptors.append(fd)
        start = os.fstat(fd)

        def stamp(x: os.stat_result) -> tuple[int, int, int, int, int, int]:
            return (x.st_dev, x.st_ino, x.st_mode, x.st_size, x.st_mtime_ns, x.st_ctime_ns)

        if not stat.S_ISREG(start.st_mode) or stamp(before) != stamp(start):
            raise WorkbookFactsError("INPUT_FILE")
        chunks: list[bytes] = []
        size = 0
        while size <= _LIMIT:
            chunk = os.read(fd, min(65536, _LIMIT + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        if size > _LIMIT or size != start.st_size or stamp(os.fstat(fd)) != stamp(start):
            raise WorkbookFactsError("INPUT_FILE")
        if stamp(os.stat(name, dir_fd=directory, follow_symlinks=False)) != stamp(start):
            raise WorkbookFactsError("INPUT_FILE")
        # Rewalk to check that the opened path still names the same regular file.
        if stamp(os.stat(absolute, follow_symlinks=False)) != stamp(start):
            raise WorkbookFactsError("INPUT_FILE")
        return b"".join(chunks).decode("utf-8")
    except (OSError, ValueError, UnicodeError):
        raise WorkbookFactsError("INPUT_FILE") from None
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--facts", required=True)
    try:
        args = parser.parse_args(argv)
        result = apply_confirmed_workbook_facts(
            candidate_json=_file(args.candidate), facts_json=_file(args.facts)
        )
    except _Usage:
        sys.stderr.write("USAGE\n")
        return _EXIT["USAGE"]
    except WorkbookFactsError as error:
        code = str(error)
        if code not in _EXIT:
            raise
        sys.stderr.write(code + "\n")
        return _EXIT[code]
    sys.stdout.write(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
