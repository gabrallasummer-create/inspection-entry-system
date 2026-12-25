"""Role enforcement through real offline login, routing and persistence."""

import re
from contextlib import contextmanager

import pytest
from conftest import (
    TEST_BROWSER_ORIGIN,
    TEST_LOGIN_ORIGIN,
    login_test_client,
    make_test_login_service,
)
from fastapi.testclient import TestClient
from sqlalchemy import select

from src.api.main import create_app
from src.application.audit_service import AuditService
from src.application.roles import Role
from src.application.wps_login import COMPANY_ID
from src.infrastructure.db.review_tables import HumanReviewAudit
from src.infrastructure.wps_role_mapping import DirectoryRole, LocalWpsRoleMapping
from tests.contract.test_detection_queries import _DATE, _batch, _run
from tests.contract.test_evidence_query_api import page, seed_batch
from tests.contract.test_review_http import BASE, seed
from tests.contract.test_review_standards import proposal

USER = "fixture-user"
OTHER = "other-user"
SHEET = "示例DEMO-A-500"
AUDIT = "/api/v1/audit-logs"
ROLE = "/api/v1/auth/role"
QUESTION = "2026-09-10至2026-09-10的全部检测记录"


class DirectoryMapping:
    """Fixture for an injected trusted directory adapter."""

    def __init__(self, role: str | None):
        self.role = role
        self.lookups = []

    def lookup(self, *, company_id, user_id):
        self.lookups.append((company_id, user_id))
        return self.role


@contextmanager
def _client(settings, role=None, *, mapping=None):
    if role is not None:
        mapping = DirectoryMapping(role)
    app = create_app(
        settings,
        login_service=make_test_login_service(USER, browser_origin=TEST_BROWSER_ORIGIN),
        role_mapping=mapping,
    )
    with TestClient(app, base_url=TEST_LOGIN_ORIGIN, client=("127.0.0.1", 55999)) as client:
        yield login_test_client(client)


def _forbidden(response):
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "ROLE_FORBIDDEN"


@pytest.mark.parametrize(
    ("role", "can_write"),
    [(Role.OPERATOR, True), (Role.REVIEWER, True), (Role.ADMIN, False), (Role.VIEWER, False)],
)
def test_session_role_comes_from_authenticated_identity(app_settings, role, can_write):
    with _client(app_settings, role) as client:
        response = client.get(
            ROLE, headers={"X-Role": "owner", "X-User-Id": OTHER, "X-Company-Id": "another"}
        )
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {
            "role": role.value,
            "can_write": can_write,
            "user_id": USER,
            "company_id": COMPANY_ID,
        }


def test_session_role_requires_login(app_settings):
    app = create_app(app_settings, login_service=make_test_login_service(USER))
    with TestClient(app, base_url=TEST_LOGIN_ORIGIN, client=("127.0.0.1", 55999)) as client:
        response = client.get(ROLE, headers={"X-Role": "operator"})
    assert response.status_code == 401
    assert response.json()["code"] == "SESSION_REQUIRED"


@pytest.mark.parametrize("role", list(Role))
def test_each_role_reads_only_its_authorized_batch_and_result_scope(
    app_settings, demo_factory, role
):
    with demo_factory.begin() as session:
        for batch_id, owner in (("own", USER), ("other", OTHER), ("legacy", None)):
            _batch(session, batch_id, owner, _DATE)
            _run(session, batch_id, f"run-{batch_id}", [("P1", "pass", "confirmed")])
    with _client(app_settings, role) as client:
        client.headers.update({"X-Role": "admin", "X-Company-Id": "another-company"})
        for suffix in ("", "/pages", "/judgments", "/judgments/runs"):
            assert client.get(f"/api/v1/batches/own{suffix}").status_code == 200
            foreign = client.get(f"/api/v1/batches/other{suffix}")
            assert foreign.status_code == (200 if role is Role.ADMIN else 404), foreign.text
            assert client.get(f"/api/v1/batches/legacy{suffix}").status_code == 404
        response = client.get("/api/v1/detection-results", params={"question": QUESTION})
        assert response.status_code == 200, response.text
        expected = {"own", "other"} if role is Role.ADMIN else {"own"}
        assert {record["batch_id"] for record in response.json()["records"]} == expected
        assert response.json()["summary"]["total"] == len(expected)


@pytest.mark.parametrize("role", [Role.OPERATOR, Role.REVIEWER])
def test_writers_cannot_mutate_another_operators_batch(app_settings, demo_factory, tmp_path, role):
    seed(demo_factory, tmp_path / "storage", SHEET)
    with demo_factory.begin() as session:
        _batch(session, "other", OTHER, _DATE)
    with _client(app_settings, role) as client:
        assert client.get(BASE).status_code == 200
        foreign = "/api/v1/batches/other"
        assert client.get(f"{foreign}/review").status_code == 404
        for endpoint in (
            "/judgments",
            "/review/fields/foreign-field",
            "/review/models",
            "/review/standards",
            "/review/confirmations",
            "/review/mock-writes",
            "/judgment-runs/run-other/confirmations",
        ):
            response = client.post(foreign + endpoint, json={})
            assert response.status_code == 404, response.text
            assert response.json()["code"] == "BATCH_NOT_FOUND"


@pytest.mark.parametrize("role", [Role.ADMIN, Role.VIEWER])
def test_read_only_roles_reject_every_business_write_route(app_settings, demo_factory, role):
    with _client(app_settings, role) as client:
        client.headers.update({"X-Role": "operator"})
        paths = client.app.openapi()["paths"]
        tested = set()
        for path, operations in paths.items():
            if not path.startswith("/api/v1/"):
                continue
            for method in ("post", "put", "patch", "delete"):
                if method in operations:
                    endpoint = re.sub(r"\{[^}]+\}", "synthetic-id", path)
                    _forbidden(client.request(method, endpoint, json={}))
                    tested.add((method, path))
        assert ("post", "/api/v1/uploads") in tested
        assert ("post", "/api/v1/manual-scans") in tested
        assert ("post", "/api/v1/batches/{batch_id}/review/mock-writes") in tested
        # Logout remains an authentication action governed by its own Origin/CSRF check.
        assert client.post("/auth/wps/logout").status_code == 204
    with demo_factory() as session:
        assert session.scalars(select(HumanReviewAudit)).all() == []


@pytest.mark.parametrize("role", [Role.OPERATOR, Role.REVIEWER])
def test_writers_review_their_own_data_and_publish_standards(
    app_settings, demo_factory, tmp_path, role
):
    seed(demo_factory, tmp_path / "storage", SHEET)
    with _client(app_settings, role) as client:
        identity = client.post(
            BASE + "/identity",
            json={
                "expected_revision": 0,
                "model_id": "explicit-model",
                "target_sheet": SHEET,
                "detection_date": "2026-01-15",
                "production_date": "2026-01-13",
                "batch_no": "synthetic-batch",
                "package_no": "synthetic-package",
            },
        )
        assert identity.status_code == 200, identity.text
        edited = client.post(
            BASE + "/fields/review-page-1-field-0",
            json={"expected_revision": 1, "value": "0.125", "unit": "mm"},
        )
        assert edited.status_code == 200, edited.text
        confirmed = client.post(
            BASE + "/confirmations",
            json={
                "expected_revision": 2,
                "expected_digest": edited.json()["digest"],
                "acknowledged": True,
            },
        )
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["data_confirmed"] is True
        draft = client.post(
            BASE + "/standards", json={**proposal(revision=3), "effective_to": None}
        )
        assert draft.status_code == 200, draft.text
        published = client.post(
            BASE + f"/standards/{draft.json()['draft_id']}/publish",
            json={"expected_revision": 4},
        )
        assert published.status_code == 200, published.text
        assert published.json()["status"] == "effective"
        result = client.post(
            BASE + f"/standards/versions/{published.json()['spec_version']}/end",
            json={
                "expected_revision": 5,
                "effective_to": "2026-02-01",
                "expected_effective_to": None,
            },
        )
        assert result.status_code == 200, result.text
    with demo_factory() as session:
        audits = list(session.scalars(select(HumanReviewAudit).order_by(HumanReviewAudit.revision)))
        assert [audit.action for audit in audits] == [
            "confirm_identity",
            "edit_field",
            "confirm_data",
            "save_standard_draft",
            "publish_standard",
            "end_standard_version",
        ]
        assert all(audit.actor == USER and audit.edited_by_human for audit in audits)


@pytest.mark.parametrize("role", [Role.OPERATOR, Role.REVIEWER])
def test_writers_can_register_model_mapping(app_settings, demo_factory, tmp_path, role):
    seed_batch(demo_factory, tmp_path / "storage", batch_id="review", pages=(page(fields=({},)),))
    with _client(app_settings, role) as client:
        response = client.post(
            BASE + "/models",
            json={"expected_revision": 0, "target_sheet": SHEET, "effective_from": "2026-01-01"},
        )
        assert response.status_code == 200, response.text
        models = client.get(BASE + "/models").json()
        assert len(models) == 1 and models[0]["effective_from"] == "2026-01-01"


@pytest.mark.parametrize("role", list(Role))
def test_only_admin_can_read_other_operators_audit_within_its_tenant(
    app_settings, demo_factory, role
):
    audit = AuditService(demo_factory)
    audit.identity_event(COMPANY_ID, OTHER, "signed_in")
    audit.identity_event("another-company", USER, "signed_out")
    with _client(app_settings, role) as client:
        response = client.get(AUDIT)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        items = response.json()["items"]
        assert {item["actor"] for item in items} == (
            {USER, OTHER} if role is Role.ADMIN else {USER}
        )
        assert {item["company_id"] for item in items} == {COMPANY_ID}
        assert all(item["after"] == {"action": "signed_in"} for item in items)
        assert client.get(AUDIT, params={"company_id": "another-company"}).status_code == 400


@pytest.mark.parametrize("role", [None, "ADMIN", "owner"])
def test_configured_mapping_refuses_unmapped_or_invalid_role(app_settings, role):
    mapping = DirectoryMapping(role)
    with _client(app_settings, mapping=mapping) as client:
        _forbidden(client.get(ROLE, headers={"X-Role": "admin"}))
        _forbidden(client.get(AUDIT, headers={"X-Role": "admin"}))
        _forbidden(client.post("/api/v1/uploads", json={}))
    assert mapping.lookups == [(COMPANY_ID, USER)] * 3


def test_local_snapshot_reload_changes_permissions_for_existing_session(app_settings, tmp_path):
    path = tmp_path / "roles.json"
    settings = app_settings.model_copy(update={"wps_role_mapping_path": path})
    mapping = LocalWpsRoleMapping(path)
    mapping.replace_snapshot(
        [DirectoryRole(COMPANY_ID, USER, "operator"), DirectoryRole("other", USER, "admin")]
    )
    with _client(settings) as client:
        assert client.get(AUDIT).status_code == 200
        assert client.get(ROLE).json()["can_write"] is True
        upload = "/api/v1/uploads"
        assert client.post(upload, json={}).status_code == 400  # reaches upload validation
        mapping.replace_snapshot([DirectoryRole(COMPANY_ID, USER, "viewer")])
        assert client.get(ROLE).json()["can_write"] is False
        _forbidden(client.post(upload, json={}))
        csrf = client.post(upload, json={}, headers={"X-CSRF-Token": "wrong"})
        assert csrf.status_code == 403 and csrf.json()["code"] == "CSRF_REJECTED"
        origin = client.post(upload, json={}, headers={"Origin": "https://example.invalid"})
        assert origin.status_code == 403 and origin.json()["code"] == "ORIGIN_NOT_ALLOWED"
        mapping.replace_snapshot([DirectoryRole("other", USER, "admin")])
        _forbidden(client.get(AUDIT))
        path.unlink()
        _forbidden(client.get(AUDIT))
