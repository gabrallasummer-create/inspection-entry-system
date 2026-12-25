"""Formal target preview over authenticated HTTP; only synthetic data and temporary DB."""

from copy import deepcopy

import pytest
from conftest import authenticated_client, seed_synthetic_model

from src.application.review_service import REVIEW_SHEETS
from tests.contract.test_evidence_query_api import page, seed_batch

BASE = "/api/v1/batches/review/review"
FIELD = "review-page-1-field-0"


def seed(factory, root, sheet, field=None, extra=()):
    seed_synthetic_model(factory, model_id="explicit-model", model_code=sheet.removeprefix("示例"))
    values = {
        "field_name": "surface_from_scan",
        "normalized_value": "10",
        "unit": "m²/g",
        "value_qualifier": "none",
        **(field or {}),
    }
    seed_batch(factory, root, batch_id="review", pages=(page(fields=(values, *extra)),))


def confirm(client, sheet=REVIEW_SHEETS[0], production="2026-01-13"):
    view = client.get(BASE).json()
    response = client.post(
        BASE + "/identity",
        json={
            "expected_revision": view["revision"],
            "model_id": "explicit-model",
            "target_sheet": sheet,
            "detection_date": "2026-01-15",
            "production_date": production,
            "batch_no": "synthetic-batch",
            "package_no": "000123",
        },
    )
    assert response.status_code == 200, response.text
    view = response.json()
    response = client.post(
        BASE + "/confirmations",
        json={
            "expected_revision": view["revision"],
            "expected_digest": view["digest"],
            "acknowledged": True,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def preview(client, view, bindings=None):
    return client.post(
        BASE + "/wps-preview",
        json={
            "expected_revision": view["revision"],
            "expected_digest": view["digest"],
            "field_columns": {FIELD: "M"} if bindings is None else bindings,
        },
    )


@pytest.mark.parametrize(
    "sheet,sheet_id", zip(REVIEW_SHEETS, ("46", "102", "47", "101"), strict=True)
)
def test_real_target_dates_and_derived_report_are_separate(
    app_settings, demo_factory, tmp_path, sheet, sheet_id
):
    seed(demo_factory, tmp_path / "storage", sheet)
    with authenticated_client(app_settings) as client:
        view = confirm(client, sheet)
        response = preview(client, view)
        assert response.status_code == 200, response.text
        plan = response.json()
        assert plan["target"] == {
            "file_id": "DEMO_FILE_ID_001",
            "sheet_name": sheet,
            "sheet_id": sheet_id,
        }
        cells = {c["column"]: c for c in plan["cells"]}
        assert set(cells) == {"A", "C", "D", "M", "N"}
        assert cells["A"]["value"] == "2026-01-13"
        assert plan["detection_date"] == "2026-01-15"
        assert cells["C"]["value"] == "000123" and cells["C"]["kind"] == "text"
        assert cells["M"]["value"] == "10" and cells["N"]["value"] == "9.5"
        assert cells["N"]["derivation"] == "M - 0.5"
        assert plan["mapping_complete"] and not plan["execution_eligible"]
        assert not plan["quality_release"] and plan["execution_blockers"]
        assert preview(client, view).json() == plan
        assert client.get(BASE).json() == view  # Preview must not edit/confirm the record.
        columns = {c["title"]: c["column"] for c in plan["available_columns"]}
        assert columns["Fe"] == ("V" if sheet_id in {"46", "102"} else "U")
        assert columns["筛上物Cr"] == ("AK" if sheet_id in {"46", "102"} else "AJ")


def test_production_date_never_falls_back_to_detection_date(app_settings, demo_factory, tmp_path):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        view = confirm(client, production=None)
        plan = preview(client, view).json()
        assert {"code": "PRODUCTION_DATE_REQUIRED", "column": "A"} in plan["issues"]
        assert not plan["mapping_complete"] and not any(c["column"] == "A" for c in plan["cells"])
        new = confirm(client, production="2026-01-12")
        assert preview(client, view).status_code == 409
        changed = preview(client, new).json()
        assert changed["mapping_complete"] and changed["plan_digest"] != plan["plan_digest"]


@pytest.mark.parametrize(
    "bindings", [{}, {FIELD: "N"}, {FIELD: "B"}, {"foreign-field": "M"}, {FIELD: "E"}]
)
def test_no_implicit_mapping_or_unapproved_columns(app_settings, demo_factory, tmp_path, bindings):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        response = preview(client, view, bindings)
        if not bindings:
            assert response.status_code == 200
            assert response.json()["issues"] == [
                {"code": "FIELD_MAPPING_REQUIRED", "field_id": FIELD}
            ]
        else:
            assert response.status_code == 422
            assert response.json()["code"] == "INVALID_WPS_FIELD_BINDINGS"


@pytest.mark.parametrize(
    "field,code",
    [
        ({"unit": "mm"}, "UNIT_CONFIRMATION_REQUIRED"),
        ({"normalized_value": "NaN"}, "INVALID_MEASUREMENT"),
        ({"normalized_value": "1e1000000"}, "INVALID_MEASUREMENT"),
        ({"value_qualifier": "<"}, "MEASUREMENT_REVIEW_REQUIRED"),
        ({"value_uncertainty": "0.2"}, "MEASUREMENT_REVIEW_REQUIRED"),
        ({"uncertainty_invalid": True}, "MEASUREMENT_REVIEW_REQUIRED"),
        ({"needs_review": True}, "MEASUREMENT_REVIEW_REQUIRED"),
        ({"normalized_value": None, "value_qualifier": "none"}, "MEASUREMENT_REVIEW_REQUIRED"),
    ],
)
def test_ambiguous_measurements_remain_blocked(app_settings, demo_factory, tmp_path, field, code):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0], field)
    with authenticated_client(app_settings) as client:
        plan = preview(client, confirm(client)).json()
        assert plan["issues"][0]["code"] == code
        assert not plan["mapping_complete"]
        assert not any(c["column"] in {"M", "N"} for c in plan["cells"])


@pytest.mark.parametrize("value,qualifier,omitted", [(None, "none", True), ("0", "none", False)])
def test_blank_is_omitted_but_zero_is_preserved(
    app_settings, demo_factory, tmp_path, value, qualifier, omitted
):
    seed(
        demo_factory,
        tmp_path / "storage",
        REVIEW_SHEETS[0],
        {
            "normalized_value": value,
            "value_qualifier": qualifier,
            "needs_review": omitted,
            "raw_text": "" if omitted else "0",
            "review_reasons": '["unparseable_numeric"]' if omitted else "[]",
        },
    )
    with authenticated_client(app_settings) as client:
        plan = preview(client, confirm(client)).json()
        assert plan["mapping_complete"]
        assert plan["omitted_field_ids"] == ([FIELD] if omitted else [])
        cells = {c["column"]: c["value"] for c in plan["cells"]}
        if omitted:
            assert "M" not in cells and "N" not in cells
        else:
            assert cells["M"] == "0" and cells["N"] == "-0.5"


@pytest.mark.parametrize("unit,complete", [("%", True), ("ppm", False)])
def test_water_uses_confirmed_business_unit(app_settings, demo_factory, tmp_path, unit, complete):
    seed(
        demo_factory,
        tmp_path / "storage",
        REVIEW_SHEETS[0],
        {"unit": unit, "normalized_value": "0.02"},
    )
    with authenticated_client(app_settings) as client:
        plan = preview(client, confirm(client), {FIELD: "R"}).json()
        assert plan["mapping_complete"] is complete
        water = next(col for col in plan["available_columns"] if col["column"] == "R")
        assert water["unit"] == "%"


def test_duplicate_binding_or_unmapped_extra_never_loses_results(
    app_settings, demo_factory, tmp_path
):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0], extra=({},))
    second = "review-page-1-field-1"
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        assert preview(client, view, {FIELD: "M", second: "M"}).status_code == 422
        plan = preview(client, view).json()
        assert {"code": "FIELD_MAPPING_REQUIRED", "field_id": second} in plan["issues"]


def test_confirmation_ownership_and_stale_revisions(app_settings, demo_factory, tmp_path):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        unconfirmed = client.get(BASE).json()
        assert preview(client, unconfirmed).json()["code"] == "REVIEW_CONFIRMATION_REQUIRED"
        view = confirm(client)
        wrong = deepcopy(view)
        wrong["revision"] += 1
        assert preview(client, wrong).json()["code"] == "REVIEW_DIGEST_CHANGED"
        wrong = deepcopy(view)
        wrong["digest"] = "a" * 64
        assert preview(client, wrong).status_code == 409
        edited = client.post(
            BASE + "/fields/" + FIELD,
            json={
                "expected_revision": view["revision"],
                "value": "11",
                "unit": "m²/g",
            },
        )
        assert edited.status_code == 200
        assert preview(client, view).status_code == 409
        assert preview(client, edited.json()).json()["code"] == "REVIEW_CONFIRMATION_REQUIRED"
    with authenticated_client(app_settings, user_id="other") as client:
        assert preview(client, view).status_code == 404


def test_public_clear_is_missing_but_malformed_ocr_is_not(app_settings, demo_factory, tmp_path):
    seed(
        demo_factory,
        tmp_path / "storage",
        REVIEW_SHEETS[0],
        {
            "raw_text": "unreadable OCR",
            "normalized_value": None,
            "value_qualifier": "none",
            "review_reasons": '["unparseable_numeric"]',
            "needs_review": True,
        },
    )
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        assert not preview(client, view).json()["mapping_complete"]
        edited = client.post(
            BASE + "/fields/" + FIELD,
            json={
                "expected_revision": view["revision"],
                "value": "",
                "unit": "m²/g",
            },
        )
        assert edited.status_code == 200, edited.text
        cleared = edited.json()
        assert cleared["fields"][0]["raw_text"] == "unreadable OCR"
        assert cleared["fields"][0]["missing_result"] is True
        confirmed = client.post(
            BASE + "/confirmations",
            json={
                "expected_revision": cleared["revision"],
                "expected_digest": cleared["digest"],
                "acknowledged": True,
            },
        )
        assert confirmed.status_code == 200, confirmed.text
        plan = preview(client, confirmed.json()).json()
        assert plan["mapping_complete"] and plan["omitted_field_ids"] == [FIELD]
        assert not any(c["column"] in {"M", "N"} for c in plan["cells"])
        assert preview(client, view).status_code == 409


@pytest.mark.parametrize("reasons", ['["unparseable_numeric","low_confidence"]', "{bad", "null"])
def test_blank_with_other_or_malformed_reasons_stays_blocked(
    app_settings, demo_factory, tmp_path, reasons
):
    seed(
        demo_factory,
        tmp_path / "storage",
        REVIEW_SHEETS[0],
        {
            "raw_text": "",
            "normalized_value": None,
            "value_qualifier": "none",
            "review_reasons": reasons,
            "needs_review": True,
        },
    )
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        response = preview(client, view)
        assert response.status_code == 200
        assert response.json()["issues"] == [
            {"code": "MEASUREMENT_REVIEW_REQUIRED", "field_id": FIELD}
        ]
