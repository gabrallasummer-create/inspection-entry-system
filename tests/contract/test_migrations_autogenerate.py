"""M3-b1 Tooling Major: autogenerate must not propose dropping the M3 tables.

The defect this guards
----------------------
``migrations/env.py`` builds ``target_metadata`` from ``Base.metadata``, and autogenerate
compares that metadata against the live database: anything present in the database but
absent from the metadata is reported as a DROP. ``env.py`` originally imported only
``src.infrastructure.db.model_tables`` (M2), so against a database that already held the
M3 tables autogenerate proposed:

    ('remove_table', Table('scan_batch', ...))
    ('remove_table', Table('scan_document', ...))
    ...

which is a destructive migration waiting for someone to run ``make migration``.

``upgrade`` / ``downgrade`` / ``stamp`` never read ``target_metadata``, which is exactly why
the defect stayed invisible to the whole test suite while it was open.

Why ``alembic check``
---------------------
It runs the same comparison autogenerate runs but writes no revision file, so this can be
asserted in the default suite without leaving artefacts in ``versions/``.

Everything is SYNTHETIC: the database lives under ``tmp_path``.
"""

import ast
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# The substrings a destructive autogenerate would emit; asserted on top of the exit code
# so a future Alembic that changes its exit convention still fails legibly here.
DESTRUCTIVE_MARKERS = ("remove_table", "drop_table", "drop_column")


def _alembic(db_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["DB_URL"] = f"sqlite:///{db_path}"
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, capture_output=True, text=True
    )


def test_autogenerate_sees_no_drift_on_a_migrated_database(tmp_path: Path) -> None:
    """The migrated schema and the ORM metadata must agree — no ops, and no DROPs."""
    db_path = tmp_path / "migrated.db"
    upgraded = _alembic(db_path, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr

    checked = _alembic(db_path, "check")
    output = checked.stdout + checked.stderr
    assert checked.returncode == 0, (
        "autogenerate sees drift between the migration head and the ORM metadata; "
        f"`env.py` is probably missing a table module again:\n{output}"
    )
    for marker in DESTRUCTIVE_MARKERS:
        assert marker not in output, f"autogenerate proposed a destructive operation:\n{output}"


def test_the_migration_modules_are_registered_for_autogenerate() -> None:
    """The root cause, stated directly: every table module must reach ``target_metadata``.

    Kept next to the behavioural test above because that one is coarse — it says "there is
    drift" without saying what is missing. This one names the requirement.

    Parsed, not string-matched: a plain substring check would break the moment an
    auto-formatter merges the two imports into one parenthesised statement (which is
    exactly what happened when this test was first written).
    """
    source = (ROOT / "src/infrastructure/db/migrations/env.py").read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module == "src.infrastructure.db":
            imported.update(alias.name for alias in node.names)

    # `judgment_tables` (M4-a2) was already imported by `env.py` yet missing here: the set below
    # was checking two of the three modules, so silently dropping the third would have passed.
    for module in ("model_tables", "extraction_tables", "judgment_tables", "wps_sync_registration"):
        assert module in imported, (
            f"migrations/env.py no longer imports {module}; autogenerate would propose "
            "dropping the tables it defines"
        )
