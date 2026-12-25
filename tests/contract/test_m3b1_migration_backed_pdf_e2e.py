"""M3-b1 §8.2: the PDF upload path end-to-end, on a database only Alembic has written to.

Why a third file
----------------
Two existing files look like they already cover this, and measured, neither does:

* ``tests/contract/test_pdf_upload_api.py`` uploads a registered PDF over real HTTP, but
  its database comes from ``conftest.demo_db_path`` — ``Base.metadata.create_all()`` plus a
  hand-written ``alembic_version`` row (``tests/conftest.py:51-55``). ``create_all`` renders
  whatever the ORM happens to declare *today*, so it cannot catch a divergence between the
  ORM and the migration production actually runs. Measured: that file never mentions
  ``ingest_identity`` at all (0 occurrences).
* ``tests/contract/test_m3b1_ingest_identity.py`` *is* migration-backed (it really runs
  ``alembic upgrade head``), but it drives ``IngestionService`` directly and only in
  **image** mode; its one PDF-adjacent case asserts that incomplete provenance is refused
  before any transaction opens.

So "PDF mode + real HTTP + a migration-built database" is covered nowhere, and these §8.2
bullets rest on exactly that combination:

* §8.2:808 / §5.13 — the PDF identity is
  ``sha256("pdf\\x1f" + source_digest + "\\x1f" + render_params_digest)``;
* §8.2:810 — the same PDF at a different DPI mints a second batch, with ``source_digest``
  equal and ``file_digest`` different;
* §8.2:816-817 — after upgrade there is no NULL ``ingest_identity``, the new unique
  constraint exists and ``uq_scan_batch_digest`` is gone;
* §8.2:812 — historical rows are backfilled to ``sha256("img\\x1f" + file_digest)``;
* §8.2:820 / D12 — downgrade is refused while any row carries PDF provenance.

NOT covered here, and deliberately not claimed *by this file*: §8.2:809's "different PDFs +
*identical* rendered bitmaps must still yield two batches". Measured: at the time this file
was written the registry held exactly two documents (``SYNTHETIC-PDF-1``, 1 page;
``SYNTHETIC-PDF-3``, 3 pages) and **no two of them render to the same page-bitmap set**, so
that sub-case was unreachable. It stopped being unreachable when the registry gained the
twin pair — see ``tests/contract/test_m3b1_twin_source_identical_render_e2e.py``, which is
where §8.2:809 is now pinned. (Only this docstring changed; no assertion here moved.)

Everything is SYNTHETIC: the database file and the storage root live under ``tmp_path``;
``var/inspection.db`` is never touched.
"""

import base64
import hashlib
import os
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest
from conftest import authenticated_client
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from config.settings import Settings
from src.infrastructure.db.extraction_tables import ScanBatch, ScanDocument, ScanPage
from src.infrastructure.pdf.render_params import RenderParams
from src.infrastructure.pdf.synthetic_pdfs import digest_of, pdf_bytes

ROOT = Path(__file__).resolve().parents[2]
UPLOADS_URL = "/api/v1/uploads"
DETECTION_DATE = "2026-01-15"

PDF_1 = "SYNTHETIC-PDF-1"  # 1 page, portrait
PDF_3 = "SYNTHETIC-PDF-3"  # 3 pages, page 2 carries /Rotate 90

# Both below DEFAULT_SKIP_DPI (300); the identity does not depend on preprocess, but
# staying under it keeps these batches comparable with every other PDF test in the suite.
DEFAULT_DPI = 150
OTHER_DPI = 200

# The head, asserted against rather than imported, so a future head movement shows up here
# as a wrong constant and not as a silently-passing test.
MIGRATION_HEAD = "052bb3106e4d"
PREVIOUS_REVISION = "b7c2f1a9d3e4"


# -- identities, recomputed here (no application code) -------------------------------


def _pdf_identity(source_digest: str, render_params_digest: str) -> str:
    """§5.13: ``sha256("pdf\\x1f" + source_digest + "\\x1f" + render_params_digest)``."""
    return hashlib.sha256(
        b"pdf\x1f" + source_digest.encode("ascii") + b"\x1f" + render_params_digest.encode("ascii")
    ).hexdigest()


def _image_identity(file_digest: str) -> str:
    """§5.13: ``sha256("img\\x1f" + file_digest)``."""
    return hashlib.sha256(b"img\x1f" + file_digest.encode("ascii")).hexdigest()


# -- harness --------------------------------------------------------------------------


def _alembic(db_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run Alembic in a subprocess, pointed at ``db_path`` via ``DB_URL``.

    ``DB_URL`` is the only lever that reaches ``migrations/env.py`` — it reads
    ``load_settings().db_url`` and ignores ``cfg.set_main_option("sqlalchemy.url", ...)``
    entirely (measured: setting that option to a non-existent path still upgrades fine and
    never creates that file). Subprocess rather than the in-process API because the
    autouse ``isolated_environment`` fixture has already ``chdir``-ed into ``tmp_path``.
    """
    env = dict(os.environ)
    env["DB_URL"] = f"sqlite:///{db_path}"
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, capture_output=True, text=True
    )


class _World:
    """A throw-away database that only Alembic has written to, plus a client factory."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.engine: Engine = create_engine(f"sqlite:///{db_path}")
        self.factory: sessionmaker[Session] = sessionmaker(
            bind=self.engine, expire_on_commit=False, future=True
        )
        self._stack = ExitStack()

    def client(self, **overrides: object) -> TestClient:
        settings = Settings(
            app_env="test",
            db_url=SecretStr(f"sqlite:///{self.db_path}"),
            storage_local_path=self.db_path.parent / "storage",
            pdf_ingest_enabled=True,
            **overrides,
        )
        return self._stack.enter_context(authenticated_client(settings))

    def close(self) -> None:
        self._stack.close()
        self.engine.dispose()


@pytest.fixture
def world(tmp_path: Path):
    db_path = tmp_path / "migrated.db"
    upgraded = _alembic(db_path, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    instance = _World(db_path)
    try:
        yield instance
    finally:
        instance.close()


# -- helpers ------------------------------------------------------------------------


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _post_pdf(client: TestClient, key: str, file_name: str = "report.pdf"):
    return client.post(
        UPLOADS_URL,
        json={
            "detection_date": DETECTION_DATE,
            "pages": [{"file_name": file_name, "data_base64": _b64(pdf_bytes(key))}],
        },
    )


def _dpi_of(client: TestClient) -> int:
    """The render DPI this client was actually built with (never a hard-coded guess)."""
    return int(client.app.state.resources.settings.pdf_render_dpi)


def _batch_row(factory: sessionmaker[Session], batch_id: str) -> ScanBatch:
    with factory() as session:
        row = session.get(ScanBatch, batch_id)
        assert row is not None, f"no scan_batch row for {batch_id}"
        return row


def _create_table_sql(engine: Engine, table: str) -> str:
    with engine.begin() as connection:
        sql = connection.execute(
            text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :name"),
            {"name": table},
        ).scalar_one()
    return str(sql)


# -- 1. the E2E itself ---------------------------------------------------------------


def test_a_pdf_upload_on_a_migration_built_database_writes_the_pdf_identity(world):
    """§8.2:808 / §5.13 — the PDF identity formula, never asserted anywhere before.

    ``test_m3b1_ingest_identity.py`` proves the *image* formula on a migrated database and
    ``test_pdf_upload_api.py`` proves PDF provenance reaches the row, but the PDF identity
    itself — the column the new unique constraint actually guards — is asserted nowhere.
    """
    client = world.client()
    response = _post_pdf(client, PDF_3)
    assert response.status_code == 201, response.text

    row = _batch_row(world.factory, response.json()["batch_id"])
    assert row.source_digest == digest_of(pdf_bytes(PDF_3)), "source_digest is the PDF bytes"
    # PDF rows carry both provenance digests (D5a: NOT NULL in this mode).
    assert row.render_params_digest is not None, "a PDF batch must name its render parameters"
    assert row.ingest_identity == _pdf_identity(row.source_digest, row.render_params_digest)
    # Cross-check, not an independent recomputation: the DPI that reached the row is the
    # one this client was configured with (uses RenderParams, i.e. application code).
    assert row.render_params_digest == RenderParams(dpi=_dpi_of(client)).digest()


def test_the_migrated_schema_rejects_a_null_ingest_identity(world):
    """§8.2:816 — step 5 of the 7-step migration must land as a real NOT NULL.

    On an empty database "no NULL after upgrade" is vacuous (there are no rows), so the
    column is probed directly instead: the *database* must refuse the write, which only
    holds if the migration's ``batch_alter_table`` rebuilt the table with NOT NULL.
    """
    client = world.client()
    response = _post_pdf(client, PDF_3)
    assert response.status_code == 201, response.text

    # Counter-probe first: the very same UPDATE succeeds with a legal value, so a failure
    # below is attributable to the constraint and not to a malformed statement.
    with world.engine.begin() as connection:
        connection.execute(
            text("UPDATE scan_batch SET ingest_identity = :value"),
            {"value": _pdf_identity("0" * 64, "1" * 64)},
        )

    with pytest.raises(IntegrityError), world.engine.begin() as connection:
        connection.execute(text("UPDATE scan_batch SET ingest_identity = NULL"))


def test_the_migrated_unique_constraint_rejects_a_duplicate_identity(world):
    """§8.2:817 — step 6: the new unique constraint must actually be enforceable.

    Measured before writing this: ``IntegrityError`` appears nowhere in ``tests/``, so the
    uniqueness half of the identity model has never been exercised behaviourally —
    ``test_m3b1_ingest_identity.py:219`` comments that "the unique constraint must still
    reject a second batch" but asserts service-level reuse, which stays green even with the
    constraint dropped entirely.

    Behaviour, not name: on SQLite a named UNIQUE degenerates to ``sqlite_autoindex_*`` and
    ``inspect().get_indexes()`` returns ``[]``, so the constraint name is only visible in
    ``sqlite_master.sql`` (asserted separately below).
    """
    client = world.client()
    first = _post_pdf(client, PDF_1)
    second = _post_pdf(client, PDF_3)
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text

    one = _batch_row(world.factory, first.json()["batch_id"])
    other = _batch_row(world.factory, second.json()["batch_id"])
    assert one.ingest_identity != other.ingest_identity

    with pytest.raises(IntegrityError), world.engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE scan_batch SET ingest_identity = "
                "(SELECT ingest_identity FROM scan_batch WHERE id = :other) "
                "WHERE id = :one"
            ),
            {"other": other.id, "one": one.id},
        )


def test_two_different_pdfs_produce_two_independent_batches(world):
    """§8.2:809, the reachable half: different PDFs -> different identities, no conflict."""
    client = world.client()
    first = _post_pdf(client, PDF_1, file_name="one.pdf")
    second = _post_pdf(client, PDF_3, file_name="three.pdf")
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert first.json()["batch_id"] != second.json()["batch_id"]

    with world.factory() as session:
        identities = set(session.scalars(select(ScanBatch.ingest_identity)).all())
        assert len(identities) == 2, identities

    one = _batch_row(world.factory, first.json()["batch_id"])
    three = _batch_row(world.factory, second.json()["batch_id"])
    assert one.source_digest == digest_of(pdf_bytes(PDF_1))
    assert three.source_digest == digest_of(pdf_bytes(PDF_3))
    assert one.ingest_identity != three.ingest_identity


def test_the_same_pdf_at_two_dpis_shares_the_source_but_not_the_identity(world):
    """§8.2:810 — same PDF, different DPI: two batches, same source, different bundle.

    ``test_pdf_upload_api.py`` already covers this at the HTTP level, but on a
    ``create_all`` database and without ever looking at ``ingest_identity``; this is the
    same scenario on the migrated schema and against the identity column.
    """
    low = world.client()
    high = world.client(pdf_render_dpi=OTHER_DPI)
    assert _dpi_of(low) == DEFAULT_DPI

    first = _post_pdf(low, PDF_3)
    second = _post_pdf(high, PDF_3)
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text

    one = _batch_row(world.factory, first.json()["batch_id"])
    other = _batch_row(world.factory, second.json()["batch_id"])

    assert one.source_digest == other.source_digest == digest_of(pdf_bytes(PDF_3))
    assert one.file_digest != other.file_digest, "different DPI -> different rendered bytes"
    assert one.render_params_digest != other.render_params_digest
    assert one.ingest_identity != other.ingest_identity
    assert other.ingest_identity == _pdf_identity(other.source_digest, other.render_params_digest)


# -- 2. what only the migration can prove --------------------------------------------


def test_the_new_constraint_exists_and_the_old_one_is_gone(world):
    """§8.2:817 — ``uq_scan_batch_ingest_identity`` in, ``uq_scan_batch_digest`` out.

    Read from ``sqlite_master.sql`` because that is the only place a named UNIQUE survives
    on SQLite (``PRAGMA index_list`` reports ``sqlite_autoindex_*``).
    """
    ddl = _create_table_sql(world.engine, "scan_batch")
    assert "uq_scan_batch_owner_ingest_identity" in ddl, ddl
    assert "UNIQUE (owner_user_id, ingest_identity)" in ddl, ddl
    indexes = inspect(world.engine).get_indexes("scan_batch")
    assert any(
        i["name"] == "uq_scan_batch_unowned_ingest_identity" and i["unique"] for i in indexes
    )
    assert "uq_scan_batch_digest" not in ddl, ddl


def test_historical_image_rows_are_backfilled_on_upgrade(tmp_path: Path):
    """§8.2:812 + :816 — step 3 of the 7-step migration, on rows that actually exist.

    Every other ``upgrade head`` in the suite runs against an empty table, where the
    backfill loop iterates zero times and both of the migration's self-checks pass on
    ``0 == 0``. This seeds the *previous* revision's schema first, so the backfill, the
    NOT NULL tightening and the new unique constraint all have real rows to work on.
    """
    db_path = tmp_path / "legacy.db"
    staged = _alembic(db_path, "upgrade", PREVIOUS_REVISION)
    assert staged.returncode == 0, staged.stdout + staged.stderr

    legacy = ("1111111111111111111111111111111111111111111111111111111111111111", "legacy-a")
    other = ("2222222222222222222222222222222222222222222222222222222222222222", "legacy-b")

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as connection:
            for file_digest, suffix in (legacy, other):
                connection.execute(
                    text(
                        "INSERT INTO scan_batch (id, source, uploaded_by, file_name, "
                        "file_digest, byte_size, page_count, status, attempt_count, trace_id, "
                        "attempt_token, created_at, updated_at) VALUES (:id, 'web', 'tester', "
                        ":file_name, :file_digest, 3, 1, 'reviewing', 1, 'trace', 'token', "
                        "'2026-01-15 12:00:00', '2026-01-15 12:00:00')"
                    ),
                    {
                        "id": f"batch-{suffix}",
                        "file_name": f"{suffix}.zip",
                        "file_digest": file_digest,
                    },
                )

        # Named, not ``head``: head has moved on to the M4-a2 judgment migration, and
        # this test is about the backfill in step 3 of *this* migration (MIGRATION_HEAD).
        upgraded = _alembic(db_path, "upgrade", MIGRATION_HEAD)
        assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr

        with engine.begin() as connection:
            nulls = connection.execute(
                text("SELECT COUNT(*) FROM scan_batch WHERE ingest_identity IS NULL")
            ).scalar_one()
            assert nulls == 0, "step 4a: no row may survive the backfill with a NULL identity"

            rows = connection.execute(
                text("SELECT id, file_digest, ingest_identity, source_digest FROM scan_batch")
            ).all()
            assert len(rows) == 2
            for _, file_digest, identity, source_digest in rows:
                assert identity == _image_identity(file_digest)
                assert source_digest is None, "image rows carry no PDF provenance"
    finally:
        engine.dispose()


def test_downgrade_is_refused_while_pdf_provenance_exists(world):
    """§8.2:820 / D12 — downgrade must fail closed rather than discard provenance.

    The existing ``downgrade -1`` test runs on an empty database, which passes straight
    through both of the migration's refusal gates (``0 != 0`` is false). Here the database
    carries a real PDF row, so the first gate — any row with ``source_digest IS NOT NULL``
    — has to fire.
    """
    client = world.client()
    response = _post_pdf(client, PDF_3)
    assert response.status_code == 201, response.text

    # Named, not ``-1``: the world is at the real head (the app refuses to start on any
    # other version), and ``-1`` now undoes the M4-a2 migration — which has no refusal
    # gate, so it would succeed and the gate under test would never run. Going down to
    # the M2 revision makes alembic run M4-a2's downgrade (no PDF rows ⇒ allowed) and
    # then *this* migration's downgrade, which is the one that has to refuse.
    result = _alembic(world.db_path, "downgrade", "e41da4aaa1e2")
    assert result.returncode != 0, result.stdout + result.stderr
    assert "downgrade refused" in result.stdout + result.stderr

    with world.engine.begin() as connection:
        version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    assert version == MIGRATION_HEAD, "a refused downgrade must leave the version untouched"


# -- 3. a PDF batch is a real batch, not just an identity ----------------------------


def test_the_pdf_batch_lands_its_pages_on_the_migrated_schema(world):
    """Sanity: the migrated ``scan_page`` table really takes PDF-derived rows.

    Kept deliberately thin — geometry and DPI have their own tests elsewhere. This exists
    so that a green identity assertion cannot be the *only* thing an uploaded PDF proves
    on a migration-built database.
    """
    client = world.client()
    response = _post_pdf(client, PDF_3)
    assert response.status_code == 201, response.text
    batch_id = response.json()["batch_id"]

    # Pages hang off scan_document, not off the batch id — join, do not prefix-match.
    # ORDER BY is not decoration: SQL guarantees no row order, and "it happens to come
    # back 1,2,3 on SQLite today" is exactly the kind of green that breaks elsewhere.
    with world.factory() as session:
        rows = session.execute(
            select(ScanPage.page_no, ScanPage.dpi)
            .join(ScanDocument, ScanPage.document_id == ScanDocument.id)
            .where(ScanDocument.batch_id == batch_id)
            .order_by(ScanPage.page_no)
        ).all()
    assert [page_no for page_no, _ in rows] == [1, 2, 3]
    assert {dpi for _, dpi in rows} == {_dpi_of(client)}
