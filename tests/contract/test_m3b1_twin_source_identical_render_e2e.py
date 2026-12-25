"""§8.2:809 — two *different* sources that render to the *same* bundle are two batches.

Why this file exists
--------------------
§8.2:809 asks for the case where the rendered output cannot tell two uploads apart. It has
been an explicitly recorded gap since the 16th revision: the registry held exactly two
documents (``SYNTHETIC-PDF-1``, one page; ``SYNTHETIC-PDF-3``, three pages with a rotated
middle page) and **no two of them share a single page bitmap**, so the case was unreachable
and stayed unverified rather than being approximated by a weaker claim.

It became reachable when the registry gained a twin pair:

* ``SYNTHETIC-PDF-TWIN-A`` — one page, one drawing;
* ``SYNTHETIC-PDF-TWIN-B`` — the *same* drawing plus a source-level no-op (a ``%`` comment
  and an empty ``q Q`` save/restore pair), so the bytes differ and the pixels do not.

Why it matters, and not just as a missing tick: for a PDF the identity is
``sha256("pdf\\x1f" + source_digest + "\\x1f" + render_params_digest)`` — it is anchored on
the **source**, not on the rendered bundle. If it were anchored on the rendered bytes, these
two uploads would collide on one identity and the new unique constraint would reject the
second one outright. So this is the one place where the model's choice is load-bearing, and
it is pinned from both sides below: the two batches really are two, *and* a bundle-derived
identity really would have collided.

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
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from config.settings import Settings
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.pdf.pdf_renderer import render_document
from src.infrastructure.pdf.render_params import RenderParams
from src.infrastructure.pdf.synthetic_pdfs import digest_of, pdf_bytes

ROOT = Path(__file__).resolve().parents[2]
UPLOADS_URL = "/api/v1/uploads"
DETECTION_DATE = "2026-01-15"

TWIN_A = "SYNTHETIC-PDF-TWIN-A"
TWIN_B = "SYNTHETIC-PDF-TWIN-B"


# -- identities, recomputed here (no application code) -------------------------------


def _pdf_identity(source_digest: str, render_params_digest: str) -> str:
    """§5.13: ``sha256("pdf\\x1f" + source_digest + "\\x1f" + render_params_digest)``."""
    return hashlib.sha256(
        b"pdf\x1f" + source_digest.encode("ascii") + b"\x1f" + render_params_digest.encode("ascii")
    ).hexdigest()


def _image_identity(file_digest: str) -> str:
    """§5.13: ``sha256("img\\x1f" + file_digest)`` — what a *bundle*-derived identity is."""
    return hashlib.sha256(b"img\x1f" + file_digest.encode("ascii")).hexdigest()


# -- harness --------------------------------------------------------------------------


def _alembic(db_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run Alembic in a subprocess, pointed at ``db_path`` via ``DB_URL``.

    ``DB_URL`` is the only lever that reaches ``migrations/env.py``; it reads
    ``load_settings().db_url`` and ignores ``cfg.set_main_option("sqlalchemy.url", ...)``
    entirely (measured in the 124 log).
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


def _post_pdf(client: TestClient, key: str, file_name: str):
    return client.post(
        UPLOADS_URL,
        json={
            "detection_date": DETECTION_DATE,
            "pages": [
                {
                    "file_name": file_name,
                    "data_base64": base64.b64encode(pdf_bytes(key)).decode("ascii"),
                }
            ],
        },
    )


def _dpi_of(client: TestClient) -> int:
    return int(client.app.state.resources.settings.pdf_render_dpi)


def _batch_row(factory: sessionmaker[Session], batch_id: str) -> ScanBatch:
    with factory() as session:
        row = session.get(ScanBatch, batch_id)
        assert row is not None, f"no scan_batch row for {batch_id}"
        return row


# -- 1. the precondition must be measured, not assumed --------------------------------


def test_the_twin_fixtures_differ_at_the_source_and_render_to_identical_pixels():
    """If these two ever stop being twins, every test below becomes a weaker claim.

    Measured, not asserted from the recipe: a no-op in a content stream is *claimed* not to
    draw, and a claim is not evidence.
    """
    source_a = digest_of(pdf_bytes(TWIN_A))
    source_b = digest_of(pdf_bytes(TWIN_B))
    assert source_a != source_b, "the two sources must really be different bytes"

    rendered_a = render_document(pdf_bytes(TWIN_A))
    rendered_b = render_document(pdf_bytes(TWIN_B))
    assert rendered_a.pages[0].png_bytes == rendered_b.pages[0].png_bytes, (
        "the twin pair must render to identical pixels, or §8.2:809 is not what is tested"
    )
    assert rendered_a.render_params_digest == rendered_b.render_params_digest


# -- 2. §8.2:809 itself ----------------------------------------------------------------


def test_two_sources_with_one_rendered_bundle_still_make_two_batches(world):
    """§8.2:809 — different PDFs, identical rendered bitmaps, two independent batches.

    Run on a database only Alembic has written to, because this is the case the new unique
    constraint sits on: a second batch with a *different* identity must be accepted, and
    the acceptance has to be the constraint's, not the service layer's.
    """
    client = world.client()
    first = _post_pdf(client, TWIN_A, "twin-a.pdf")
    second = _post_pdf(client, TWIN_B, "twin-b.pdf")
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert first.json()["batch_id"] != second.json()["batch_id"], (
        "identical pixels must not be mistaken for the same upload"
    )

    one = _batch_row(world.factory, first.json()["batch_id"])
    other = _batch_row(world.factory, second.json()["batch_id"])

    assert one.source_digest == digest_of(pdf_bytes(TWIN_A))
    assert other.source_digest == digest_of(pdf_bytes(TWIN_B))
    assert one.source_digest != other.source_digest

    # The point of the whole exercise: the rendered bundle is *one* bundle.
    assert one.file_digest == other.file_digest, (
        "the twins must produce byte-identical rendered output for this case to be §8.2:809"
    )
    assert one.render_params_digest == other.render_params_digest
    assert one.render_params_digest == RenderParams(dpi=_dpi_of(client)).digest()

    assert one.ingest_identity != other.ingest_identity
    assert one.ingest_identity == _pdf_identity(one.source_digest, one.render_params_digest)
    assert other.ingest_identity == _pdf_identity(other.source_digest, other.render_params_digest)

    with world.factory() as session:
        rows = session.execute(
            select(ScanBatch.id, ScanBatch.source_digest, ScanBatch.ingest_identity)
        ).all()
    assert len({row[2] for row in rows}) == 2, "two uploads, two identities — no collision"
    assert {row[1] for row in rows} == {digest_of(pdf_bytes(TWIN_A)), digest_of(pdf_bytes(TWIN_B))}


def test_a_bundle_derived_identity_would_have_collided_here(world):
    """The counter-probe: this is the case that separates the two candidate models.

    Without it, "two batches" above could be green for a reason that has nothing to do with
    the identity being source-anchored. Here the *same* rendered bundle is fed to the image
    identity — the one that keys off the bytes — and the two uploads collapse into one
    value. So had the PDF identity been bundle-derived, the unique constraint would have
    rejected the second upload, and §8.2:809 would have failed with a 4xx instead.
    """
    client = world.client()
    first = _post_pdf(client, TWIN_A, "twin-a.pdf")
    second = _post_pdf(client, TWIN_B, "twin-b.pdf")
    assert first.status_code == 201 and second.status_code == 201

    one = _batch_row(world.factory, first.json()["batch_id"])
    other = _batch_row(world.factory, second.json()["batch_id"])
    assert one.file_digest == other.file_digest
    assert _image_identity(one.file_digest) == _image_identity(other.file_digest), (
        "a bundle-derived identity cannot tell these two uploads apart"
    )
    assert one.ingest_identity != other.ingest_identity, (
        "the identity actually used does tell them apart — that is the whole point"
    )


def test_each_twin_batch_keeps_its_own_source_as_the_authoritative_provenance(world):
    """Provenance must survive as *two* rows, not as one row that later got overwritten.

    Kept deliberately thin: the identity arithmetic has its own test. This exists so a
    green identity assertion cannot be the only thing these fixtures prove.
    """
    client = world.client()
    first = _post_pdf(client, TWIN_A, "twin-a.pdf")
    second = _post_pdf(client, TWIN_B, "twin-b.pdf")
    assert first.status_code == 201 and second.status_code == 201

    with world.factory() as session:
        pairs = session.execute(
            select(
                ScanBatch.source_digest, ScanBatch.file_digest, ScanBatch.render_params_digest
            ).order_by(ScanBatch.source_digest)
        ).all()

    assert len(pairs) == 2
    sources = {row[0] for row in pairs}
    assert sources == {digest_of(pdf_bytes(TWIN_A)), digest_of(pdf_bytes(TWIN_B))}
    assert len({row[1] for row in pairs}) == 1, "one rendered bundle, recorded twice"
    assert len({row[2] for row in pairs}) == 1, "same render parameters on both"
