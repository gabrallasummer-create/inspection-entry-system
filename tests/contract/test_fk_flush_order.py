"""Contract test verifying full workflow under strict foreign-key enforcement."""

from __future__ import annotations

from base64 import b64encode
from pathlib import Path
from typing import Any

import pytest
from conftest import authenticated_client
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine as real_create_engine
from sqlalchemy import event
from sqlalchemy.engine import Engine

from src.api import deps
from src.infrastructure.ocr.synthetic_pages import page_bytes
from tests.contract.test_resource_ownership_migration import ok
from tests.contract.test_review_standards import proposal

DATE = "2026-01-15"
SHEET = "示例DEMO-A-500"


def _post(client: TestClient, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    response = client.post(path, json=payload)
    assert response.status_code in (200, 201), response.text
    result: dict[str, Any] = response.json()
    return result


def _revision(view: dict[str, Any]) -> dict[str, Any]:
    return {"expected_revision": view["revision"], "expected_digest": view["digest"]}


def _enable_sqlite_foreign_keys(engine: Engine) -> Engine:
    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys = ON")
        finally:
            cursor.close()

    return engine


def test_full_workflow_succeeds_with_strict_foreign_keys(
    app_settings: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "strict_fk.db"
    ok(db, "upgrade", "head")
    settings = app_settings.model_copy(update={"db_url": SecretStr(f"sqlite:///{db}")})

    def create_strict_engine(*args: Any, **kwargs: Any) -> Engine:
        return _enable_sqlite_foreign_keys(real_create_engine(*args, **kwargs))

    monkeypatch.setattr(deps, "create_engine", create_strict_engine)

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
        assert upload["status"] in ("done", "reviewing"), upload
        batch_id = upload["batch_id"]
        batch = f"/api/v1/batches/{batch_id}"
        review = batch + "/review"

        orig = client.get(batch + "/pages/1/orig")
        assert orig.status_code == 200 and orig.content == png

        before = client.get(review).json()
        field = next(item for item in before["fields"] if item["raw_text"].startswith("12.5"))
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
        assert all(
            isinstance(item["group_key"], str)
            and item["group_key"].startswith("manual-pack:")
            and len(item["group_key"]) <= 64
            for item in identified["fields"]
        )
        edited = _post(
            client,
            review + f"/fields/{field['field_id']}",
            {"expected_revision": identified["revision"], "value": "26", "unit": "mm"},
        )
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
                item.update(lower="12", upper="13")
        draft = _post(client, review + "/standards", standard)
        _post(
            client,
            review + f"/standards/{draft['draft_id']}/publish",
            {"expected_revision": edited["revision"] + 1},
        )
        current = client.get(review).json()
        confirmed = _post(
            client,
            review + "/confirmations",
            {**_revision(current), "acknowledged": True},
        )
        judgment = _post(client, review + "/judgments", _revision(confirmed))
        assert judgment["quality_status"] == "fail"
        assert judgment["workflow_status"] == "pending_review"

        searched = client.get(
            "/api/v1/detection-results",
            params={"question": f"{DATE} 至 {DATE} 的不合格检测记录"},
        )
        assert searched.status_code == 200, searched.text
        assert len(searched.json()["records"]) == 1

        receipt = _post(client, review + "/mock-writes", _revision(confirmed))
        repeated = _post(client, review + "/mock-writes", _revision(confirmed))
        assert receipt["status"] == "CONFIRMED_WRITTEN" and receipt["readback_verified"]
        assert receipt["review_run_id"].startswith("human-review:")
        assert len(receipt["review_run_id"]) <= 64
        assert repeated["write_calls"] == 1 and repeated["target_rows"] == 1
