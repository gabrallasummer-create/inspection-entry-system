"""M1 in-process HTTP smoke only, NOT the future scan-to-WPS workflow."""

from conftest import TEST_LOGIN_ORIGIN, login_test_client, make_test_login_service
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.api.main import create_app
from tests.contract.test_resource_ownership_migration import ok
from tests.unit import test_judgment_replay_diff as diff_fixture

BASE_URL = "http://127.0.0.1:8000"
LOOPBACK_CLIENT = ("127.0.0.1", 55999)

# M1 probes and the subsequently reviewed API surface, including confirmation POSTs.
# Keep an exact set so an unreviewed route still fails this test on purpose.
EXPECTED_PATHS = {
    "/auth/wps/start",
    "/auth/wps/callback",
    "/auth/wps/me",
    "/auth/wps/logout",
    "/api/v1/audit-logs",
    "/api/v1/auth/role",
    "/api/v1/batches/{batch_id}/judgments",
    "/api/v1/batches",
    "/api/v1/batches/{batch_id}/judgments/diff",
    "/api/v1/batches/{batch_id}/judgments/runs",
    "/api/v1/batches/{batch_id}/judgments/alert-preview",
    "/api/v1/batches/{batch_id}/judgments/runs/{run_id}",
    "/api/v1/batches/{batch_id}/judgment-runs/{run_id}/confirmations",
    "/api/v1/batches/{batch_id}/judgment-runs/{run_id}/confirmations/{confirmation_id}/revocations",
    "/api/v1/batches/{batch_id}/review",
    "/api/v1/batches/{batch_id}/review/models",
    "/api/v1/batches/{batch_id}/review/model-candidates",
    "/api/v1/batches/{batch_id}/review/standards",
    "/api/v1/batches/{batch_id}/review/standards/{draft_id}/publish",
    "/api/v1/batches/{batch_id}/review/standards/catalog",
    "/api/v1/batches/{batch_id}/review/standards/versions/{spec_version}/end",
    "/api/v1/batches/{batch_id}/review/fields/{field_id}",
    "/api/v1/batches/{batch_id}/review/identity",
    "/api/v1/batches/{batch_id}/review/confirmations",
    "/api/v1/batches/{batch_id}/review/judgments",
    "/api/v1/batches/{batch_id}/review/wps-preview",
    "/api/v1/batches/{batch_id}/review/wps-plans",
    "/api/v1/batches/{batch_id}/review/wps-plans/current",
    "/api/v1/batches/{batch_id}/review/mock-writes",
    "/api/v1/batches/{batch_id}/review/mock-comparisons",
    "/api/v1/batches/{batch_id}/review/mock-decisions",
    "/healthz",
    "/readyz",
    "/api/v1/uploads",
    "/api/v1/excel-autofill/inspect",
    "/api/v1/batches/{batch_id}/extracted-rows",
    "/api/v1/batches/{batch_id}/excel-autofill",
    "/api/v1/manual-scans",
    "/api/v1/manual-scans/{draft_id}",
    "/api/v1/manual-scans/{draft_id}/image",
    "/api/v1/manual-scans/{draft_id}/fields",
    "/api/v1/manual-scans/{draft_id}/review-candidate",
    "/api/v1/manual-scans/{draft_id}/review-confirmations",
    "/api/v1/manual-scans/{draft_id}/review-confirmations/{confirmation_id}",
    "/api/v1/manual-scans/{draft_id}/review-confirmations/{confirmation_id}/wps-preview",
    "/api/v1/manual-scans/{draft_id}/review-catalog",
    "/api/v1/manual-scans/{draft_id}/fields/{field_id}",
    "/api/v1/detection-results",
    "/api/v1/detection-results/failure-ranking",
    "/api/v1/detection-results/capability",
    "/api/v1/detection-results/spc",
    "/api/v1/detection-results/over-limit",
    "/api/v1/detection-results/models",
    "/api/v1/synthetic-pages",
    "/api/v1/synthetic-pages/{key}/bytes",
    "/api/v1/batches/{batch_id}",
    "/api/v1/batches/{batch_id}/documents",
    "/api/v1/batches/{batch_id}/pages",
    "/api/v1/batches/{batch_id}/pages/{page_no}/fields",
    "/api/v1/batches/{batch_id}/pages/{page_no}/orig",
    "/api/v1/batches/{batch_id}/pages/{page_no}/derived",
}


def test_public_skeleton_contract(app_settings, tmp_path):
    db = tmp_path / "migrated-e2e.db"
    ok(db, "upgrade", "head")
    settings = app_settings.model_copy(update={"db_url": SecretStr(f"sqlite:///{db}")})
    app = create_app(settings, login_service=make_test_login_service("fixture-user"))
    with TestClient(app, base_url=TEST_LOGIN_ORIGIN, client=LOOPBACK_CLIENT) as client:
        role_path = "/api/v1/auth/role"
        assert client.get(role_path).status_code == 401
        login_test_client(client)
        role = client.get(role_path)
        assert role.status_code == 200
        assert role.headers["cache-control"] == "no-store"
        assert role.json()["role"] == "operator"
        assert client.get("/healthz").json()["milestone"] == "M1"
        assert client.get("/readyz").json()["status"] == "ready"
        engine = create_engine(f"sqlite:///{db}")
        factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
        batch = diff_fixture._batch_row()
        batch.owner_user_id = "fixture-user"
        diff_fixture._insert(factory, batch)
        input_snapshot = diff_fixture._default_input()
        context_snapshot = diff_fixture._default_context()
        for run_id in ("smoke-left", "smoke-right"):
            diff_fixture._write_run(
                factory,
                run_id=run_id,
                records=(),
                input_text=input_snapshot,
                context_text=context_snapshot,
                is_current=run_id == "smoke-right",
            )
        engine.dispose()
        schema = client.get("/openapi.json").json()
        assert set(schema["paths"]) == EXPECTED_PATHS
        batch_list = client.get("/api/v1/batches")
        assert batch_list.status_code == 200
        assert [item["batch_id"] for item in batch_list.json()["items"]] == [diff_fixture.BATCH]
        assert batch_list.headers["cache-control"] == "no-store"
        diff = client.get(
            f"/api/v1/batches/{diff_fixture.BATCH}/judgments/diff",
            params={"left_run_id": "smoke-left", "right_run_id": "smoke-right"},
        )
        assert diff.status_code == 200
        assert diff.json()["batch_id"] == diff_fixture.BATCH
        assert diff.json()["from_run_id"] == "smoke-left"
        assert diff.json()["to_run_id"] == "smoke-right"
        assert diff.json()["records"] == []
        assert diff.headers["cache-control"] == "no-store"
        assert set(schema["paths"]["/api/v1/audit-logs"]) == {"get"}
        assert set(schema["paths"][role_path]) == {"get"}
        audit = client.get("/api/v1/audit-logs", params={"event_type": "login"})
        assert audit.status_code == 200
        assert audit.headers["cache-control"] == "no-store"
        assert [item["after"] for item in audit.json()["items"]] == [{"action": "signed_in"}]
        for path in (
            "/api/v1/batches/{batch_id}/review/wps-preview",
            "/api/v1/batches/{batch_id}/review/wps-plans",
            "/api/v1/batches/{batch_id}/judgment-runs/{run_id}/confirmations",
            "/api/v1/batches/{batch_id}/judgment-runs/{run_id}/confirmations/{confirmation_id}/revocations",
        ):
            assert set(schema["paths"][path]) == {"post"}
        assert set(schema["paths"]["/api/v1/batches/{batch_id}/review/wps-plans/current"]) == {
            "get"
        }
        assert set(schema["paths"]["/api/v1/detection-results"]) == {"get"}
        result = client.get(
            "/api/v1/detection-results",
            params={"question": "2026-09-10 至 2026-09-10 的全部检测记录"},
        )
        assert result.status_code == 200
        assert result.json() == {
            "records": [],
            "has_next": False,
            "summary": {"total": 0, "passed": 0, "failed": 0, "not_judged": 0},
        }
        ranking = client.get(
            "/api/v1/detection-results/failure-ranking",
            params={"question": "2026-09-10 至 2026-09-10 的全部检测记录"},
        )
        assert ranking.status_code == 200
        assert ranking.json() == {"items": [], "unmapped_failures": 0}
        models = client.get(
            "/api/v1/detection-results/models",
            params={"question": "2026-09-10 至 2026-09-10 的全部检测记录"},
        )
        assert models.status_code == 200
        assert models.json() == []
        capability = client.get(
            "/api/v1/detection-results/capability",
            params={
                "question": "2026-09-10 至 2026-09-10 的全部检测记录",
                "model_code": "SYN-001",
            },
        )
        assert capability.status_code == 200
        assert capability.json() == {"series": [], "excluded_items": 0}
        spc_path = "/api/v1/detection-results/spc"
        assert set(schema["paths"][spc_path]) == {"get"}
        spc = client.get(
            spc_path,
            params={
                "question": "2026-09-10 至 2026-09-10 的全部检测记录",
                "model_code": "SYN-001",
                "center_line": "0",
                "sigma": "1",
            },
        )
        assert spc.status_code == 200
        assert spc.headers["cache-control"] == "no-store"
        assert spc.json()["series"] == []
        assert spc.json()["baseline_source"] == "caller_explicit"
        # The M1-era route name is still absent: uploads live under /api/v1 now.
        assert client.post("/api/uploads").status_code == 404
