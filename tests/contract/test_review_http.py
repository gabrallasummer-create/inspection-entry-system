"""Mock review HTTP: four explicit sheet identities, current revisions, auth and audit."""

from dataclasses import replace

import pytest
from conftest import authenticated_client, seed_synthetic_model
from sqlalchemy import select

from src.application.review_service import REVIEW_SHEETS
from src.infrastructure.db.model_tables import ModelMaster
from src.infrastructure.db.review_tables import HumanReviewAudit
from tests.contract.test_evidence_query_api import page, seed_batch

BASE = "/api/v1/batches/review/review"


def seed(factory, root, sheet):
    seed_synthetic_model(factory, model_id="explicit-model", model_code=sheet.removeprefix("示例"))
    seed_batch(factory, root, batch_id="review", pages=(page(fields=({},)),))


@pytest.mark.parametrize("sheet", REVIEW_SHEETS)
def test_identity_confirmation_edit_invalidation_and_audit(
    app_settings, demo_factory, tmp_path, sheet
):
    seed(demo_factory, tmp_path / "storage", sheet)
    with authenticated_client(app_settings) as client:
        initial = client.get(BASE).json()
        assert initial["revision"] == 0
        choices = client.get(BASE + "/models")
        assert choices.status_code == 200
        assert choices.json()[0]["model_id"] == "explicit-model"
        response = client.post(
            BASE + "/identity",
            json={
                "expected_revision": 0,
                "model_id": "explicit-model",
                "target_sheet": sheet,
                "detection_date": "2026-01-15",
                "production_date": "2026-01-13",
                "batch_no": "synthetic-batch",
                "package_no": "synthetic-package",
            },
        )
        assert response.status_code == 200, response.text
        identity = response.json()
        assert identity["identity"]["production_date"] == "2026-01-13"
        assert identity["detection_date"] == "2026-01-15"
        assert identity["revision"] == 1 and identity["data_confirmed"] is False
        proposal = {
            "expected_revision": 1,
            "expected_digest": identity["digest"],
            "acknowledged": True,
        }
        confirmed = client.post(BASE + "/confirmations", json=proposal)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["data_confirmed"] is True
        assert confirmed.json()["quality_release"] is False
        edited = client.post(
            BASE + "/fields/review-page-1-field-0",
            json={
                "expected_revision": 2,
                "value": "0.125",
                "unit": "mm",
            },
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["revision"] == 3 and not edited.json()["data_confirmed"]
        assert client.post(BASE + "/confirmations", json=proposal).status_code == 409
    with demo_factory() as session:
        audits = list(session.scalars(select(HumanReviewAudit).order_by(HumanReviewAudit.revision)))
        assert [a.action for a in audits] == ["confirm_identity", "confirm_data", "edit_field"]
        assert all(a.actor == "fixture-user" and a.trace_id and a.edited_by_human for a in audits)


def test_confirmation_cannot_invent_missing_identity_or_accept_changed_digest(
    app_settings, demo_factory, tmp_path
):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        view = client.get(BASE).json()
        response = client.post(
            BASE + "/confirmations",
            json={
                "expected_revision": 0,
                "expected_digest": view["digest"],
                "acknowledged": True,
            },
        )
        assert response.status_code == 409
        assert response.json()["code"] == "REVIEW_IDENTITY_INCOMPLETE"
        changed = client.post(
            BASE + "/confirmations",
            json={
                "expected_revision": 0,
                "expected_digest": "a" * 64,
                "acknowledged": True,
            },
        )
        assert changed.status_code == 409


def test_owner_csrf_and_client_actor_cannot_be_bypassed(app_settings, demo_factory, tmp_path):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    body = {"expected_revision": 0, "value": "1", "unit": "mm"}
    with authenticated_client(app_settings, user_id="foreign-owner") as client:
        assert client.get(BASE).status_code == 404
        assert client.post(BASE + "/fields/review-page-1-field-0", json=body).status_code == 404
    with authenticated_client(app_settings) as client:
        assert (
            client.post(
                BASE + "/fields/review-page-1-field-0", json={**body, "actor": "admin"}
            ).status_code
            == 400
        )
        client.headers.pop("X-CSRF-Token")
        assert client.post(BASE + "/fields/review-page-1-field-0", json=body).status_code == 403


@pytest.mark.parametrize("sheet", REVIEW_SHEETS)
def test_operator_can_register_model_with_explicit_date_without_admin_role(
    app_settings, demo_factory, tmp_path, sheet
):
    seed_batch(demo_factory, tmp_path / "storage", batch_id="review", pages=(page(fields=({},)),))
    with authenticated_client(app_settings) as client:
        invalid = client.post(
            BASE + "/models",
            json={
                "expected_revision": 0,
                "target_sheet": sheet,
                "effective_from": None,
            },
        )
        assert invalid.status_code == 400
        response = client.post(
            BASE + "/models",
            json={
                "expected_revision": 0,
                "target_sheet": sheet,
                "effective_from": "2026-01-01",
            },
        )
        assert response.status_code == 200, response.text
        models = client.get(BASE + "/models").json()
        assert len(models) == 1 and models[0]["effective_from"] == "2026-01-01"
        duplicate = client.post(
            BASE + "/models",
            json={
                "expected_revision": 1,
                "target_sheet": sheet,
                "effective_from": "2026-02-01",
            },
        )
        assert duplicate.status_code == 409
    with demo_factory() as session:
        model = session.scalars(select(ModelMaster)).one()
        assert model.created_by == "fixture-user" and model.source == "human"
        assert len(list(session.scalars(select(HumanReviewAudit)))) == 1


def test_multiple_record_groups_are_never_silently_assigned_one_package(
    app_settings, demo_factory, tmp_path
):
    seed_synthetic_model(demo_factory, model_id="explicit-model", model_code="DEMO-A-500")
    seed_batch(
        demo_factory,
        tmp_path / "storage",
        batch_id="review",
        pages=(page(fields=({}, {"group_key": "other-package", "record_no": 2})),),
    )
    with authenticated_client(app_settings) as client:
        response = client.post(
            BASE + "/identity",
            json={
                "expected_revision": 0,
                "model_id": "explicit-model",
                "target_sheet": REVIEW_SHEETS[0],
                "detection_date": "2026-01-15",
                "batch_no": "synthetic-batch",
                "package_no": "one-package",
                "single_package_confirmed": True,
            },
        )
        assert response.status_code == 409
        assert response.json()["code"] == "MULTI_RECORD_IDENTITY_REQUIRES_SEPARATE_REVIEW"
        assert client.get(BASE).json()["identity"] == {}


@pytest.mark.parametrize("sheet", REVIEW_SHEETS)
def test_mock_http_requires_confirmation_reuses_receipt_and_blocks_changed_duplicate(
    app_settings, demo_factory, tmp_path, sheet, monkeypatch
):
    from src.adapters.wps.sync_log import create_wps_sync_tables
    from src.application.review_mock_write import ReviewMockWriteService

    original_write = ReviewMockWriteService.write

    def write_with_diagnostics(self, **kwargs):
        report = original_write(self, **kwargs)
        if report.write_calls == 1 and report.status.value == "CONFIRMED_WRITTEN":
            return replace(
                report,
                diagnostics=("CONFIRMATION_CHANGED_AFTER_SEND", "private diagnostic detail"),
            )
        return report

    monkeypatch.setattr(ReviewMockWriteService, "write", write_with_diagnostics)

    seed(demo_factory, tmp_path / "storage", sheet)
    with demo_factory() as session:
        create_wps_sync_tables(session.get_bind())
    with authenticated_client(app_settings) as client:
        identity = client.post(
            BASE + "/identity",
            json={
                "expected_revision": 0,
                "model_id": "explicit-model",
                "target_sheet": sheet,
                "detection_date": "2026-01-15",
                "batch_no": "synthetic",
                "package_no": "one",
            },
        ).json()
        request = {"expected_revision": 1, "expected_digest": identity["digest"]}
        refused = client.post(BASE + "/mock-writes", json=request)
        assert (
            refused.status_code == 409 and refused.json()["code"] == "REVIEW_CONFIRMATION_REQUIRED"
        )
        confirmed = client.post(
            BASE + "/confirmations", json={**request, "acknowledged": True}
        ).json()
        write = {"expected_revision": 2, "expected_digest": confirmed["digest"]}
        first = client.post(BASE + "/mock-writes", json=write)
        assert first.status_code == 200, first.text
        assert first.json()["status"] == "CONFIRMED_WRITTEN"
        assert first.json()["readback_verified"] and not first.json()["quality_release"]
        assert first.json()["diagnostics"] == ["CONFIRMATION_CHANGED_AFTER_SEND"]
        again = client.post(BASE + "/mock-writes", json=write)
        assert again.json()["operation_key"] == first.json()["operation_key"]
        assert again.json()["write_calls"] == 1 and again.json()["target_rows"] == 1
        edited = client.post(
            BASE + "/fields/review-page-1-field-0",
            json={
                "expected_revision": 2,
                "value": "0.1",
                "unit": "mm",
            },
        ).json()
        assert client.post(BASE + "/mock-writes", json=write).status_code == 409
        confirmed2 = client.post(
            BASE + "/confirmations",
            json={
                "expected_revision": 3,
                "expected_digest": edited["digest"],
                "acknowledged": True,
            },
        ).json()
        duplicate = client.post(
            BASE + "/mock-writes",
            json={
                "expected_revision": 4,
                "expected_digest": confirmed2["digest"],
            },
        )
        assert duplicate.status_code == 200, duplicate.text
        assert duplicate.json()["status"] != "CONFIRMED_WRITTEN"
        assert not duplicate.json()["readback_verified"]
        assert duplicate.json()["write_calls"] == 1 and duplicate.json()["target_rows"] == 1
        current = {"expected_revision": 4, "expected_digest": confirmed2["digest"]}
        comparison = client.post(BASE + "/mock-comparisons", json=current)
        assert comparison.status_code == 200, comparison.text
        compared = comparison.json()
        assert compared["existing"][0]["measurement:outer_diameter"] == "<0.05"
        assert compared["proposed"]["measurement:outer_diameter"] == "0.1"
        assert (
            client.post(
                BASE + "/mock-decisions",
                json={
                    **current,
                    "comparison_digest": "0" * 64,
                    "decision": "keep_existing",
                },
            ).status_code
            == 409
        )
        decided = client.post(
            BASE + "/mock-decisions",
            json={
                **current,
                "comparison_digest": compared["comparison_digest"],
                "decision": "keep_existing",
            },
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["target_unchanged"]
        assert not decided.json()["review"]["data_confirmed"]
        with demo_factory() as session:
            decision_audit = session.scalars(
                select(HumanReviewAudit).where(HumanReviewAudit.action == "resolve_mock_duplicate")
            ).one()
            assert decision_audit.actor == "fixture-user" and decision_audit.trace_id


def test_missing_record_group_requires_explicit_single_package_attestation(
    app_settings, demo_factory, tmp_path
):
    from src.infrastructure.db.extraction_tables import ExtractedField

    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with demo_factory.begin() as session:
        field = session.get(ExtractedField, "review-page-1-field-0")
        field.group_key, field.record_no = None, None
    with authenticated_client(app_settings) as client:
        body = {
            "expected_revision": 0,
            "model_id": "explicit-model",
            "target_sheet": REVIEW_SHEETS[0],
            "detection_date": "2026-01-15",
            "batch_no": "synthetic",
            "package_no": "one",
        }
        refused = client.post(BASE + "/identity", json=body)
        assert refused.status_code == 409
        explicit = client.post(BASE + "/identity", json={**body, "single_package_confirmed": True})
        assert explicit.status_code == 200, explicit.text
        assigned = explicit.json()["fields"][0]
        assert assigned["group_key"].startswith("manual-pack:") and assigned["record_no"] == 1
    with demo_factory() as session:
        audit = session.scalars(select(HumanReviewAudit)).one()
        import json

        assert json.loads(audit.before)["fields"][0]["group_key"] is None
        assert json.loads(audit.after)["fields"][0]["group_key"].startswith("manual-pack:")
