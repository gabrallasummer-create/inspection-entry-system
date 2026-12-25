"""Operator-created field evidence is isolated, fenced and independently audited."""

import json
import math
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from conftest import authenticated_client
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.application.manual_scan_service import ManualScanError, ManualScanService
from src.infrastructure.db.manual_scan_tables import ManualScanAudit, ManualScanField
from tests.contract.test_manual_scan_draft import BASE, KEY, png

KEY_A = "manual-field-operation-0001"
KEY_B = "manual-field-operation-0002"
KEY_C = "manual-field-operation-0003"


def field(name="Particle size", value=None, unit=None):
    return {
        "name": name,
        "value": value,
        "unit": unit,
        "bbox": {"x": 0, "y": 0, "width": 2, "height": 1},
    }


@pytest.fixture
def setup(demo_db_path, demo_factory):
    demo_db_path.chmod(0o600)
    demo_db_path.parent.chmod(0o700)
    service = ManualScanService(demo_factory.kw["bind"], demo_factory)
    view = service.create(actor="owner", trace_id="create-trace", key=KEY, data=png())
    return service, demo_factory, view["draft_id"]


def write(service, draft, key, revision, payload, field_id=None, actor="owner"):
    return service.write_field(
        draft_id=draft,
        actor=actor,
        trace_id="trace-test",
        key=key,
        expected_revision=revision,
        field_id=field_id,
        payload=payload,
    )


def test_explicit_manual_add_edit_replay_and_audit(setup):
    service, factory, draft = setup
    first = write(service, draft, KEY_A, 0, field())
    assert first["revision"] == 1 and first["replayed"] is False
    field_id = first["field_id"]
    listed = service.fields(draft_id=draft, actor="owner")
    assert listed["revision"] == 1
    assert listed["fields"] == [
        {
            "field_id": field_id,
            "name": "Particle size",
            "value": None,
            "unit": None,
            "bbox": {"x": 0.0, "y": 0.0, "width": 2.0, "height": 1.0},
            "source": "manual",
        }
    ]
    # No OCR text, confidence, numeric interpretation, or quality conclusion invented.
    assert "confidence" not in json.dumps(listed) and "ocr" not in json.dumps(listed)
    second = write(service, draft, KEY_B, 1, field("Density", "0", "g/cm3"))
    edit = write(service, draft, KEY_C, 2, field("Particle size", "<0.05", "μm"), field_id)
    assert edit["revision"] == 3 and second["revision"] == 2
    replay = write(service, draft, KEY_A, 0, field())
    assert replay == {
        "field_id": field_id,
        "revision": 1,
        "current_revision": 3,
        "replayed": True,
        "execution_eligible": False,
    }
    with pytest.raises(ManualScanError, match="MANUAL_KEY_CONFLICT"):
        write(service, draft, KEY_A, 0, field(value="999"))
    with pytest.raises(ManualScanError, match="MANUAL_REVISION_CONFLICT"):
        write(service, draft, "new-operation-0004", 0, field())
    assert service.fields(draft_id=draft, actor="owner")["revision"] == 3
    assert service.read(draft_id=draft, actor="owner")[0]["revision"] == 3
    with factory() as session:
        audits = list(session.scalars(select(ManualScanAudit).order_by(ManualScanAudit.revision)))
        assert [a.action for a in audits] == ["create", "add_field", "add_field", "edit_field"]
        assert all(a.actor == "owner" and a.trace_id and a.edited_by_human for a in audits)
        assert json.loads(audits[1].before) is None
        assert json.loads(audits[3].before)["value"] is None
        assert json.loads(audits[3].after)["field"]["value"] == "<0.05"


@pytest.mark.parametrize(
    "bbox",
    [
        {"x": -1, "y": 0, "width": 1, "height": 1},
        {"x": 0, "y": 0, "width": 0, "height": 1},
        {"x": 2, "y": 0, "width": 2, "height": 1},
        {"x": 0, "y": 1, "width": 1, "height": 2},
        {"x": True, "y": 0, "width": 1, "height": 1},
        {"x": 0, "y": 0, "width": math.nan, "height": 1},
        {"x": 10**400, "y": 0, "width": 1, "height": 1},
        {"x": 0, "y": 0, "width": 1},
    ],
)
def test_invalid_box_does_not_create_audit_or_field(setup, bbox):
    service, factory, draft = setup
    payload = {**field(), "bbox": bbox}
    with pytest.raises(ManualScanError, match="MANUAL_BBOX_INVALID"):
        write(service, draft, KEY_A, 0, payload)
    assert service.fields(draft_id=draft, actor="owner") == {"revision": 0, "fields": []}
    with factory() as session:
        assert session.scalars(select(ManualScanField)).all() == []
        assert len(session.scalars(select(ManualScanAudit)).all()) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {**field(), "name": ""},
        {**field(), "unit": " "},
        {**field(), "value": ""},
        {**field(), "confidence": 1},
        {**field(), "name": None},
    ],
)
def test_no_inferred_or_extra_fields(setup, payload):
    service, _, draft = setup
    with pytest.raises(ManualScanError, match="MANUAL_FIELD_INVALID"):
        write(service, draft, KEY_A, 0, payload)


def test_concurrent_expected_revision_has_one_winner(setup):
    service, factory, draft = setup
    barrier = Barrier(2, timeout=5)

    def compete(key):
        barrier.wait()
        try:
            return write(service, draft, key, 0, field(name=key))
        except ManualScanError as exc:
            assert exc.code == "MANUAL_REVISION_CONFLICT"
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        result = list(executor.map(compete, (KEY_A, KEY_B)))
    assert sum(r is not None for r in result) == 1
    with factory() as session:
        assert len(session.scalars(select(ManualScanField)).all()) == 1
        assert len(session.scalars(select(ManualScanAudit)).all()) == 2


def test_audit_failure_rolls_back_field_and_revision(setup, monkeypatch):
    service, factory, draft = setup
    original = ManualScanAudit.__init__
    monkeypatch.setattr(
        ManualScanAudit,
        "__init__",
        lambda *a, **k: (_ for _ in ()).throw(IntegrityError("fixture", {}, Exception("failure"))),
    )
    with pytest.raises(ManualScanError):
        write(service, draft, KEY_A, 0, field())
    monkeypatch.setattr(ManualScanAudit, "__init__", original)
    assert service.fields(draft_id=draft, actor="owner") == {"revision": 0, "fields": []}
    assert write(service, draft, KEY_A, 0, field())["revision"] == 1
    with factory() as session:
        assert len(session.scalars(select(ManualScanAudit)).all()) == 2


def test_corrupt_field_or_audit_blocks_read_and_write(setup):
    service, factory, draft = setup
    receipt = write(service, draft, KEY_A, 0, field())
    with factory.begin() as session:
        row = session.get(ManualScanField, receipt["field_id"])
        row.value = "altered without audit"
    with pytest.raises(ManualScanError, match="MANUAL_AUDIT_CORRUPT"):
        service.fields(draft_id=draft, actor="owner")
    with pytest.raises(ManualScanError, match="MANUAL_AUDIT_CORRUPT"):
        write(service, draft, KEY_B, 1, field())


def test_http_permissions_csrf_no_store_and_isolation(app_settings, demo_db_path):
    demo_db_path.chmod(0o600)
    demo_db_path.parent.chmod(0o700)
    with authenticated_client(app_settings) as owner:
        draft = owner.post(
            BASE, content=png(), headers={"Content-Type": "image/png", "Idempotency-Key": KEY}
        ).json()["draft_id"]
        path = f"{BASE}/{draft}/fields"
        body = {"expected_revision": 0, **field()}
        added = owner.post(path, json=body, headers={"Idempotency-Key": KEY_A})
        assert added.status_code == 200 and added.headers["cache-control"] == "no-store"
        receipt = added.json()
        assert owner.get(path).json()["fields"][0]["field_id"] == receipt["field_id"]
        edit = owner.put(
            path + "/" + receipt["field_id"],
            json={"expected_revision": 1, **field(value="1.20", unit="mm")},
            headers={"Idempotency-Key": KEY_B},
        )
        assert edit.status_code == 200 and edit.json()["revision"] == 2
        assert owner.get(f"/api/v1/batches/{draft}/review").status_code == 404
        assert owner.post(f"/api/v1/batches/{draft}/review/wps-plans", json={}).status_code == 404
        owner.headers.pop("X-CSRF-Token")
        assert owner.post(path, json=body, headers={"Idempotency-Key": KEY_C}).status_code == 403
    with authenticated_client(app_settings, user_id="other") as other:
        assert other.get(path).status_code == 404
        assert other.post(path, json=body, headers={"Idempotency-Key": KEY_C}).status_code == 404
        assert (
            other.put(
                path + "/" + receipt["field_id"], json=body, headers={"Idempotency-Key": KEY_C}
            ).status_code
            == 404
        )


def test_missing_values_remain_null_and_changed_key_cannot_replay_a_different_operation(setup):
    service, _, draft = setup
    first = write(service, draft, KEY_A, 0, field())
    updated = write(service, draft, KEY_B, 1, field(value="0", unit=None), first["field_id"])
    assert updated["revision"] == 2
    actual = service.fields(draft_id=draft, actor="owner")["fields"][0]
    assert actual["value"] == "0" and actual["unit"] is None
    again = write(service, draft, KEY_C, 2, field(value=None, unit=None), first["field_id"])
    assert again["revision"] == 3
    assert service.fields(draft_id=draft, actor="owner")["fields"][0]["value"] is None
    with pytest.raises(ManualScanError, match="MANUAL_KEY_CONFLICT"):
        write(service, draft, KEY_A, 0, field(), first["field_id"])


def test_invalid_json_and_duplicate_keys_return_no_store(app_settings, demo_db_path):
    demo_db_path.chmod(0o600)
    demo_db_path.parent.chmod(0o700)
    with authenticated_client(app_settings) as client:
        draft = client.post(
            BASE, content=png(), headers={"Content-Type": "image/png", "Idempotency-Key": KEY}
        ).json()["draft_id"]
        path = f"{BASE}/{draft}/fields"
        for body in (
            b'{"expected_revision":0,"expected_revision":0}',
            b'{"expected_revision":NaN}',
            b"not json",
        ):
            response = client.post(
                path,
                content=body,
                headers={"Content-Type": "application/json", "Idempotency-Key": KEY_A},
            )
            assert response.status_code == 400 and response.headers["cache-control"] == "no-store"
        assert client.get(path).json() == {"revision": 0, "fields": []}


def test_field_evidence_prevents_migration_downgrade(tmp_path):
    from sqlalchemy import create_engine, text

    from tests.contract.test_resource_ownership_migration import alembic, ok

    db = tmp_path / "fields.sqlite"
    ok(db, "upgrade", "head")
    engine = create_engine(f"sqlite:///{db}")
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO manual_scan_draft VALUES "
                    "('draft','owner','key','hash',3,2,X'01',1,'2026-01-01')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO manual_scan_field VALUES "
                    "('field','draft','name',NULL,NULL,0,0,1,1)"
                )
            )
        result = alembic(db, "downgrade", "d2b8c9e44110")
        assert result.returncode != 0 and "MANUAL_FIELD_DOWNGRADE_HAS_EVIDENCE" in result.stderr
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT count(*) FROM manual_scan_field")) == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("method", ["read", "fields"])
def test_concurrent_write_during_multiselect_read_uses_one_snapshot(setup, method):
    from sqlalchemy import event

    service, factory, draft = setup
    engine = factory.kw["bind"]
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    triggered = []

    def write_after_draft_read(conn, cursor, statement, parameters, context, executemany):
        if "FROM manual_scan_audit" in statement and not triggered:
            triggered.append(True)
            # WAL permits the new field to commit while the earlier reader is active.
            with ThreadPoolExecutor(max_workers=1) as pool:
                result = pool.submit(write, service, draft, KEY_A, 0, field()).result(timeout=5)
            assert result["revision"] == 1

    event.listen(engine, "before_cursor_execute", write_after_draft_read)
    try:
        result = getattr(service, method)(draft_id=draft, actor="owner")
    finally:
        event.remove(engine, "before_cursor_execute", write_after_draft_read)
    view = result[0] if method == "read" else result
    assert triggered and view["revision"] == 0
    if method == "fields":
        assert view["fields"] == []
    assert service.fields(draft_id=draft, actor="owner")["revision"] == 1


def test_deep_json_is_rejected_without_exception_or_echo(app_settings, demo_db_path):
    demo_db_path.chmod(0o600)
    demo_db_path.parent.chmod(0o700)
    with authenticated_client(app_settings) as client:
        created = client.post(
            BASE, content=png(), headers={"Idempotency-Key": KEY, "Content-Type": "image/png"}
        )
        draft = created.json()["draft_id"]
        nested = "[" * 1200 + '"private-sentinel"' + "]" * 1200
        response = client.post(
            f"{BASE}/{draft}/fields",
            content=nested,
            headers={"Idempotency-Key": KEY_A, "Content-Type": "application/json"},
        )
        assert response.status_code == 400
        assert response.json()["code"] == "MANUAL_FIELD_INVALID"
        assert response.headers["cache-control"] == "no-store"
        assert "private-sentinel" not in response.text


def test_create_replay_reserves_snapshot_before_lookup(setup):
    from sqlalchemy import event

    service, factory, draft = setup
    engine = factory.kw["bind"]
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        repeated = service.create(actor="owner", trace_id="retry", key=KEY, data=png())
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert repeated["draft_id"] == draft
    reservation = next(i for i, sql in enumerate(statements) if sql == "BEGIN IMMEDIATE")
    lookup = next(i for i, sql in enumerate(statements) if "FROM manual_scan_draft" in sql)
    assert reservation < lookup


def test_create_integrity_error_fallback_uses_consistent_snapshot(setup):
    from sqlalchemy import event

    service, factory, draft = setup
    engine = factory.kw["bind"]
    statements = []
    injected = []

    def fail_first_lookup(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
        if "FROM manual_scan_draft" in statement and not injected:
            injected.append(True)
            raise IntegrityError("synthetic", {}, Exception("synthetic conflict"))

    event.listen(engine, "before_cursor_execute", fail_first_lookup)
    try:
        repeated = service.create(actor="owner", trace_id="retry", key=KEY, data=png())
    finally:
        event.remove(engine, "before_cursor_execute", fail_first_lookup)
    assert repeated["draft_id"] == draft
    assert "BEGIN" in statements
    second_lookup = [i for i, sql in enumerate(statements) if "FROM manual_scan_draft" in sql][1]
    assert statements.index("BEGIN") < second_lookup
