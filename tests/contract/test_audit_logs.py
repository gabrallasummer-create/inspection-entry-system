"""Migration-backed append-only audit and authenticated business events."""

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from conftest import (
    TEST_BROWSER_ORIGIN,
    TEST_LOGIN_ORIGIN,
    authenticated_client,
    make_test_login_service,
)
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from src.adapters.wps.sync_log import create_wps_sync_tables
from src.api.main import create_app
from src.api.wps_login import BINDING_COOKIE, SESSION_COOKIE
from src.application.audit_service import AuditEvent, AuditService
from src.application.judgment_alert_simulation import AlertSimulationService
from src.application.wps_login import COMPANY_ID
from src.infrastructure.db.audit_tables import AuditLog
from src.infrastructure.db.extraction_tables import ScanBatch
from tests.contract.test_judgment_access_api import (
    FIELD_NAME,
    ITEM_CODE,
    _seed_batch,
    _seed_spec_item,
    _seed_spec_version,
)
from tests.contract.test_m3b1_ingest_identity import _alembic
from tests.contract.test_review_http import BASE, seed
from tests.contract.test_review_standards import proposal

PATH = "/api/v1/audit-logs"
OLD_HEAD = "f4e1a9b2c7d0"
SHEET = "示例DEMO-A-500"
FIELD = "review-page-1-field-0"


def _migrate(db, *args):
    result = _alembic(db, *args)
    assert result.returncode == 0, result.stdout + result.stderr


def test_upgrade_existing_head_and_database_rejects_mutations(tmp_path):
    db = tmp_path / "audit.sqlite"
    _migrate(db, "upgrade", OLD_HEAD)
    engine = create_engine(f"sqlite:///{db}")
    factory = sessionmaker(engine)
    try:
        seed(factory, tmp_path / "storage", SHEET)
        _migrate(db, "upgrade", "head")
        _migrate(db, "check")
        with factory() as session:
            assert session.get(ScanBatch, "review").owner_user_id == "fixture-user"
        AuditService(factory).identity_event(COMPANY_ID, "fixture-user", "signed_in")
        for statement, message in (
            ("UPDATE audit_log SET actor = 'changed'", "append-only"),
            ("DELETE FROM audit_log", "append-only"),
            ("INSERT OR REPLACE INTO audit_log SELECT * FROM audit_log", "append-only"),
            (
                "INSERT INTO audit_log SELECT 'unknown-event', 'other', company_id, actor, "
                "owner_user_id, batch_id, resource_type, resource_id, before, after, trace_id, "
                "created_at FROM audit_log",
                "ck_audit_log_event_type",
            ),
        ):
            with pytest.raises(IntegrityError, match=message), engine.begin() as connection:
                connection.execute(text(statement))
        with factory() as session:
            fact = session.scalars(select(AuditLog)).one()
            assert fact.actor == "fixture-user" and fact.after == {"action": "signed_in"}
    finally:
        engine.dispose()


def test_protected_query_validation_pagination_and_ownership(app_settings, demo_factory, tmp_path):
    seed(demo_factory, tmp_path / "storage", SHEET)
    AuditService(demo_factory).identity_event("different-company", "fixture-user", "signed_in")
    AuditService(demo_factory).identity_event(COMPANY_ID, "different-user", "signed_out")
    with demo_factory.begin() as session:
        AuditService.append(
            session,
            event=AuditEvent.ALERT_PUSH,
            batch=session.get(ScanBatch, "review"),
            resource_type="batch",
            resource_id="review",
            after={"status": "delivered"},
        )

    app = create_app(app_settings, login_service=make_test_login_service())
    with TestClient(app, base_url=TEST_LOGIN_ORIGIN, client=("127.0.0.1", 55999)) as anonymous:
        denied = anonymous.get(PATH)
        assert denied.status_code == 401
        assert denied.headers["cache-control"] == "no-store"

    with authenticated_client(app_settings) as client:
        response = client.get(PATH, params={"page_size": 1})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        first = response.json()["items"][0]
        second = client.get(PATH, params={"page": 2, "page_size": 1}).json()["items"][0]
        assert [first["event_type"], second["event_type"]] == ["login", "alert_push"]
        assert second["actor"] == "system"
        assert client.get(PATH, params={"page": 3, "page_size": 1}).json()["items"] == []
        assert client.get(
            PATH, params={"event_type": "alert_push", "resource_id": "review"}
        ).json()["items"] == [second]
        cutoff = datetime.fromisoformat(first["created_at"])
        offset = cutoff.astimezone(timezone(timedelta(hours=8)))
        assert client.get(PATH, params={"from_time": offset.isoformat()}).json()["items"] == [first]
        assert client.get(PATH, params={"to_time": cutoff.isoformat()}).json()["items"] == [second]
        for params in (
            {"company_id": "different-company"},
            {"actor": "different-user"},
            {"event_type": "other"},
            {"from_time": "2026-01-01T00:00:00"},
            {"page_size": 101},
        ):
            rejected = client.get(PATH, params=params)
            assert rejected.status_code == 400, rejected.text
            assert rejected.headers["cache-control"] == "no-store"
        reversed_range = client.get(
            PATH, params={"from_time": cutoff.isoformat(), "to_time": cutoff.isoformat()}
        )
        assert reversed_range.status_code == 422
        assert reversed_range.headers["cache-control"] == "no-store"
        overflow = client.get(PATH, params={"from_time": "9999-12-31T23:59:59-08:00"})
        assert overflow.status_code == 422
        for method in ("POST", "PUT", "DELETE"):
            assert client.request(method, PATH).status_code == 405

        with demo_factory.begin() as session:
            session.get(ScanBatch, "review").owner_user_id = "different-user"
        assert client.get(PATH).json()["items"] == [first]
    with authenticated_client(app_settings, user_id="different-user") as client:
        assert client.get(PATH, params={"resource_id": "review"}).json()["items"] == []


def test_login_audit_contains_identity_and_action_without_credentials(app_settings, demo_factory):
    service = make_test_login_service(browser_origin=TEST_BROWSER_ORIGIN)
    app = create_app(app_settings, login_service=service)
    with TestClient(app, base_url=TEST_LOGIN_ORIGIN, client=("127.0.0.1", 55999)) as client:
        start = client.get("/auth/wps/start", follow_redirects=False)
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        binding = client.cookies[BINDING_COOKIE]
        code = "fixture-private-oauth-code"
        callback = client.get(
            "/auth/wps/callback", params={"state": state, "code": code}, follow_redirects=False
        )
        assert callback.status_code == 303, callback.text
        sid = client.cookies[SESSION_COOKIE]
        csrf = client.get("/auth/wps/me").json()["csrf_token"]
        headers = {"Origin": TEST_BROWSER_ORIGIN, "X-CSRF-Token": csrf}
        invalid = client.post("/auth/wps/logout", headers={**headers, "X-CSRF-Token": "wrong"})
        assert invalid.status_code == 403
        audit = client.get(PATH)
        assert audit.json()["items"][0]["trace_id"] == callback.headers["x-trace-id"]
        assert len(audit.json()["items"]) == 1
        logout = client.post("/auth/wps/logout", headers=headers)
        assert logout.status_code == 204
        assert client.get(PATH).status_code == 401

    with demo_factory() as session:
        rows = session.scalars(select(AuditLog).order_by(AuditLog.created_at)).all()
        assert [row.after for row in rows] == [{"action": "signed_in"}, {"action": "signed_out"}]
        assert all(
            row.before == {} and row.actor == row.resource_id == "fixture-user" for row in rows
        )
        assert rows[1].trace_id == logout.headers["x-trace-id"]
        stored = session.execute(text("SELECT * FROM audit_log")).all()
        for marker in (
            state,
            binding,
            code,
            sid,
            csrf,
            SESSION_COOKIE,
            "access_token",
            "refresh_token",
        ):
            assert marker not in str(stored)
            assert marker not in audit.text


def test_model_field_judgment_and_write_audit_through_workbench(
    app_settings, demo_factory, tmp_path
):
    seed(demo_factory, tmp_path / "storage", SHEET)
    create_wps_sync_tables(demo_factory.kw["bind"])
    with authenticated_client(app_settings) as client:
        draft = client.post(BASE + "/standards", json=proposal()).json()
        published = client.post(
            BASE + f"/standards/{draft['draft_id']}/publish", json={"expected_revision": 1}
        )
        assert published.status_code == 200, published.text
        identity_request = {
            "expected_revision": 2,
            "model_id": "explicit-model",
            "target_sheet": SHEET,
            "detection_date": "2026-01-15",
            "batch_no": "fixture-private-batch-input",
            "package_no": "synthetic-package",
        }
        identity = client.post(BASE + "/identity", json=identity_request)
        assert identity.status_code == 200, identity.text
        assert client.post(BASE + "/identity", json=identity_request).status_code == 409
        edited = client.post(
            BASE + "/fields/" + FIELD,
            json={"expected_revision": 3, "value": "24.8", "unit": "mm"},
        )
        assert edited.status_code == 200, edited.text
        subject = {"expected_revision": 4, "expected_digest": edited.json()["digest"]}
        judged = client.post(BASE + "/judgments", json=subject)
        assert judged.status_code == 200, judged.text
        reused = client.post(BASE + "/judgments", json=subject)
        assert reused.status_code == 200 and reused.json()["reused"]
        confirmed = client.post(BASE + "/confirmations", json={**subject, "acknowledged": True})
        assert confirmed.status_code == 200, confirmed.text
        write = client.post(
            BASE + "/mock-writes",
            json={"expected_revision": 5, "expected_digest": confirmed.json()["digest"]},
        )
        assert write.status_code == 200 and write.json()["readback_verified"], write.text
        response = client.get(PATH)
        assert "fixture-private-batch-input" not in response.text
        items = response.json()["items"]
        (model,) = [row for row in items if row["event_type"] == "model_confirm"]
        assert model["before"] == {"model_id": None, "revision": 2}
        assert model["after"] == {"model_id": "explicit-model", "revision": 3}
        assert model["trace_id"] == identity.headers["x-trace-id"]
        (edit,) = [row for row in items if row["event_type"] == "field_edit"]
        assert edit["resource_type"] == "field" and edit["resource_id"] == FIELD
        assert edit["before"]["normalized_value"] == "0.05"
        assert edit["after"]["normalized_value"] == "24.8"
        assert edit["after"]["edited_by_human"] is True
        assert edit["trace_id"] == edited.headers["x-trace-id"]
        runs = [row for row in items if row["event_type"] == "judgment_recalc"]
        assert [row["after"]["reused"] for row in runs] == [True, False]
        assert all(row["after"]["run_id"] == judged.json()["run_id"] for row in runs)
        assert all(row["actor"] == "fixture-user" for row in runs)
        writes = [row for row in items if row["event_type"] == "wps_writeback"]
        assert [row["after"]["status"] for row in writes] == ["CONFIRMED_WRITTEN", "started"]
        assert writes[0]["after"]["operation_key"] == write.json()["operation_key"]
        assert all(row["trace_id"] == write.headers["x-trace-id"] for row in writes)


@pytest.mark.parametrize("sink_fails", [False, True])
def test_alert_and_blocked_judgment_audit(app_settings, demo_factory, tmp_path, sink_fails):
    batch = "syn-audit-alert"
    _seed_batch(
        demo_factory,
        batch_id=batch,
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    with authenticated_client(app_settings) as client:
        endpoint = f"/api/v1/batches/{batch}/judgments"
        body = {"field_item_map": {FIELD_NAME: ITEM_CODE}}
        blocked = client.post(endpoint, json=body)
        assert blocked.status_code == 409, blocked.text
        _seed_spec_version(demo_factory)
        _seed_spec_item(demo_factory, is_ctq=True)
        assert client.post(endpoint, json=body).status_code == 200

        calls = []

        def mock_sink(candidate):
            calls.append(candidate)
            if sink_fails:
                raise RuntimeError("fixture-private-sink-detail")

        simulator = AlertSimulationService(demo_factory, tmp_path / "simulation.sqlite", mock_sink)
        delivered = simulator.run(batch)
        assert simulator.run(batch) == delivered
        assert len(calls) == 1
        response = client.get(PATH, params={"resource_id": batch})
        assert "fixture-private-sink-detail" not in response.text
        items = response.json()["items"]
        pushes = [row for row in items if row["event_type"] == "alert_push"]
        assert [row["after"]["status"] for row in pushes] == [
            "uncertain" if sink_fails else "delivered",
            "started",
        ]
        assert all(row["actor"] == "system" for row in pushes)
        assert all(row["after"]["alert_key"] == delivered.alert_key for row in pushes)
        assert pushes[0]["trace_id"] == pushes[1]["trace_id"]
        UUID(pushes[0]["trace_id"])
        decisions = [row for row in items if row["event_type"] == "judgment_recalc"]
        assert [row["after"]["status"] for row in decisions] == ["ok", "blocked"]
        assert decisions[1]["after"]["blocked_code"] == blocked.json()["code"]


def test_failed_identity_audit_denies_login_and_keeps_logout_revoked(app_settings, demo_factory):
    service = make_test_login_service(browser_origin=TEST_BROWSER_ORIGIN)
    app = create_app(app_settings, login_service=service)
    engine = demo_factory.kw["bind"]
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER fail_audit_insert BEFORE INSERT ON audit_log "
            "BEGIN SELECT RAISE(ABORT, 'fixture-audit-failure'); END"
        )

    with TestClient(app, base_url=TEST_LOGIN_ORIGIN, client=("127.0.0.1", 55999)) as client:
        start = client.get("/auth/wps/start", follow_redirects=False)
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        rejected = client.get(
            "/auth/wps/callback", params={"state": state, "code": "first"}, follow_redirects=False
        )
        assert rejected.status_code == 503
        assert rejected.headers["cache-control"] == "no-store"
        assert SESSION_COOKIE not in client.cookies
        assert client.get(PATH).status_code == 401

        with engine.begin() as connection:
            connection.exec_driver_sql("DROP TRIGGER fail_audit_insert")
        start = client.get("/auth/wps/start", follow_redirects=False)
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        login = client.get(
            "/auth/wps/callback", params={"state": state, "code": "second"}, follow_redirects=False
        )
        assert login.status_code == 303
        sid = client.cookies[SESSION_COOKIE]
        csrf = client.get("/auth/wps/me").json()["csrf_token"]
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TRIGGER fail_audit_insert BEFORE INSERT ON audit_log "
                "BEGIN SELECT RAISE(ABORT, 'fixture-audit-failure'); END"
            )
        logout = client.post(
            "/auth/wps/logout", headers={"Origin": TEST_BROWSER_ORIGIN, "X-CSRF-Token": csrf}
        )
        assert logout.status_code == 503 and logout.headers["cache-control"] == "no-store"
        assert client.get(PATH, headers={"Cookie": f"{SESSION_COOKIE}={sid}"}).status_code == 401
