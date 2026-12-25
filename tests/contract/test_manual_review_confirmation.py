"""Confirmation is an audited acknowledgment, never a quality or WPS decision."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import authenticated_client
from sqlalchemy import select

from src.infrastructure.db.manual_scan_tables import ManualReviewConfirmation
from tests.contract.test_manual_review_candidate_api import body
from tests.contract.test_manual_scan_draft import BASE

pytest_plugins = ("tests.contract.test_manual_review_candidate_api",)

KEY = "manual-confirmation-key-01"


def preview(client, draft, field):
    candidate = body(field)
    response = client.post(f"{BASE}/{draft}/review-candidate", json=candidate)
    assert response.status_code == 200, response.text
    return {
        "candidate": candidate,
        "candidate_digest": response.json()["candidate_digest"],
        "confirmed": True,
    }


def post(client, draft, payload, key=KEY):
    return client.post(
        f"{BASE}/{draft}/review-confirmations", json=payload, headers={"Idempotency-Key": key}
    )


def test_confirm_replay_edit_stale_and_owner_isolation(data, app_settings):
    client, draft, field, factory = data
    payload = preview(client, draft, field)
    response = post(client, draft, payload)
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert receipt["status"] == "matches_current_context" and receipt["review_confirmed"]
    assert not receipt["execution_eligible"] and not receipt["quality_release"]
    assert post(client, draft, payload).json()["replayed"]
    assert post(client, draft, {**payload, "candidate_digest": "a" * 64}).status_code == 409
    endpoint = f"{BASE}/{draft}/review-confirmations/{receipt['confirmation_id']}"
    with authenticated_client(app_settings, user_id="other-user") as other:
        denied = other.get(endpoint)
        assert denied.status_code == 404 and receipt["confirmation_id"] not in denied.text
    edit = client.put(
        f"{BASE}/{draft}/fields/{field}",
        json={
            "expected_revision": 1,
            "name": "surface",
            "value": "2",
            "unit": "m²/g",
            "bbox": {"x": 0, "y": 0, "width": 2, "height": 1},
        },
        headers={"Idempotency-Key": "confirmation-edit-key-001"},
    )
    assert edit.status_code == 200
    assert client.get(endpoint).json()["status"] == "context_changed"
    replay = post(client, draft, payload).json()
    assert (
        replay["replayed"]
        and replay["status"] == "context_changed"
        and not replay["review_confirmed"]
    )
    with factory() as session:
        rows = session.scalars(select(ManualReviewConfirmation)).all()
        assert len(rows) == 1 and rows[0].actor == "fixture-user" and rows[0].edited_by_human
        assert rows[0].trace_id and "2026-01-12" in rows[0].candidate_snapshot


def test_unconfirmed_or_missing_identity_and_digest_conflict(data):
    client, draft, field, _ = data
    p = preview(client, draft, field)
    assert post(client, draft, {**p, "confirmed": False}).status_code == 422
    p["candidate"]["production_date"] = None
    new = client.post(f"{BASE}/{draft}/review-candidate", json=p["candidate"]).json()
    p["candidate_digest"] = new["candidate_digest"]
    assert post(client, draft, p).status_code == 409
    p = preview(client, draft, field)
    p["candidate_digest"] = "a" * 64
    assert post(client, draft, p).status_code == 409


def test_changed_model_invalidates_snapshot(data):
    from src.infrastructure.db.model_tables import ModelMaster

    client, draft, field, factory = data
    p = preview(client, draft, field)
    receipt = post(client, draft, p).json()
    with factory.begin() as session:
        session.get(ModelMaster, "model").status = "disabled"
    stale_request = post(client, draft, p, "manual-confirmation-key-stale-01")
    assert stale_request.status_code == 409
    assert stale_request.json()["code"] == "MANUAL_CANDIDATE_CHANGED"
    endpoint = f"{BASE}/{draft}/review-confirmations/{receipt['confirmation_id']}"
    assert client.get(endpoint).json()["status"] == "context_changed"
    assert post(client, draft, p).json()["status"] == "context_changed"
    new = client.post(f"{BASE}/{draft}/review-candidate", json=p["candidate"]).json()
    p["candidate_digest"] = new["candidate_digest"]
    assert post(client, draft, p, "manual-confirmation-key-02").status_code == 409


def test_concurrent_same_key_is_one_confirmation(data):
    client, draft, field, factory = data
    payload = preview(client, draft, field)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: post(client, draft, payload), range(2)))
    assert [r.status_code for r in responses] == [200, 200]
    assert sorted(r.json()["replayed"] for r in responses) == [False, True]
    assert len({r.json()["confirmation_id"] for r in responses}) == 1
    with factory() as session:
        assert len(session.scalars(select(ManualReviewConfirmation)).all()) == 1


def test_missing_result_can_be_confirmed(data):
    client, draft, field, _ = data
    edit = client.put(
        f"{BASE}/{draft}/fields/{field}",
        json={
            "expected_revision": 1,
            "name": "surface",
            "value": None,
            "unit": "m²/g",
            "bbox": {"x": 0, "y": 0, "width": 2, "height": 1},
        },
        headers={"Idempotency-Key": "missing-result-edit-key-01"},
    )
    assert edit.status_code == 200
    candidate = {**body(field), "expected_revision": 2}
    result = client.post(f"{BASE}/{draft}/review-candidate", json=candidate).json()
    assert {i["code"] for i in result["issues"]} >= {
        "MISSING_RESULT_REQUIRES_REVIEW",
        "STANDARD_SELECTION_UNVERIFIED",
    }
    receipt = post(
        client,
        draft,
        {"candidate": candidate, "candidate_digest": result["candidate_digest"], "confirmed": True},
    )
    assert receipt.status_code == 200, receipt.text
    assert not receipt.json()["quality_release"]


def test_standard_context_changes_invalidate_confirmation(data):
    from datetime import date, datetime

    from src.infrastructure.db.judgment_tables import SpecVersion

    client, draft, field, factory = data
    p = preview(client, draft, field)
    receipt = post(client, draft, p).json()
    with factory.begin() as session:
        session.add(
            SpecVersion(
                id="synthetic-spec",
                spec_version="synthetic-spec",
                model_id="model",
                version_no="1",
                status="draft",
                effective_from=date(2026, 1, 1),
                effective_to=None,
                published_by="fixture",
                created_at=datetime(2026, 1, 1),
                updated_at=datetime(2026, 1, 1),
            )
        )
    endpoint = f"{BASE}/{draft}/review-confirmations/{receipt['confirmation_id']}"
    assert client.get(endpoint).json()["status"] == "context_changed"
    assert post(client, draft, p).json()["status"] == "context_changed"
    # This is content equality, not proof no intermediate change occurred.
    with factory.begin() as session:
        session.delete(session.get(SpecVersion, "synthetic-spec"))
    assert client.get(endpoint).json()["status"] == "matches_current_context"


def test_migration_round_trip_and_protected_history(tmp_path):
    from sqlalchemy import create_engine, text

    from tests.contract.test_resource_ownership_migration import alembic, ok

    db = tmp_path / "confirmation.sqlite"
    ok(db, "upgrade", "head")
    ok(db, "downgrade", "e3c7a9f21462")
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
                    "INSERT INTO manual_review_confirmation VALUES "
                    "('confirmation','draft','owner','key','req','digest','{}','{}','owner','trace',1,'2026-01-01')"
                )
            )
        result = alembic(db, "downgrade", "e3c7a9f21462")
        assert (
            result.returncode != 0 and "MANUAL_CONFIRMATION_DOWNGRADE_HAS_EVIDENCE" in result.stderr
        )
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT count(*) FROM manual_review_confirmation")) == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("column", "damaged"),
    [
        ("request_digest", "a" * 64),
        ("candidate_digest", "a" * 64),
        ("candidate_request", "{}"),
        ("candidate_snapshot", "{}"),
        ("operation_key", "other-confirmation-key-02"),
        ("trace_id", "another-valid-trace"),
        ("actor", "another-actor"),
        ("owner_user_id", "another-actor"),
    ],
)
def test_corrupt_confirmation_refuses_read_and_retry(data, column, damaged):
    client, draft, field, factory = data
    payload = preview(client, draft, field)
    receipt = post(client, draft, payload).json()
    with factory.begin() as session:
        row = session.get(ManualReviewConfirmation, receipt["confirmation_id"])
        setattr(row, column, damaged)
    endpoint = f"{BASE}/{draft}/review-confirmations/{receipt['confirmation_id']}"
    response = client.get(endpoint)
    assert response.status_code in (404, 503)
    retry = post(client, draft, payload)
    assert retry.status_code == 503
    assert retry.json()["code"] == "MANUAL_CONFIRMATION_CORRUPT"
    with factory() as session:
        assert len(session.scalars(select(ManualReviewConfirmation)).all()) == 1
