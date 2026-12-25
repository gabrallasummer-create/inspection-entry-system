"""Plan confirmation audit, replay and stale review over the real authenticated routes."""

import json

import pytest
from conftest import authenticated_client
from sqlalchemy import select

from src.application.review_service import REVIEW_SHEETS
from src.infrastructure.db.review_tables import HumanWpsPlan
from tests.contract.test_review_wps_preview import BASE, FIELD, confirm, preview, seed


def body(view, plan, **changes):
    return {
        "expected_revision": view["revision"],
        "expected_digest": view["digest"],
        "field_columns": plan["field_columns"],
        "expected_plan_digest": plan["plan_digest"],
        "expected_previous_plan_id": None,
        "acknowledged": True,
        **changes,
    }


def test_confirm_replay_and_audit_do_not_write_or_change_data(app_settings, demo_factory, tmp_path):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        plan = preview(client, view).json()
        assert client.get(BASE + "/wps-plans/current").json() is None
        response = client.post(BASE + "/wps-plans", json=body(view, plan))
        assert response.status_code == 200, response.text
        receipt = response.json()
        assert receipt["status"] == "current" and receipt["plan"] == plan
        assert not receipt["execution_eligible"] and not receipt["quality_release"]
        assert receipt["actor"] == "fixture-user" and receipt["trace_id"]
        assert receipt["previous_plan_id"] is None
        assert client.post(BASE + "/wps-plans", json=body(view, plan)).json() == receipt
        assert client.get(BASE + "/wps-plans/current").json() == receipt
        assert client.get(BASE).json() == view
    with demo_factory() as session:
        stored = session.scalars(select(HumanWpsPlan)).all()
        assert len(stored) == 1 and json.loads(stored[0].payload) == plan


@pytest.mark.parametrize(
    "change,code",
    [
        ({"acknowledged": False}, "WPS_PLAN_ACKNOWLEDGEMENT_REQUIRED"),
        ({"expected_plan_digest": "0" * 64}, "WPS_PLAN_DIGEST_CHANGED"),
        ({"expected_digest": "0" * 64}, "REVIEW_DIGEST_CHANGED"),
        ({"expected_revision": 9}, "REVIEW_DIGEST_CHANGED"),
    ],
)
def test_cannot_confirm_unseen_or_stale_plan(app_settings, demo_factory, tmp_path, change, code):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        plan = preview(client, view).json()
        response = client.post(BASE + "/wps-plans", json=body(view, plan, **change))
        assert response.status_code in {409, 422} and response.json()["code"] == code
        assert client.get(BASE + "/wps-plans/current").json() is None


def test_incomplete_mapping_or_absent_production_date_cannot_confirm(
    app_settings, demo_factory, tmp_path
):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        view = confirm(client, production=None)
        for mapping in ({}, {FIELD: "M"}):
            plan = preview(client, view, mapping).json()
            response = client.post(BASE + "/wps-plans", json=body(view, plan))
            assert response.json()["code"] == "WPS_PLAN_MAPPING_INCOMPLETE"
        assert client.get(BASE + "/wps-plans/current").json() is None


def test_edit_invalidates_plan_without_erasing_history(app_settings, demo_factory, tmp_path):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        plan = preview(client, view).json()
        receipt = client.post(BASE + "/wps-plans", json=body(view, plan)).json()
        edit = client.post(
            BASE + "/fields/" + FIELD,
            json={
                "expected_revision": view["revision"],
                "value": "11",
                "unit": "m²/g",
            },
        )
        assert edit.status_code == 200
        stale = client.get(BASE + "/wps-plans/current").json()
        assert stale["status"] == "stale_review" and stale["plan_id"] == receipt["plan_id"]
        assert client.post(BASE + "/wps-plans", json=body(view, plan)).status_code == 409
        fresh = confirm(client)
        fresh_plan = preview(client, fresh).json()
        newer = client.post(
            BASE + "/wps-plans",
            json=body(fresh, fresh_plan, expected_previous_plan_id=receipt["plan_id"]),
        ).json()
        assert newer["status"] == "current" and newer["plan_id"] > receipt["plan_id"]
        assert newer["previous_plan_id"] == receipt["plan_id"]
    with demo_factory() as session:
        assert len(session.scalars(select(HumanWpsPlan)).all()) == 2


def test_new_column_choice_supersedes_but_keeps_previous_plan(app_settings, demo_factory, tmp_path):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0], {"unit": "%"})
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        first = preview(client, view, {FIELD: "Q"}).json()
        r1 = client.post(BASE + "/wps-plans", json=body(view, first)).json()
        second = preview(client, view, {FIELD: "R"}).json()
        assert first["plan_digest"] != second["plan_digest"]
        # Changing a mapping without viewing that exact preview is rejected.
        changed = body(view, first, field_columns={FIELD: "R"})
        assert (
            client.post(BASE + "/wps-plans", json=changed).json()["code"]
            == "WPS_PLAN_DIGEST_CHANGED"
        )
        r2 = client.post(
            BASE + "/wps-plans", json=body(view, second, expected_previous_plan_id=r1["plan_id"])
        ).json()
        assert r2["previous_plan_id"] == r1["plan_id"]
        assert client.get(BASE + "/wps-plans/current").json() == r2
        assert client.get(BASE).json() == view


def test_owner_and_csrf_apply_to_plan_history_and_confirmation(
    app_settings, demo_factory, tmp_path
):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        plan = preview(client, view).json()
        client.headers.pop("X-CSRF-Token")
        assert client.post(BASE + "/wps-plans", json=body(view, plan)).status_code == 403
    with authenticated_client(app_settings, user_id="other") as client:
        assert client.get(BASE + "/wps-plans/current").status_code == 404
        assert client.post(BASE + "/wps-plans", json=body(view, plan)).status_code == 404


def test_edit_between_preview_and_commit_cannot_record_old_plan(
    app_settings, demo_factory, tmp_path, monkeypatch
):
    from src.application.review_service import ReviewService
    from src.application.review_wps_preview import ReviewWpsPreviewService

    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        plan = preview(client, view).json()
        original = ReviewWpsPreviewService.preview

        def interleaved(service, **args):
            prepared = original(service, **args)
            ReviewService(demo_factory).edit_field(
                batch_id="review",
                actor="fixture-user",
                trace_id="concurrent-edit",
                expected_revision=view["revision"],
                field_id=FIELD,
                value="11",
                unit="m²/g",
            )
            return prepared

        monkeypatch.setattr(ReviewWpsPreviewService, "preview", interleaved)
        response = client.post(BASE + "/wps-plans", json=body(view, plan))
        assert response.status_code == 409
        assert client.get(BASE + "/wps-plans/current").json() is None
    with demo_factory() as session:
        assert session.scalars(select(HumanWpsPlan)).all() == []


def test_delayed_old_confirmation_cannot_replace_newer_choice(app_settings, demo_factory, tmp_path):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0], {"unit": "%"})
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        first = preview(client, view, {FIELD: "Q"}).json()
        original_request = body(view, first)
        one = client.post(BASE + "/wps-plans", json=original_request).json()
        second = preview(client, view, {FIELD: "R"}).json()
        second_request = body(view, second, expected_previous_plan_id=one["plan_id"])
        two = client.post(BASE + "/wps-plans", json=second_request).json()
        assert two["previous_plan_id"] == one["plan_id"]
        delayed = client.post(BASE + "/wps-plans", json=original_request)
        assert delayed.status_code == 409 and delayed.json()["code"] == "WPS_PLAN_CHANGED"
        assert client.post(BASE + "/wps-plans", json=second_request).json() == two
        assert client.get(BASE + "/wps-plans/current").json() == two
        # An explicit new choice based on B can select A again, retaining both predecessors.
        explicit = client.post(
            BASE + "/wps-plans", json=body(view, first, expected_previous_plan_id=two["plan_id"])
        )
        assert explicit.status_code == 200, explicit.text
        assert explicit.json()["previous_plan_id"] == two["plan_id"]
        assert client.post(BASE + "/wps-plans", json=original_request).status_code == 409
    with demo_factory() as session:
        assert len(session.scalars(select(HumanWpsPlan)).all()) == 3
