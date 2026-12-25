"""Authenticated, owner-bound candidate HTTP with no business-write side effects."""

import json

import pytest
from conftest import authenticated_client, seed_synthetic_model
from sqlalchemy import select

from src.application.review_service import REVIEW_SHEETS
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.db.manual_scan_tables import ManualScanAudit
from src.infrastructure.db.review_tables import HumanReview, HumanWpsPlan
from tests.contract.test_manual_scan_draft import BASE, KEY, png

FIELD_KEY = "manual-field-candidate-key-01"


@pytest.fixture
def data(app_settings, demo_db_path, demo_factory):
    demo_db_path.chmod(0o600)
    demo_db_path.parent.chmod(0o700)
    seed_synthetic_model(demo_factory, model_id="model", model_code="DEMO-A-500")
    with authenticated_client(app_settings) as client:
        created = client.post(
            BASE,
            content=png(),
            headers={"Idempotency-Key": KEY, "Content-Type": "image/png"},
        )
        assert created.status_code == 200
        draft = created.json()["draft_id"]
        field = client.post(
            f"{BASE}/{draft}/fields",
            json={
                "expected_revision": 0,
                "name": "surface",
                "value": "0",
                "unit": "m²/g",
                "bbox": {"x": 0, "y": 0, "width": 2, "height": 1},
            },
            headers={"Idempotency-Key": FIELD_KEY},
        )
        assert field.status_code == 200
        yield client, draft, field.json()["field_id"], demo_factory


def body(field_id):
    return {
        "expected_revision": 1,
        "model_id": "model",
        "target_sheet": REVIEW_SHEETS[0],
        "detection_date": "2026-01-15",
        "production_date": "2026-01-12",
        "batch_no": "synthetic-batch",
        "package_no": "000123",
        "single_package_confirmed": True,
        "field_columns": {field_id: "M"},
    }


def test_read_only_candidate_uses_session_owner_and_no_cache(data):
    client, draft, field_id, factory = data
    url = f"{BASE}/{draft}/review-candidate"
    before = client.get(f"{BASE}/{draft}/fields").json()
    response = client.post(url, json=body(field_id), headers={"X-User-Id": "attacker"})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["owner_user_id"] == "fixture-user"
    assert result["identity"]["production_date"] == "2026-01-12"
    assert result["identity"]["package_no"] == "000123"
    assert result["fields"][0]["source"] == "manual"
    assert not result["review_confirmed"] and not result["execution_eligible"]
    assert not result["quality_release"]
    assert client.post(url, json=body(field_id)).json() == result
    assert client.get(f"{BASE}/{draft}/fields").json() == before
    with factory() as session:
        assert len(session.scalars(select(ManualScanAudit)).all()) == 2
        assert session.scalars(select(ScanBatch)).all() == []
        assert session.scalars(select(HumanReview)).all() == []
        assert session.scalars(select(HumanWpsPlan)).all() == []


def test_cross_user_stale_revision_and_csrf_are_rejected(data, app_settings):
    client, draft, field_id, _ = data
    url = f"{BASE}/{draft}/review-candidate"
    with authenticated_client(app_settings, user_id="another-user") as other:
        response = other.post(url, json=body(field_id))
        assert response.status_code == 404
        assert response.json()["code"] == "MANUAL_NOT_FOUND"
        assert response.headers["cache-control"] == "no-store"
        assert field_id not in response.text and draft not in response.text
    stale = client.post(url, json={**body(field_id), "expected_revision": 0})
    assert stale.status_code == 409 and stale.json()["code"] == "MANUAL_REVISION_CONFLICT"
    assert stale.headers["cache-control"] == "no-store"
    client.headers.pop("X-CSRF-Token")
    denied = client.post(url, json=body(field_id))
    assert denied.status_code == 403 and denied.json()["code"] == "CSRF_REJECTED"
    assert denied.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "change",
    [
        {"expected_revision": True},
        {"model_id": ["not-a-string"]},
        {"target_sheet": {}},
        {"detection_date": "2026-1-1"},
        {"production_date": "2026-02-30"},
        {"single_package_confirmed": 1},
        {"field_columns": {"foreign": "M"}},
        {"field_columns": {"field": ["M"]}},
        {"unexpected": "sentinel-secret"},
    ],
)
def test_invalid_input_is_refused_without_echo(data, change):
    client, draft, field_id, _ = data
    response = client.post(f"{BASE}/{draft}/review-candidate", json={**body(field_id), **change})
    assert response.status_code in (400, 422)
    assert response.headers["cache-control"] == "no-store"
    assert "sentinel-secret" not in response.text


@pytest.mark.parametrize(
    "content,status",
    [
        (b'{"expected_revision":1,"expected_revision":2}', 400),
        (b'{"v":NaN}', 400),
        (("[" * 1200 + '"sentinel-secret"' + "]" * 1200).encode(), 400),
        (b"x" * 16385, 413),
        (b"\xff", 400),
    ],
)
def test_malformed_duplicate_deep_and_oversized_json_refused(data, content, status):
    client, draft, _, _ = data
    response = client.post(
        f"{BASE}/{draft}/review-candidate",
        content=content,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"
    assert "sentinel-secret" not in response.text


def test_content_type_and_missing_keys_refused(data):
    client, draft, _, _ = data
    url = f"{BASE}/{draft}/review-candidate"
    assert (
        client.post(url, content=json.dumps({}), headers={"Content-Type": "text/plain"}).status_code
        == 415
    )
    assert client.post(url, json={}).status_code == 400


def test_edit_invalidates_previous_candidate_and_changes_digest(data):
    client, draft, field_id, _ = data
    url = f"{BASE}/{draft}/review-candidate"
    original = client.post(url, json=body(field_id))
    assert original.status_code == 200
    edit = client.put(
        f"{BASE}/{draft}/fields/{field_id}",
        json={
            "expected_revision": 1,
            "name": "surface",
            "value": "1",
            "unit": "m²/g",
            "bbox": {"x": 0, "y": 0, "width": 2, "height": 1},
        },
        headers={"Idempotency-Key": "manual-candidate-edit-key-02"},
    )
    assert edit.status_code == 200
    stale = client.post(url, json=body(field_id))
    assert stale.status_code == 409
    current = client.post(url, json={**body(field_id), "expected_revision": 2})
    assert current.status_code == 200
    assert current.json()["candidate_digest"] != original.json()["candidate_digest"]
    assert not current.json()["review_confirmed"]


def test_catalog_is_owner_bound_and_does_not_change_draft(data, app_settings):
    client, draft, _, factory = data
    before = client.get(f"{BASE}/{draft}/fields").json()
    url = f"{BASE}/{draft}/review-catalog"
    response = client.get(url)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["draft_id"] == draft and result["draft_revision"] == 1
    assert any(model["model_id"] == "model" for model in result["models"])
    assert {sheet["sheet_name"] for sheet in result["sheets"]} == set(REVIEW_SHEETS)
    assert not result["review_confirmed"] and not result["execution_eligible"]
    assert not result["quality_release"]
    assert client.get(f"{BASE}/{draft}/fields").json() == before
    with factory() as session:
        assert len(session.scalars(select(ManualScanAudit)).all()) == 2
        assert session.scalars(select(ScanBatch)).all() == []
        assert session.scalars(select(HumanWpsPlan)).all() == []
    with authenticated_client(app_settings, user_id="another-user") as other:
        denied = other.get(url)
        assert denied.status_code == 404
        assert denied.headers["cache-control"] == "no-store"
        assert draft not in denied.text


def test_catalog_reports_latest_revision_after_edit(data):
    client, draft, field_id, _ = data
    response = client.put(
        f"{BASE}/{draft}/fields/{field_id}",
        json={
            "expected_revision": 1,
            "name": "surface",
            "value": "1",
            "unit": "m²/g",
            "bbox": {"x": 0, "y": 0, "width": 2, "height": 1},
        },
        headers={"Idempotency-Key": "manual-catalog-edit-key-001"},
    )
    assert response.status_code == 200
    assert client.get(f"{BASE}/{draft}/review-catalog").json()["draft_revision"] == 2


def test_catalog_filters_before_limit_and_rejects_overflow(data):
    from datetime import date, datetime, timedelta

    from src.infrastructure.db.model_tables import ModelMaster

    client, draft, _, factory = data
    now = datetime(2026, 1, 1)

    def model(i, code, status):
        return ModelMaster(
            id=f"{code}-{status}-{i}",
            model_code=code,
            name="test",
            category="test",
            status=status,
            effective_from=date(2000, 1, 1) + timedelta(days=i),
            effective_to=None,
            source="test",
            created_by="test",
            created_at=now,
            updated_at=now,
        )

    with factory.begin() as session:
        session.add_all(
            [
                model(0, "DEMO-A-500", "disabled"),
                *[model(i, f"AAA-{i}", "enabled") for i in range(1, 1002)],
            ]
        )
    url = f"{BASE}/{draft}/review-catalog"
    response = client.get(url)
    assert response.status_code == 200
    assert [row["model_id"] for row in response.json()["models"]] == ["model"]
    with factory.begin() as session:
        session.add_all([model(i, "DEMO-A-500", "enabled") for i in range(1, 1000)])
    response = client.get(url)
    assert response.status_code == 200
    assert len(response.json()["models"]) == 1000
    with factory.begin() as session:
        session.add(model(1000, "DEMO-A-500", "enabled"))
    response = client.get(url)
    assert response.status_code == 503
    assert response.json()["code"] == "MANUAL_CATALOG_TOO_LARGE"
    assert response.headers["cache-control"] == "no-store"
