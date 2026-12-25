"""Create an isolated demo database + storage root and emit a loadable env file.

The application never migrates or adopts a database that already exists, so each demo run
gets its own throw-away root:

    var/demo/<timestamp>-<random>/{demo.db, storage/}

and a shell-safe env file at ``var/demo/demo.env`` that the parent shell must load before
starting the app (``--factory`` calls ``create_app()`` with no arguments, so the demo
configuration can only arrive through the environment):

    uv run --frozen python -m scripts.demo_env
    set -a; . var/demo/demo.env; set +a
    uv run --frozen alembic upgrade head
    uv run --frozen python -m scripts.dev

``--clean`` removes **only** the root recorded by this script.
"""

from __future__ import annotations

import argparse
import json
import secrets
import shutil
from datetime import UTC, datetime
from pathlib import Path
from shlex import quote

ROOT = Path(__file__).resolve().parents[1]
DEMO_PARENT = ROOT / "var" / "demo"
ENV_NAME = "demo.env"
CURRENT_NAME = "current-root.txt"
OWNER_NAME = "owner.json"


def _new_root() -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    return DEMO_PARENT / f"{stamp}-{secrets.token_hex(3)}"


def create() -> Path:
    root = _new_root()
    database = root / "demo.db"
    storage = root / "storage"
    storage.mkdir(parents=True, exist_ok=True)

    env_path = DEMO_PARENT / ENV_NAME
    env_path.write_text(
        "\n".join(
            [
                f"DEMO_ROOT={quote(str(root))}",
                f"DB_URL={quote(f'sqlite:///{database}')}",
                f"STORAGE_LOCAL_PATH={quote(str(storage))}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (root / OWNER_NAME).write_text(
        json.dumps(
            {
                "created_at": datetime.now(UTC).isoformat(),
                "root": str(root),
                "database": str(database),
                "storage": str(storage),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (DEMO_PARENT / CURRENT_NAME).write_text(str(root) + "\n", encoding="utf-8")

    print(f"demo root: {root}")
    print(f"env file : {env_path}")
    print("load it in the parent shell before starting:")
    print(f"    set -a; . {env_path}; set +a")
    return root


def clean() -> Path | None:
    marker = DEMO_PARENT / CURRENT_NAME
    if not marker.exists():
        print("nothing to clean: no recorded demo root")
        return None
    root = Path(marker.read_text(encoding="utf-8").strip())
    # Deletion guard: only ever remove a directory this script created under DEMO_PARENT.
    resolved = root.resolve()
    if DEMO_PARENT.resolve() not in resolved.parents:
        raise SystemExit(f"refusing to delete a path outside the demo root: {root}")
    if resolved == DEMO_PARENT.resolve():
        raise SystemExit("refusing to delete the demo parent directory")
    if (root / OWNER_NAME).exists() and root.exists():
        shutil.rmtree(root)
        marker.unlink(missing_ok=True)
        print(f"removed demo root: {root}")
        return root
    raise SystemExit(f"refusing to delete an unrecognised directory: {root}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Create or clean the isolated demo environment.")
    parser.add_argument("--clean", action="store_true", help="remove only the recorded demo root")
    args = parser.parse_args()
    if args.clean:
        clean()
    else:
        create()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
