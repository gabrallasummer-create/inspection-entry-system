"""Scan upload through readback and query on an isolated, migrated database."""

from base64 import b64encode

from conftest import authenticated_client
from fastapi.testclient import TestClient
from pydantic import SecretStr

from src.infrastructure.ocr.synthetic_pages import page_bytes
from tests.contract.test_resource_ownership_migration import ok
from tests.contract.test_review_standards import proposal

DATE = "2026-01-15"
SHEET = "示例DEMO-A-500"


def _post(client: TestClient, path: str, payload: dict) -> dict:
    response = client.post(path, json=payload)
    assert response.status_code in (200, 201), response.text
    return response.json()


def _revision(view: dict) -> dict:
    return {"expected_revision": view["revision"], "expected_digest": view["digest"]}


def test_synthetic_inspection_workflow(app_settings, tmp_path):
    db = tmp_path / "workflow.db"
    ok(db, "upgrade", "head")
    settings = app_settings.model_copy(update={"db_url": SecretStr(f"sqlite:///{db}")})
    png = page_bytes("SYNTHETIC-PAGE-1")
    with authenticated_client(settings) as client:
        upload = _post(
            client,
            "/api/v1/uploads",
            {
                "detection_date": DATE,
                "pages": [{"file_name": "synthetic.png", "data_base64": b64encode(png).decode()}],
            },
        )
        assert upload["synthetic"] is True
        batch_id = upload["batch_id"]
        batch = f"/api/v1/batches/{batch_id}"
        review = batch + "/review"
        original = client.get(batch + "/pages/1/orig")
        assert original.status_code == 200 and original.content == png
        before = client.get(review).json()
        field = next(field for field in before["fields"] if field["raw_text"].startswith("12.5"))
        evidence_url = batch + "/pages/1/fields"
        evidence = client.get(evidence_url)
        assert evidence.status_code == 200, evidence.text
        location = next(item for item in evidence.json() if item["field_id"] == field["field_id"])
        assert location["bbox"] is not None and location["confidence"] > 0
        refused = client.post(review + "/mock-writes", json=_revision(before))
        assert refused.status_code == 409
        assert refused.json()["code"] == "REVIEW_CONFIRMATION_REQUIRED"

        registered = _post(
            client,
            review + "/models",
            {
                "expected_revision": before["revision"],
                "target_sheet": SHEET,
                "effective_from": "2026-01-01",
            },
        )
        model = client.get(review + "/models").json()[0]["model_id"]
        identified = _post(
            client,
            review + "/identity",
            {
                "expected_revision": registered["revision"],
                "model_id": model,
                "target_sheet": SHEET,
                "detection_date": DATE,
                "batch_no": "SYN-BATCH",
                "package_no": "SYN-PACK",
                "single_package_confirmed": True,
            },
        )
        edited = _post(
            client,
            review + f"/fields/{field['field_id']}",
            {
                "expected_revision": identified["revision"],
                "value": "26",
                "unit": "mm",
            },
        )
        retained = next(item for item in edited["fields"] if item["field_id"] == field["field_id"])
        assert retained["raw_text"] == field["raw_text"]
        reread = client.get(evidence_url)
        assert reread.status_code == 200, reread.text
        updated = next(item for item in reread.json() if item["field_id"] == field["field_id"])
        assert updated["bbox"] == location["bbox"]
        assert retained["normalized_value"] == "26"

        standard = proposal(revision=edited["revision"], field=field["field_name"])
        standard["model_id"] = model
        standard["items"] = [
            item
            for measurement in edited["fields"]
            for item in proposal(field=measurement["field_name"], unit=measurement["unit"] or "mm")[
                "items"
            ]
        ]
        for item in standard["items"]:
            if item["field_code"] == field["field_name"]:
                # The original 12.5 ± 0.1 passes; the corrected 26 must fail.
                item.update(lower="12", upper="13")
        draft = _post(client, review + "/standards", standard)
        _post(
            client,
            review + f"/standards/{draft['draft_id']}/publish",
            {
                "expected_revision": edited["revision"] + 1,
            },
        )
        current = client.get(review).json()
        confirmed = _post(
            client,
            review + "/confirmations",
            {
                **_revision(current),
                "acknowledged": True,
            },
        )
        assert confirmed["data_confirmed"] is True
        judgment = _post(client, review + "/judgments", _revision(confirmed))
        assert judgment["quality_status"] == "fail"
        assert judgment["workflow_status"] == "pending_review"
        failed_standards = {
            item["standard_kind"]
            for record in judgment["records"]
            for item in record["items"]
            if item["measured"] == "26" and item["status"] == "fail"
        }
        assert failed_standards == {"customer", "internal"}
        searched = client.get(
            "/api/v1/detection-results",
            params={
                "question": f"{DATE} 至 {DATE} 的不合格检测记录",
            },
        )
        assert searched.status_code == 200, searched.text
        records = searched.json()["records"]
        assert len(records) == 1 and records[0]["batch_id"] == batch_id
        assert records[0]["quality_status"] == "fail"
        receipt = _post(client, review + "/mock-writes", _revision(confirmed))
        repeated = _post(client, review + "/mock-writes", _revision(confirmed))
        assert receipt["status"] == "CONFIRMED_WRITTEN" and receipt["readback_verified"]
        assert receipt["quality_release"] is False
        assert repeated["operation_key"] == receipt["operation_key"]
        assert repeated["write_calls"] == 1 and repeated["target_rows"] == 1
