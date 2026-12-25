"""Synthetic operator standards: unknown dates, overlap, dual basis and audit."""

from decimal import Decimal

import pytest
from conftest import authenticated_client
from sqlalchemy import select

from src.application.spec_codec import CriterionPayload, decode_criterion
from src.domain.extraction.types import NumericValue
from src.domain.judgment.engine import evaluate
from src.domain.judgment.types import (
    CompareTarget,
    JudgmentPolicy,
    Measurement,
    RuleStatus,
    StandardKind,
)
from src.domain.judgment.types import (
    SpecItem as DomainSpecItem,
)
from src.infrastructure.db.judgment_tables import SpecItem, SpecVersion
from src.infrastructure.db.review_tables import HumanReviewAudit, HumanStandardDraft
from tests.contract.test_review_http import BASE, seed


def proposal(
    *, revision=0, start="2026-01-01", semantic="measurement", field="outer_diameter", unit="mm"
):
    return {
        "expected_revision": revision,
        "model_id": "explicit-model",
        "version_name": "synthetic-v1",
        "effective_from": start,
        "effective_to": "2026-02-01" if start else None,
        "items": [
            {
                "field_code": field,
                "item_name": "Synthetic test limit",
                "standard_kind": kind,
                "semantic": semantic,
                "unit": unit,
                "lower": "24.5",
                "upper": "25",
                "lower_closed": True,
                "upper_closed": True,
            }
            for kind in ("customer", "internal")
        ],
    }


def test_unknown_date_stays_draft_and_never_becomes_effective(app_settings, demo_factory, tmp_path):
    seed(demo_factory, tmp_path / "storage", "示例DEMO-A-500")
    with authenticated_client(app_settings) as client:
        saved = client.post(BASE + "/standards", json=proposal(start=None))
        assert saved.status_code == 200, saved.text
        draft = saved.json()
        assert draft["effective_from"] is None and draft["status"] == "draft"
        refused = client.post(
            BASE + f"/standards/{draft['draft_id']}/publish", json={"expected_revision": 1}
        )
        assert (
            refused.status_code == 409
            and refused.json()["code"] == "STANDARD_EFFECTIVE_DATE_REQUIRED"
        )
    with demo_factory() as session:
        assert session.scalars(select(SpecVersion)).all() == []
        assert session.scalars(select(HumanStandardDraft)).one().owner_user_id == "fixture-user"


def test_operator_publishes_explicit_dates_and_overlap_refuses_without_overwrite(
    app_settings, demo_factory, tmp_path
):
    seed(demo_factory, tmp_path / "storage", "示例DEMO-A-500")
    with authenticated_client(app_settings) as client:
        draft = client.post(BASE + "/standards", json=proposal()).json()
        published = client.post(
            BASE + f"/standards/{draft['draft_id']}/publish", json={"expected_revision": 1}
        )
        assert published.status_code == 200, published.text
        assert published.json()["status"] == "effective"
        duplicate = client.post(BASE + "/standards", json=proposal(revision=2)).json()
        refused = client.post(
            BASE + f"/standards/{duplicate['draft_id']}/publish", json={"expected_revision": 3}
        )
        assert refused.status_code == 409 and refused.json()["code"] == "STANDARD_VERSION_OVERLAP"
    with demo_factory() as session:
        version = session.scalars(select(SpecVersion)).one()
        assert version.published_by == "fixture-user"
        assert version.effective_from.isoformat() == "2026-01-01"
        assert len(session.scalars(select(SpecItem)).all()) == 2
        assert [
            a.action
            for a in session.scalars(select(HumanReviewAudit).order_by(HumanReviewAudit.revision))
        ] == ["save_standard_draft", "publish_standard", "save_standard_draft"]


def test_incomplete_dual_standard_and_invalid_moisture_cannot_be_published(
    app_settings, demo_factory, tmp_path
):
    seed(demo_factory, tmp_path / "storage", "示例DEMO-A-500")
    moisture_no_upper = proposal(revision=1, semantic="moisture", field="moisture", unit="%")
    for item in moisture_no_upper["items"]:
        item["lower"] = "0"
        item["upper"] = None
    with authenticated_client(app_settings) as client:
        for revision, body, status, code in (
            (
                0,
                proposal(semantic="moisture", field="moisture", unit="ppm"),
                422,
                "STANDARD_UNIT_CONFLICT",
            ),
            (
                1,
                moisture_no_upper,
                409,
                "STANDARD_BOUNDS_REQUIRED",
            ),
            (
                2,
                {**proposal(revision=2), "items": proposal()["items"][:1]},
                409,
                "DUAL_STANDARD_REQUIRED",
            ),
        ):
            draft = client.post(BASE + "/standards", json=body).json()
            response = client.post(
                BASE + f"/standards/{draft['draft_id']}/publish",
                json={"expected_revision": revision + 1},
            )
            assert response.status_code == status and response.json()["code"] == code
    with demo_factory() as session:
        assert session.scalars(select(SpecVersion)).all() == []


def test_confirmed_moisture_percent_standard_publishes_and_evaluates(
    app_settings, demo_factory, tmp_path
):
    seed(demo_factory, tmp_path / "storage", "示例DEMO-A-500")
    body = proposal(start="2026-06-17", semantic="moisture", field="moisture", unit="%")
    body["effective_to"] = None
    for item in body["items"]:
        item["lower"] = None
        item["upper"] = "0.10"
        item["upper_closed"] = True
    with authenticated_client(app_settings) as client:
        draft = client.post(BASE + "/standards", json=body).json()
        response = client.post(
            BASE + f"/standards/{draft['draft_id']}/publish",
            json={"expected_revision": 1},
        )
        assert response.status_code == 200, response.text
        version_id = response.json()["spec_version"]
    policy = JudgmentPolicy(
        minor_band_width_ratio=Decimal("0.20"),
        formula_precision=28,
        unit_table={"%": Decimal("0.01")},
        unit_dimensions={"%": "ratio"},
    )
    with demo_factory() as session:
        rows = list(
            session.scalars(select(SpecItem).where(SpecItem.spec_version == version_id)).all()
        )
        assert len(rows) == 2
        customer = next(r for r in rows if r.standard_kind == "customer")
        spec = DomainSpecItem(
            spec_item_id=customer.spec_item_id,
            spec_version=customer.spec_version,
            standard_kind=StandardKind.CUSTOMER,
            item_code=customer.item_code,
            item_name=customer.item_name,
            unit=customer.unit,
            is_ctq=customer.is_ctq,
            compare_target=CompareTarget.MEASURED,
            criterion=decode_criterion(
                CriterionPayload(
                    customer.criterion_type, customer.criterion_payload, customer.criterion_digest
                )
            ),
        )
        for reading, expected in (
            ("0.08", RuleStatus.PASS),
            ("0.10", RuleStatus.PASS),
            ("0.11", RuleStatus.FAIL),
        ):
            verdict = evaluate(
                Measurement(
                    field_name="moisture",
                    raw_text=reading,
                    numeric=NumericValue(raw_text=reading, value=Decimal(reading), unit="%"),
                ),
                spec,
                policy=policy,
            )
            assert verdict.status is expected


def test_surface_area_customer_formula_uses_reported_but_internal_uses_measured(
    app_settings, demo_factory, tmp_path
):
    seed(demo_factory, tmp_path / "storage", "示例DEMO-A-500")
    with authenticated_client(app_settings) as client:
        draft = client.post(
            BASE + "/standards",
            json=proposal(semantic="specific_surface_area", field="surface_area", unit="m2/g"),
        ).json()
        response = client.post(
            BASE + f"/standards/{draft['draft_id']}/publish", json={"expected_revision": 1}
        )
        assert response.status_code == 200, response.text
    # Existing pure kernel and lossless codec, not a second comparison implementation.
    policy = JudgmentPolicy(
        minor_band_width_ratio=Decimal("0.20"),
        formula_precision=28,
        unit_table={"m2/g": Decimal("1")},
        unit_dimensions={"m2/g": "specific_surface_area"},
    )
    measurement = Measurement(
        "surface_area",
        "25.2",
        numeric=NumericValue("25.2", Decimal("25.2"), "m2/g"),
        variables={"surface_area": Decimal("25.2")},
    )
    with demo_factory() as session:
        results = {}
        for row in session.scalars(select(SpecItem)):
            spec = DomainSpecItem(
                row.spec_item_id,
                row.spec_version,
                StandardKind(row.standard_kind),
                row.item_code,
                row.item_name,
                row.unit,
                row.is_ctq,
                CompareTarget(row.compare_target),
                decode_criterion(
                    CriterionPayload(
                        row.criterion_type, row.criterion_payload, row.criterion_digest
                    )
                ),
            )
            results[row.standard_kind] = evaluate(measurement, spec, policy=policy)
        assert results["customer"].status == RuleStatus.PASS
        assert results["customer"].measured == Decimal("24.7")
        assert results["internal"].status == RuleStatus.FAIL
        assert results["internal"].measured == Decimal("25.2")


def test_explicit_end_date_preserves_old_version_and_unblocks_new_window(
    app_settings, demo_factory, tmp_path
):
    seed(demo_factory, tmp_path / "storage", "示例DEMO-A-500")
    with authenticated_client(app_settings) as client:
        first = client.post(BASE + "/standards", json={**proposal(), "effective_to": None}).json()
        first = client.post(
            BASE + f"/standards/{first['draft_id']}/publish", json={"expected_revision": 1}
        ).json()
        catalog = client.get(BASE + "/standards/catalog")
        assert catalog.status_code == 200 and catalog.json()[0]["effective_to"] is None
        second = client.post(
            BASE + "/standards",
            json={
                **proposal(revision=2, start="2026-02-01"),
                "effective_to": None,
                "version_name": "synthetic-v2",
            },
        ).json()
        overlap = client.post(
            BASE + f"/standards/{second['draft_id']}/publish", json={"expected_revision": 3}
        )
        assert overlap.status_code == 409
        endpoint = BASE + f"/standards/versions/{first['spec_version']}/end"
        closed = client.post(
            endpoint,
            json={
                "expected_revision": 3,
                "effective_to": "2026-02-01",
                "expected_effective_to": None,
            },
        )
        assert closed.status_code == 200, closed.text
        stale = client.post(
            endpoint,
            json={
                "expected_revision": 4,
                "effective_to": "2026-01-20",
                "expected_effective_to": None,
            },
        )
        assert stale.status_code == 409 and stale.json()["code"] == "STANDARD_VERSION_CHANGED"
        second = client.post(
            BASE + f"/standards/{second['draft_id']}/publish", json={"expected_revision": 4}
        )
        assert second.status_code == 200, second.text
    with demo_factory() as session:
        versions = session.scalars(select(SpecVersion).order_by(SpecVersion.effective_from)).all()
        assert len(versions) == 2
        assert versions[0].spec_version == first["spec_version"]
        assert versions[0].effective_to == versions[1].effective_from
        assert len(session.scalars(select(SpecItem)).all()) == 4
        audits = session.scalars(
            select(HumanReviewAudit).where(HumanReviewAudit.action == "end_standard_version")
        ).all()
        assert len(audits) == 1 and audits[0].edited_by_human


def test_m6_http_judgment_reuses_persisted_engine_and_rejects_stale_review(
    app_settings, demo_factory, tmp_path
):
    seed(demo_factory, tmp_path / "storage", "示例DEMO-A-500")
    with authenticated_client(app_settings) as client:
        draft = client.post(BASE + "/standards", json=proposal()).json()
        published = client.post(
            BASE + f"/standards/{draft['draft_id']}/publish", json={"expected_revision": 1}
        )
        assert published.status_code == 200, published.text
        identity = client.post(
            BASE + "/identity",
            json={
                "expected_revision": 2,
                "model_id": "explicit-model",
                "target_sheet": "示例DEMO-A-500",
                "detection_date": "2026-01-15",
                "batch_no": "synthetic-batch",
                "package_no": "synthetic-package",
            },
        )
        assert identity.status_code == 200, identity.text
        view = identity.json()
        request = {"expected_revision": view["revision"], "expected_digest": view["digest"]}
        result = client.post(BASE + "/judgments", json=request)
        assert result.status_code == 200, result.text
        assert result.json()["run_id"]
        history = client.get("/api/v1/batches/review/judgments/runs").json()
        assert len(history["runs"]) == 1
        assert history["runs"][0]["run_id"] == result.json()["run_id"]
        changed = client.post(
            BASE + "/fields/review-page-1-field-0",
            json={
                "expected_revision": view["revision"],
                "value": "24.8",
                "unit": "mm",
            },
        )
        assert changed.status_code == 200, changed.text
        stale = client.post(BASE + "/judgments", json=request)
        assert stale.status_code == 409 and stale.json()["code"] == "REVIEW_DIGEST_CHANGED"
        assert len(client.get("/api/v1/batches/review/judgments/runs").json()["runs"]) == 1


def test_m6_surface_area_http_keeps_customer_reported_and_internal_measured(
    app_settings, demo_factory, tmp_path
):
    from src.infrastructure.db.extraction_tables import ExtractedField

    seed(demo_factory, tmp_path / "storage", "示例DEMO-A-500")
    with demo_factory.begin() as session:
        field = session.get(ExtractedField, "review-page-1-field-0")
        field.field_name = "surface_area"
    with authenticated_client(app_settings) as client:
        draft = client.post(
            BASE + "/standards",
            json=proposal(semantic="specific_surface_area", field="surface_area", unit="m2/g"),
        ).json()
        assert (
            client.post(
                BASE + f"/standards/{draft['draft_id']}/publish", json={"expected_revision": 1}
            ).status_code
            == 200
        )
        identity = client.post(
            BASE + "/identity",
            json={
                "expected_revision": 2,
                "model_id": "explicit-model",
                "target_sheet": "示例DEMO-A-500",
                "detection_date": "2026-01-15",
                "batch_no": "synthetic-batch",
                "package_no": "synthetic-package",
            },
        )
        assert identity.status_code == 200, identity.text
        edited = client.post(
            BASE + "/fields/review-page-1-field-0",
            json={
                "expected_revision": 3,
                "value": "25.2",
                "unit": "m2/g",
            },
        )
        assert edited.status_code == 200, edited.text
        view = edited.json()
        judged = client.post(
            BASE + "/judgments",
            json={
                "expected_revision": view["revision"],
                "expected_digest": view["digest"],
            },
        )
        assert judged.status_code == 200, judged.text
        items = judged.json()["records"][0]["items"]
        by_kind = {item["standard_kind"]: item for item in items}
        assert by_kind["customer"]["measured"] == "24.7"
        assert by_kind["customer"]["status"] == "pass"
        assert by_kind["internal"]["measured"] == "25.2"
        assert by_kind["internal"]["status"] == "fail"
        # Export the same explicitly bound transformation, preserving measured data.
        from src.adapters.wps.sync_log import create_wps_sync_tables
        from src.application.review_mock_write import ReviewMockWriteService
        from src.application.review_service import ReviewError, ReviewService

        with demo_factory() as session:
            create_wps_sync_tables(session.get_bind())
        confirmed = client.post(
            BASE + "/confirmations",
            json={
                "expected_revision": view["revision"],
                "expected_digest": view["digest"],
                "acknowledged": True,
            },
        ).json()
        root = tmp_path / "derived-mock"
        writer = ReviewMockWriteService(demo_factory, ReviewService(demo_factory), root)
        args = dict(
            batch_id="review",
            actor="fixture-user",
            expected_revision=confirmed["revision"],
            expected_digest=confirmed["digest"],
        )
        report = writer.write(**args)
        assert report.status.value == "CONFIRMED_WRITTEN"
        import json

        import pytest

        stored = json.loads(next(root.glob("*.json")).read_text())["rows"][0]["values"]
        assert stored["measurement:surface_area"] == "25.2"
        assert stored["reported:surface_area"] == "24.7"
        assert stored["derivation:surface_area"] == "surface_area - 0.5"
        assert stored["derivation_spec:surface_area"] == judged.json()["spec_version"]
        # Another operator changing the effective standard must invalidate confirmation,
        # even when the local review revision itself has not changed.
        with demo_factory.begin() as session:
            version = session.scalars(select(SpecVersion)).one()
            version.status = "retired"
        with pytest.raises(ReviewError, match="REVIEW_DIGEST_CHANGED"):
            writer.write(**args)


def test_confirmed_data_mock_write_does_not_require_quality_pass_and_is_idempotent(
    app_settings, demo_factory, tmp_path
):
    from src.application.review_mock_write import ReviewMockWriteService
    from src.application.review_service import ReviewService

    seed(demo_factory, tmp_path / "storage", "示例DEMO-A-500")
    with authenticated_client(app_settings) as client:
        identity = client.post(
            BASE + "/identity",
            json={
                "expected_revision": 0,
                "model_id": "explicit-model",
                "target_sheet": "示例DEMO-A-500",
                "detection_date": "2026-01-15",
                "batch_no": "synthetic-batch",
                "package_no": "synthetic-package",
            },
        ).json()
        confirmed = client.post(
            BASE + "/confirmations",
            json={
                "expected_revision": 1,
                "expected_digest": identity["digest"],
                "acknowledged": True,
            },
        )
        assert confirmed.status_code == 200, confirmed.text
        view = confirmed.json()
    from src.adapters.wps.sync_log import create_wps_sync_tables

    with demo_factory() as session:
        create_wps_sync_tables(session.get_bind())
    writer = ReviewMockWriteService(
        demo_factory, ReviewService(demo_factory), tmp_path / "mock-target"
    )
    args = dict(
        batch_id="review",
        actor="fixture-user",
        expected_revision=view["revision"],
        expected_digest=view["digest"],
    )
    first = writer.write(**args)
    assert first.status.value == "CONFIRMED_WRITTEN", first
    second = writer.write(**args)
    assert second.status == first.status
    assert second.operation_key == first.operation_key
    assert second.target_rows == 1 and second.write_calls == 1


@pytest.mark.parametrize(
    ("field_code", "standard_unit", "reading_unit", "value"),
    [
        ("sieve_copper", "ppb", "ppm", "0.0248"),
        ("sieve_copper", "ppb", "ppb", "24.8"),
        ("specific_charge", "mAh/g", "mAh/g", "24.8"),
    ],
)
def test_packaging_standard_units_are_judged_in_workbench(
    app_settings, demo_factory, tmp_path, field_code, standard_unit, reading_unit, value
):
    from src.infrastructure.db.extraction_tables import ExtractedField

    seed(demo_factory, tmp_path / "storage", "示例DEMO-A-500")
    with demo_factory.begin() as session:
        field = session.get(ExtractedField, "review-page-1-field-0")
        field.field_name = field_code
    with authenticated_client(app_settings) as client:
        draft = client.post(
            BASE + "/standards", json=proposal(field=field_code, unit=standard_unit)
        )
        assert draft.status_code == 200, draft.text
        publish = client.post(
            BASE + f"/standards/{draft.json()['draft_id']}/publish",
            json={"expected_revision": 1},
        )
        assert publish.status_code == 200, publish.text
        identity = client.post(
            BASE + "/identity",
            json={
                "expected_revision": 2,
                "model_id": "explicit-model",
                "target_sheet": "示例DEMO-A-500",
                "detection_date": "2026-01-15",
                "batch_no": "synthetic-batch",
                "package_no": "synthetic-package",
            },
        )
        assert identity.status_code == 200, identity.text
        edit = client.post(
            BASE + "/fields/review-page-1-field-0",
            json={"expected_revision": 3, "value": value, "unit": reading_unit},
        )
        assert edit.status_code == 200, edit.text
        view = edit.json()
        judged = client.post(
            BASE + "/judgments",
            json={
                "expected_revision": view["revision"],
                "expected_digest": view["digest"],
            },
        )
        assert judged.status_code == 200, judged.text
        results = judged.json()["records"][0]["items"]
        assert {item["standard_kind"] for item in results} == {"customer", "internal"}
        assert all(
            item["status"] == "pass" and Decimal(item["measured"]) == Decimal("24.8")
            for item in results
        )


@pytest.mark.parametrize(
    ("units", "semantic", "expected_code"),
    [
        (("unknown-unit", "mm"), "measurement", "STANDARD_UNIT_UNSUPPORTED"),
        (("mm", "ppm"), "measurement", "STANDARD_UNIT_CONFLICT"),
        (("mm", "cm"), "specific_surface_area", "STANDARD_UNIT_CONFLICT"),
    ],
)
def test_publish_rejects_unusable_standard_units_without_consuming_draft(
    app_settings, demo_factory, tmp_path, units, semantic, expected_code
):
    seed(demo_factory, tmp_path / "storage", "示例DEMO-A-500")
    with authenticated_client(app_settings) as client:
        body = proposal(unit=units[0], semantic=semantic)
        body["items"][1]["unit"] = units[1]
        saved = client.post(BASE + "/standards", json=body)
        assert saved.status_code == 200, saved.text
        draft = saved.json()
        publish = client.post(
            BASE + f"/standards/{draft['draft_id']}/publish", json={"expected_revision": 1}
        )
        assert publish.status_code == 422, publish.text
        assert publish.json()["code"] == expected_code
        assert client.get(BASE).json()["revision"] == 1
        listing = client.get(BASE + "/standards").json()
        assert any(
            item["draft_id"] == draft["draft_id"] and item["status"] == "draft" for item in listing
        )

    with demo_factory() as session:
        assert list(session.scalars(select(SpecVersion))) == []
        assert [row.action for row in session.scalars(select(HumanReviewAudit))] == [
            "save_standard_draft"
        ]


def test_publish_accepts_units_with_equivalent_physical_dimensions(
    app_settings, demo_factory, tmp_path
):
    seed(demo_factory, tmp_path / "storage", "示例DEMO-A-500")
    with authenticated_client(app_settings) as client:
        body = proposal()
        body["items"][1]["unit"] = "cm"
        saved = client.post(BASE + "/standards", json=body)
        assert saved.status_code == 200, saved.text
        published = client.post(
            BASE + f"/standards/{saved.json()['draft_id']}/publish", json={"expected_revision": 1}
        )
        assert published.status_code == 200, published.text
