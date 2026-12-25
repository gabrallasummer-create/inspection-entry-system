"""Manual original image intake stays owner-scoped, auditable and isolated."""

import struct
import zlib

import pytest
from conftest import authenticated_client
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError

from src.application.manual_scan_service import ManualScanError, ManualScanService
from src.infrastructure.db.manual_scan_tables import ManualScanAudit, ManualScanDraft
from src.infrastructure.ocr.manual_png import ManualPngError, inspect_manual_png
from src.infrastructure.pdf.canonical_png import encode_gray8_png
from tests.contract.test_resource_ownership_migration import alembic, ok

KEY = "manual-scan-fixture-key-01"
BASE = "/api/v1/manual-scans"


def png(value=127):
    return encode_gray8_png(bytes([value] * 6), 3, 2)


def chunk(kind, body):
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def replace_idat(data, compressed):
    offset = data.index(b"IDAT") - 4
    size = struct.unpack_from(">I", data, offset)[0]
    return data[:offset] + chunk(b"IDAT", compressed) + data[offset + 12 + size :]


def test_authenticated_create_idempotent_integrity_and_owner_isolation(app_settings, demo_db_path):
    demo_db_path.chmod(0o600)
    demo_db_path.parent.chmod(0o700)
    data = png()
    headers = {"Idempotency-Key": KEY, "Content-Type": "image/png"}
    with authenticated_client(app_settings) as owner:
        response = owner.post(BASE, content=data, headers=headers)
        assert response.status_code == 200, response.text
        view = response.json()
        assert view["width"] == 3 and view["height"] == 2 and view["revision"] == 0
        assert view["status"] == "manual_draft"
        assert view["execution_eligible"] is view["quality_release"] is False
        assert response.headers["cache-control"] == "no-store"
        again = owner.post(BASE, content=data, headers=headers)
        assert again.json() == view
        assert owner.post(BASE, content=png(126), headers=headers).status_code == 409
        detail = owner.get(BASE + "/" + view["draft_id"])
        assert detail.json() == view and detail.headers["cache-control"] == "no-store"
        image = owner.get(view["image_url"])
        assert image.content == data and image.headers["cache-control"] == "no-store"
        # Existing business routes cannot treat the isolated draft as a batch.
        assert owner.get("/api/v1/batches/" + view["draft_id"] + "/review").status_code == 404
    with authenticated_client(app_settings, user_id="other-user") as other:
        for path in (BASE + "/" + view["draft_id"], view["image_url"]):
            refused = other.get(path)
            assert refused.status_code == 404
            assert refused.headers["cache-control"] == "no-store"
            assert view["source_sha256"] not in refused.text
            assert view["image_url"] not in refused.text
        own = other.post(BASE, content=data, headers=headers)
        assert own.status_code == 200 and own.json()["draft_id"] != view["draft_id"]


def test_csrf_invalid_and_unprivate_storage_fail_without_draft(app_settings, demo_db_path):
    data = png()
    demo_db_path.chmod(0o644)
    demo_db_path.parent.chmod(0o700)
    headers = {"Idempotency-Key": KEY, "Content-Type": "image/png"}
    with authenticated_client(app_settings) as client:
        response = client.post(BASE, content=data, headers=headers)
        assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
        assert str(demo_db_path) not in response.text and KEY not in response.text
        demo_db_path.chmod(0o600)
        client.headers.pop("X-CSRF-Token")
        response = client.post(BASE, content=data, headers=headers)
        assert response.status_code == 403 and response.headers["cache-control"] == "no-store"
        assert KEY not in response.text
    engine = create_engine(f"sqlite:///{demo_db_path}")
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM manual_scan_draft")) == 0
        assert connection.scalar(text("SELECT count(*) FROM manual_scan_audit")) == 0
    engine.dispose()


@pytest.mark.parametrize("data", [b"", b"not-png", png()[:-1], png() + b"trailing"])
def test_malformed_png_refused(data):
    with pytest.raises(ManualPngError):
        inspect_manual_png(data)


def test_crc_invalid_compressed_bomb_wrong_scanline_and_extra_stream():
    good = png()
    damaged = bytearray(good)
    damaged[29] ^= 1
    for bad in (
        bytes(damaged),
        replace_idat(good, zlib.compress(b"\x00" * 1_000_000)),
        replace_idat(good, zlib.compress(b"\x05" + b"\x00" * 3 + b"\x00" * 4)),
        replace_idat(good, zlib.compress(b"\x00" * 8) + zlib.compress(b"extra")),
    ):
        with pytest.raises(ManualPngError):
            inspect_manual_png(bad)


def test_orientation_rejected_and_upright_accepted():
    good = png()

    # Minimal TIFF big-endian IFD with one orientation tag.
    def exif(orientation):
        return (
            b"MM\x00*\x00\x00\x00\x08\x00\x01\x01\x12\x00\x03\x00\x00\x00\x01"
            + struct.pack(">H", orientation)
            + b"\x00\x00\x00\x00\x00\x00"
        )

    offset = good.index(b"IDAT") - 4
    assert inspect_manual_png(good[:offset] + chunk(b"eXIf", exif(1)) + good[offset:]).width == 3
    with pytest.raises(ManualPngError):
        inspect_manual_png(good[:offset] + chunk(b"eXIf", exif(6)) + good[offset:])


def test_resource_limits_and_bad_order():
    good = png()
    header = struct.pack(">IIBBBBB", 10000, 10000, 8, 2, 0, 0, 0)
    with pytest.raises(ManualPngError):
        inspect_manual_png(good[:8] + chunk(b"IHDR", header) + good[33:])
    with pytest.raises(ManualPngError):
        inspect_manual_png(good[:8] + chunk(b"pHYs", b"\x00" * 9) + good[8:])


def test_failed_audit_rolls_back_blob_and_retry_succeeds(demo_db_path, demo_factory, monkeypatch):
    demo_db_path.chmod(0o600)
    demo_db_path.parent.chmod(0o700)
    engine = demo_factory.kw["bind"]
    service = ManualScanService(engine, demo_factory)
    original = ManualScanAudit.__init__

    def fail(*args, **kwargs):
        raise IntegrityError("fixture", {}, Exception("audit failed"))

    monkeypatch.setattr(ManualScanAudit, "__init__", fail)
    with pytest.raises(ManualScanError):
        service.create(actor="owner", trace_id="trace", key=KEY, data=png())
    with demo_factory() as session:
        assert session.scalars(select(ManualScanDraft)).all() == []
        assert session.scalars(select(ManualScanAudit)).all() == []
    monkeypatch.setattr(ManualScanAudit, "__init__", original)
    view = service.create(actor="owner", trace_id="trace", key=KEY, data=png())
    with demo_factory() as session:
        assert len(session.scalars(select(ManualScanDraft)).all()) == 1
        audit = session.scalar(select(ManualScanAudit))
        assert audit.actor == "owner" and audit.trace_id == "trace" and audit.edited_by_human
    assert service.read(actor="owner", draft_id=view["draft_id"])[1] == png()


def test_corrupt_blob_or_missing_audit_refused(demo_db_path, demo_factory):
    demo_db_path.chmod(0o600)
    demo_db_path.parent.chmod(0o700)
    service = ManualScanService(demo_factory.kw["bind"], demo_factory)
    view = service.create(actor="owner", trace_id="trace", key=KEY, data=png())
    with demo_factory.begin() as session:
        row = session.get(ManualScanDraft, view["draft_id"])
        row.original_png = b"tampered"
    with pytest.raises(ManualScanError, match="MANUAL_IMAGE_CORRUPT"):
        service.read(actor="owner", draft_id=view["draft_id"])
    with demo_factory.begin() as session:
        row = session.get(ManualScanDraft, view["draft_id"])
        row.original_png = png()
        audit = session.scalar(select(ManualScanAudit))
        session.delete(audit)
    with pytest.raises(ManualScanError, match="MANUAL_AUDIT_CORRUPT"):
        service.read(actor="owner", draft_id=view["draft_id"])


def test_migration_refuses_downgrade_when_manual_evidence_exists(tmp_path):
    db = tmp_path / "migrate.sqlite"
    ok(db, "upgrade", "head")
    engine = create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO manual_scan_draft VALUES "
                    "('draft','owner','key','hash',1,1,X'01',0,'2026-01-01')"
                )
            )
        result = alembic(db, "downgrade", "c37b9a2e610f")
        assert result.returncode != 0 and "MANUAL_SCAN_DOWNGRADE_HAS_EVIDENCE" in result.stderr
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT count(*) FROM manual_scan_draft")) == 1
    finally:
        engine.dispose()


def test_concurrent_same_key_never_duplicates_draft_or_audit(demo_db_path, demo_factory):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    demo_db_path.chmod(0o600)
    demo_db_path.parent.chmod(0o700)
    service = ManualScanService(demo_factory.kw["bind"], demo_factory)
    barrier = Barrier(2, timeout=5)

    def create(_):
        barrier.wait()
        try:
            return service.create(actor="owner", trace_id="trace", key=KEY, data=png())
        except ManualScanError as exc:
            assert exc.code in {"MANUAL_STORAGE_FAILURE", "MANUAL_CONFLICT"}
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(create, range(2)))
    retry = service.create(actor="owner", trace_id="trace", key=KEY, data=png())
    assert all(outcome is None or outcome == retry for outcome in outcomes)
    with demo_factory() as session:
        assert len(session.scalars(select(ManualScanDraft)).all()) == 1
        assert len(session.scalars(select(ManualScanAudit)).all()) == 1


def test_chunk_count_is_bounded():
    good = png()
    offset = good.index(b"IDAT") - 4
    with pytest.raises(ManualPngError):
        inspect_manual_png(good[:offset] + chunk(b"IDAT", b"") * 4097 + good[offset:])


def test_disabled_sqlite_journaling_rejects_before_storing(demo_db_path, demo_factory):
    demo_db_path.chmod(0o600)
    demo_db_path.parent.chmod(0o700)
    engine = demo_factory.kw["bind"]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode=OFF").scalar() == "off"
    service = ManualScanService(engine, demo_factory)
    with pytest.raises(ManualScanError, match="MANUAL_STORAGE_UNSAFE"):
        service.create(actor="owner", trace_id="trace", key=KEY, data=png())
    with demo_factory() as session:
        assert session.scalars(select(ManualScanDraft)).all() == []
        assert session.scalars(select(ManualScanAudit)).all() == []


def test_manual_image_input_errors_are_uncacheable_and_do_not_echo_input(
    app_settings, demo_db_path
):
    demo_db_path.chmod(0o600)
    demo_db_path.parent.chmod(0o700)
    secret = b"fixture-sensitive-png-data"
    with authenticated_client(app_settings) as client:
        invalid = client.post(
            BASE, content=secret, headers={"Idempotency-Key": KEY, "Content-Type": "image/png"}
        )
        assert invalid.status_code == 422 and invalid.headers["cache-control"] == "no-store"
        assert secret.decode() not in invalid.text and KEY not in invalid.text
        wrong_type = client.post(
            BASE, content=secret, headers={"Idempotency-Key": KEY, "Content-Type": "text/plain"}
        )
        assert wrong_type.status_code == 415 and wrong_type.headers["cache-control"] == "no-store"
        assert secret.decode() not in wrong_type.text


def test_anonymous_guard_refusal_is_uncacheable(app_settings):
    from conftest import TEST_LOGIN_ORIGIN, make_test_login_service
    from fastapi.testclient import TestClient

    from src.api.main import create_app

    with TestClient(
        create_app(app_settings, login_service=make_test_login_service()),
        base_url=TEST_LOGIN_ORIGIN,
        client=("127.0.0.1", 50000),
    ) as client:
        result = client.get(BASE + "/not-a-real-id")
    assert result.status_code == 401
    assert result.headers["cache-control"] == "no-store"
    assert "not-a-real-id" not in result.text
