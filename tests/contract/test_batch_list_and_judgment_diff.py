"""Contracts for read-only recent batches and stored judgment comparisons."""

from datetime import UTC, datetime

from conftest import (
    TEST_BROWSER_ORIGIN,
    TEST_LOGIN_ORIGIN,
    login_test_client,
    make_test_login_service,
)
from fastapi.testclient import TestClient
from sqlalchemy import select

from src.api.main import create_app
from src.application.roles import Role
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.db.judgment_tables import JudgmentRun
from tests.unit import test_judgment_replay_diff as diff_fixture


def _client(settings, *, user="fixture-user", role=None):
    mapping = None
    if role is not None:
        mapping = type("Mapping", (), {"lookup": lambda self, **kwargs: role})()
    app = create_app(
        settings,
        login_service=make_test_login_service(user, browser_origin=TEST_BROWSER_ORIGIN),
        role_mapping=mapping,
    )
    client = TestClient(app, base_url=TEST_LOGIN_ORIGIN, client=("127.0.0.1", 55999))
    return client.__enter__()


def _seed(factory, *, batch_id, owner, created):
    with factory() as session:
        session.add(
            ScanBatch(
                id=batch_id,
                owner_user_id=owner,
                uploaded_by=owner or "legacy",
                source="upload",
                file_name="synthetic.png",
                file_digest=batch_id,
                ingest_identity=batch_id,
                digest_protocol="page-bundle-v1",
                trace_id=f"trace-{batch_id}",
                attempt_token=batch_id,
                created_at=created,
                updated_at=created,
            )
        )
        session.commit()


def test_batch_list_scope_order_limit_and_unauthenticated(app_settings, demo_factory):
    client = _client(app_settings)
    try:
        assert client.get("/api/v1/batches").status_code == 401
        login_test_client(client)
        _seed(
            demo_factory,
            batch_id="mine",
            owner="fixture-user",
            created=datetime(2026, 1, 1, tzinfo=UTC),
        )
        _seed(
            demo_factory,
            batch_id="other",
            owner="other-user",
            created=datetime(2026, 1, 2, tzinfo=UTC),
        )
        _seed(
            demo_factory,
            batch_id="legacy",
            owner=None,
            created=datetime(2026, 1, 3, tzinfo=UTC),
        )
        response = client.get("/api/v1/batches")
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert [x["batch_id"] for x in response.json()["items"]] == ["mine"]
    finally:
        client.close()
    for role in (Role.REVIEWER.value, Role.ADMIN.value, Role.VIEWER.value):
        client = _client(app_settings, role=role)
        try:
            login_test_client(client)
            response = client.get("/api/v1/batches?limit=1")
            assert response.status_code == 200
            assert [x["batch_id"] for x in response.json()["items"]] == ["other"]
        finally:
            client.close()


def test_judgment_diff_missing_run_is_404_and_read_only(app_settings, demo_factory):
    client = _client(app_settings)
    before = None
    try:
        login_test_client(client)
        _seed(demo_factory, batch_id="owned", owner="fixture-user", created=datetime.now(UTC))
        with demo_factory() as session:
            before = session.execute(select(JudgmentRun.id)).all()
        response = client.get(
            "/api/v1/batches/owned/judgments/diff",
            params={
                "left_run_id": "missing-left",
                "right_run_id": "missing-right",
            },
        )
        assert response.status_code == 404 and response.json()["code"] == "RUN_NOT_FOUND"
        with demo_factory() as session:
            assert session.execute(select(JudgmentRun.id)).all() == before
        denied = client.get(
            "/api/v1/batches/not-owned/judgments/diff",
            params={
                "left_run_id": "a",
                "right_run_id": "b",
            },
        )
        assert denied.status_code == 404
    finally:
        client.close()


def test_judgment_diff_returns_saved_comparison_without_mutations(app_settings, demo_factory):
    batch = diff_fixture._batch_row()
    batch.owner_user_id = "fixture-user"
    diff_fixture._insert(demo_factory, batch)
    input_snapshot = diff_fixture._default_input()
    context_snapshot = diff_fixture._default_context()
    diff_fixture._write_run(
        demo_factory,
        run_id="api-left",
        records=(("record-1", (diff_fixture._item_view(),)),),
        input_text=input_snapshot,
        context_text=context_snapshot,
    )
    diff_fixture._write_run(
        demo_factory,
        run_id="api-right",
        records=(("record-1", (diff_fixture._item_view(status="fail", reason="超限"),)),),
        input_text=diff_fixture._default_input(readings=(diff_fixture._reading(value="0.02"),)),
        context_text=context_snapshot,
        is_current=True,
        record_extras={"record-1": {"quality_status": "fail", "reason": "超限"}},
    )
    with demo_factory() as session:
        before_runs = session.execute(select(JudgmentRun.id, JudgmentRun.is_current)).all()
    client = _client(app_settings)
    try:
        login_test_client(client)
        response = client.get(
            f"/api/v1/batches/{diff_fixture.BATCH}/judgments/diff",
            params={"left_run_id": "api-left", "right_run_id": "api-right"},
        )
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        body = response.json()
        assert body["batch_id"] == diff_fixture.BATCH
        assert body["from_run_id"] == "api-left" and body["to_run_id"] == "api-right"
        assert body["records"][0]["before_quality_status"] == "pass"
        assert body["records"][0]["after_quality_status"] == "fail"
        assert body["records"][0]["before_reason"] == ""
        assert body["records"][0]["after_reason"] == "超限"
        assert body["counts"][2] == 1
    finally:
        client.close()
    with demo_factory() as session:
        assert session.execute(select(JudgmentRun.id, JudgmentRun.is_current)).all() == before_runs
