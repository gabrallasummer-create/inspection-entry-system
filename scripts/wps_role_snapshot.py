"""Validate, publish or inspect a local WPS directory role snapshot."""

import argparse
import csv
import json
import os
import stat
import sys
from collections import Counter
from pathlib import Path

from src.application.roles import Role
from src.infrastructure.wps_role_mapping import (
    DirectoryRole,
    LocalWpsRoleMapping,
    parse_snapshot,
    validate_snapshot,
)


def _require_regular_file(path: Path, *, allow_missing: bool = False) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        if allow_missing:
            return
        raise
    if not stat.S_ISREG(mode):
        raise ValueError("expected a regular file")


def _load_input(path: Path) -> list[DirectoryRole]:
    _require_regular_file(path)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        if path.suffix.lower() == ".json":
            return parse_snapshot(json.load(stream))
        if path.suffix.lower() != ".csv":
            raise ValueError("unsupported snapshot format")
        reader = csv.reader(stream, strict=True)
        if next(reader, None) != ["company_id", "user_id", "role"]:
            raise ValueError("invalid CSV header")
        return parse_snapshot(list(reader))


def _require_private_destination(path: Path) -> None:
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        raise PermissionError("snapshot destination requires a private directory")
    _require_regular_file(path, allow_missing=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate").add_argument("source", type=Path)
    publish = commands.add_parser("publish")
    publish.add_argument("source", type=Path)
    publish.add_argument("snapshot", type=Path)
    commands.add_parser("inspect").add_argument("snapshot", type=Path)
    args = parser.parse_args(argv)

    try:
        if args.command == "inspect":
            _require_regular_file(args.snapshot)
            roles = LocalWpsRoleMapping(args.snapshot).read_snapshot()
            counts = Counter(roles.values())
            print(json.dumps({"total": len(roles), **{role.value: counts[role] for role in Role}}))
        else:
            entries = _load_input(args.source)
            validate_snapshot(entries)
            if args.command == "publish":
                _require_private_destination(args.snapshot)
                LocalWpsRoleMapping(args.snapshot).replace_snapshot(entries)
    except (OSError, ValueError, csv.Error, RecursionError):
        print("WPS_ROLE_SNAPSHOT_REJECTED", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
