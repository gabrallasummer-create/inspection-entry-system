"""The offline row preview only uses current, owned human confirmation evidence."""

import pytest
from conftest import authenticated_client
from sqlalchemy import func, select

from src.adapters.wps.legacy_sheet_layout import LEGACY_LAYOUTS
from src.application.manual_scan_service import ManualScanError, ManualScanService
from src.application.manual_wps_preview import ManualWpsPreviewService
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.db.manual_scan_tables import ManualReviewConfirmation, ManualScanAudit
from src.infrastructure.db.model_tables import ModelMaster
from src.infrastructure.db.review_tables import HumanReview, HumanWpsPlan
from tests.contract.test_manual_review_candidate_api import body
from tests.contract.test_manual_review_confirmation import post
from tests.contract.test_manual_scan_draft import BASE

pytest_plugins = ("tests.contract.test_manual_review_candidate_api",)
OWNER = "fixture-user"


def confirm(client, draft, request):
    result = client.post(f"{BASE}/{draft}/review-candidate", json=request)
    assert result.status_code == 200, result.text
    response = post(
        client,
        draft,
        {
            "candidate": request,
            "candidate_digest": result.json()["candidate_digest"],
            "confirmed": True,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["confirmation_id"]


def edit(client, draft, field, value):
    response = client.put(
        f"{BASE}/{draft}/fields/{field}",
        json={
            "expected_revision": 1,
            "name": "surface",
            "value": value,
            "unit": "m²/g",
            "bbox": {"x": 0, "y": 0, "width": 2, "height": 1},
        },
        headers={"Idempotency-Key": "manual-wps-preview-edit-001"},
    )
    assert response.status_code == 200, response.text


def service(factory):
    return ManualWpsPreviewService(ManualScanService(factory.kw["bind"], factory))


@pytest.mark.parametrize(("sheet", "layout"), LEGACY_LAYOUTS.items())
def test_preview_four_sheet_targets_and_exact_decimal(data, sheet, layout):
    client, draft, field, factory = data
    with factory.begin() as session:
        session.get(ModelMaster, "model").model_code = sheet.removeprefix("示例")
    edit(client, draft, field, "0.5000000000000000000000000000001")
    request = {**body(field), "expected_revision": 2, "target_sheet": sheet, "batch_no": "0000042"}
    confirmation = confirm(client, draft, request)
    previewer = service(factory)
    with factory() as session:
        before = session.scalar(select(func.count()).select_from(ManualScanAudit))
    plan = previewer.preview(draft_id=draft, confirmation_id=confirmation, actor=OWNER)
    assert plan == previewer.preview(draft_id=draft, confirmation_id=confirmation, actor=OWNER)
    assert plan["target"]["sheet_id"] == layout.sheet_id
    assert plan["target"]["sheet_name"] == sheet
    assert plan["detection_date"] == request["detection_date"]
    assert plan["judgment_status"] == "not_evaluated"
    assert plan["execution_eligible"] is False and plan["quality_release"] is False
    assert "batch_id" not in plan
    assert [cell["column"] for cell in plan["cells"]] == ["A", "C", "D", "M", "N"]
    cells = {cell["column"]: cell for cell in plan["cells"]}
    assert cells["A"]["value"] == request["production_date"]
    assert cells["C"]["value"] == request["package_no"] and cells["C"]["kind"] == "text"
    assert cells["D"]["value"] == "0000042" and cells["D"]["kind"] == "text"
    assert cells["M"]["value"] == "0.5000000000000000000000000000001"
    assert cells["N"]["value"] == "0.0000000000000000000000000000001"
    assert cells["N"]["derivation"] == "M - 0.5"
    assert all(
        cells[column]["source_field_id"] == field
        and cells[column]["source"] == "manual"
        and cells[column]["bbox"] == {"x": 0, "y": 0, "width": 2, "height": 1}
        and cells[column]["unit"] == "m²/g"
        for column in ("M", "N")
    )
    assert plan["omitted_field_ids"] == []
    assert {item["code"] for item in plan["issues"]} == {"STANDARD_SELECTION_UNVERIFIED"}
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(ManualScanAudit)) == before
        assert session.scalar(select(func.count()).select_from(ManualReviewConfirmation)) == 1


def test_missing_m_does_not_fill_either_measurement_cell(data):
    client, draft, field, factory = data
    edit(client, draft, field, None)
    confirmation = confirm(client, draft, {**body(field), "expected_revision": 2})
    plan = service(factory).preview(draft_id=draft, confirmation_id=confirmation, actor=OWNER)
    assert [cell["column"] for cell in plan["cells"]] == ["A", "C", "D"]
    assert plan["omitted_field_ids"] == [field]
    assert {"code": "MISSING_RESULT_REQUIRES_REVIEW", "field_id": field} in plan["issues"]


def test_wrong_owner_or_wrong_draft_cannot_read_preview(data):
    client, draft, field, factory = data
    confirmation = confirm(client, draft, body(field))
    previewer = service(factory)
    for draft_id, actor in ((draft, "somebody-else"), ("a" * 32, OWNER)):
        with pytest.raises(ManualScanError, match="MANUAL_NOT_FOUND"):
            previewer.preview(draft_id=draft_id, confirmation_id=confirmation, actor=actor)


def test_corrupt_history_cannot_supply_preview(data):
    client, draft, field, factory = data
    confirmation = confirm(client, draft, body(field))
    with factory.begin() as session:
        session.get(ManualReviewConfirmation, confirmation).request_digest = "a" * 64
    with pytest.raises(ManualScanError, match="MANUAL_CONFIRMATION_CORRUPT"):
        service(factory).preview(draft_id=draft, confirmation_id=confirmation, actor=OWNER)


@pytest.mark.parametrize("change", ["model", "draft"])
def test_changed_review_refuses_preview(data, change):
    client, draft, field, factory = data
    confirmation = confirm(client, draft, body(field))
    if change == "model":
        with factory.begin() as session:
            session.get(ModelMaster, "model").status = "disabled"
    else:
        edit(client, draft, field, "2")
    with pytest.raises(ManualScanError, match="MANUAL_CONFIRMATION_CONTEXT_CHANGED"):
        service(factory).preview(draft_id=draft, confirmation_id=confirmation, actor=OWNER)


def test_restored_context_can_preview_but_cannot_authorize_execution(data):
    client, draft, field, factory = data
    confirmation = confirm(client, draft, body(field))
    previewer = service(factory)
    original = previewer.preview(draft_id=draft, confirmation_id=confirmation, actor=OWNER)
    with factory.begin() as session:
        model = session.get(ModelMaster, "model")
        original_status = model.status
        model.status = "disabled"
    with pytest.raises(ManualScanError, match="MANUAL_CONFIRMATION_CONTEXT_CHANGED"):
        previewer.preview(draft_id=draft, confirmation_id=confirmation, actor=OWNER)
    with factory.begin() as session:
        session.get(ModelMaster, "model").status = original_status
    restored = previewer.preview(draft_id=draft, confirmation_id=confirmation, actor=OWNER)
    assert restored == original
    assert restored["execution_eligible"] is False


def test_http_preview_is_read_only_owner_bound_and_rejects_stale_confirmation(data, app_settings):
    client, draft, field, factory = data
    confirmation = confirm(client, draft, body(field))
    url = f"{BASE}/{draft}/review-confirmations/{confirmation}/wps-preview"
    response = client.get(url, headers={"X-User-Id": "someone-else"})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    plan = response.json()
    expected = service(factory).preview(draft_id=draft, confirmation_id=confirmation, actor=OWNER)
    assert plan == expected
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(ManualScanAudit)) == 2
        for table in (ScanBatch, HumanReview, HumanWpsPlan):
            assert session.scalar(select(func.count()).select_from(table)) == 0

    with authenticated_client(app_settings, user_id="another-user") as other:
        denied = other.get(url, headers={"X-User-Id": OWNER})
        assert denied.status_code == 404 and denied.json()["code"] == "MANUAL_NOT_FOUND"
        assert denied.headers["cache-control"] == "no-store"
        assert confirmation not in denied.text and plan["plan_digest"] not in denied.text

    client.cookies.clear()
    denied = client.get(url)
    assert denied.status_code == 401 and denied.headers["cache-control"] == "no-store"
    with authenticated_client(app_settings) as owner:
        edit(owner, draft, field, "2")
        stale = owner.get(url)
        assert stale.status_code == 409 and stale.headers["cache-control"] == "no-store"
        assert stale.json()["code"] == "MANUAL_CONFIRMATION_CONTEXT_CHANGED"
        assert "cells" not in stale.json()
