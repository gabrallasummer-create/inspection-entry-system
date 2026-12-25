"""Create a new migration without shell interpolation or modifying existing files."""

import os

from alembic import command
from alembic.config import Config


def main() -> None:
    message = os.environ.get("MIGRATION_MESSAGE", "").strip()
    if not message:
        raise SystemExit('Usage: make migration msg="describe the change"')
    command.revision(Config("alembic.ini"), message=message, autogenerate=True)


if __name__ == "__main__":
    main()
