"""Read explicit local inputs and emit unpublished candidates to stdout only."""

from __future__ import annotations

import argparse
import os
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from src.application.inspection_workbook_profile import (
    WorkbookProfileInputError,
    WorkbookProfileReadError,
    inspect_offline_workbook_profile,
    inspect_workbook_profile,
)

_HELP = (
    "usage: inspect_workbook_profile --workbook PATH --layout PATH [--mode strict|offline-static]\n"
    "Read-only unpublished candidates; macOS/Linux no-follow paths required.\n"
    "Offline-static quarantines unused external links and connection descriptions.\n"
)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise WorkbookProfileInputError("INPUT_SCHEMA") from None


def _read_file(raw_path: str, maximum: int) -> bytes:
    """Hold directory handles; neither parent nor final symlinks are followed."""
    if (
        os.open not in os.supports_dir_fd
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NONBLOCK")
    ):
        raise OSError from None
    path = Path(raw_path)
    parts = path.parts[1:] if path.is_absolute() else path.parts
    if not parts or any(part == ".." for part in parts):
        raise OSError from None
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptors: list[int] = []
    try:
        parent = os.open("/" if path.is_absolute() else ".", directory_flags)
        descriptors.append(parent)
        for component in parts[:-1]:
            parent = os.open(component, directory_flags, dir_fd=parent)
            descriptors.append(parent)
        handle = os.open(parts[-1], file_flags, dir_fd=parent)
        descriptors.append(handle)
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode):
            raise OSError from None
        if info.st_size > maximum:
            raise WorkbookProfileInputError("INPUT_LIMIT") from None
        chunks: list[bytes] = []
        total = 0
        while True:
            block = os.read(handle, min(65536, maximum + 1 - total))
            if not block:
                break
            total += len(block)
            if total > maximum:
                raise WorkbookProfileInputError("INPUT_LIMIT") from None
            chunks.append(block)
        return b"".join(chunks)
    finally:
        # Attempt every acquired close even when an earlier close fails.
        for descriptor in reversed(descriptors):
            try:  # noqa: SIM105 -- keep the CLI import surface bounded.
                os.close(descriptor)
            except OSError:
                pass


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--help"]:
        sys.stdout.write(_HELP)
        return 0
    try:
        parser = _Parser(prog="inspect_workbook_profile", add_help=False, allow_abbrev=False)
        parser.add_argument("--workbook", required=True)
        parser.add_argument("--layout", required=True)
        parser.add_argument("--mode", choices=("strict", "offline-static"), default="strict")
        parsed = parser.parse_args(args)
        raw_layout = _read_file(parsed.layout, 256 * 1024)
        try:
            layout = raw_layout.decode("utf-8")
        except UnicodeError:
            raise WorkbookProfileInputError("INPUT_LAYOUT_ENCODING") from None
        source = _read_file(parsed.workbook, 20 * 1024 * 1024)
        inspect = (
            inspect_offline_workbook_profile
            if parsed.mode == "offline-static"
            else inspect_workbook_profile
        )
        output = inspect(workbook_bytes=source, layout_json=layout)
    except (WorkbookProfileInputError, WorkbookProfileReadError) as exc:
        sys.stderr.write(str(exc) + "\n")
        return 2
    except OSError:
        sys.stderr.write("IO_UNAVAILABLE\n")
        return 2
    except Exception:
        sys.stderr.write("INTERNAL_FAILURE\n")
        return 3
    sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
