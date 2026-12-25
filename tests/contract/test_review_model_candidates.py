"""Read-only contract for model candidate evidence and review gates."""

from conftest import authenticated_client, seed_synthetic_model
from sqlalchemy import select

from src.infrastructure.db.extraction_tables import ExtractedField
from tests.contract.test_evidence_query_api import page, seed_batch

BASE = "/api/v1/batches/review/review/model-candidates"


def test_candidates_are_read_only_owner_scoped_and_report_empty_catalog(
    app_settings, demo_factory, tmp_path
):
    seed_batch(demo_factory, tmp_path / "storage", batch_id="review", pages=(page(fields=({},)),))
    with authenticated_client(app_settings) as client:
        before = client.get("/api/v1/batches/review/review").json()
        response = client.get(BASE)
        assert response.status_code == 200
        payload = response.json()
        assert payload["recognition_status"] == "empty_catalog"
        assert payload["pending_model"] is True
        assert payload["gate_reasons"]
        assert client.get("/api/v1/batches/review/review").json() == before
    with authenticated_client(app_settings, user_id="other-user") as client:
        assert client.get(BASE).status_code == 404
    with demo_factory() as session:
        field = session.scalar(
            select(ExtractedField).where(ExtractedField.id == "review-page-1-field-0")
        )
        assert field is not None


def test_catalog_candidates_and_low_confidence_evidence(app_settings, demo_factory, tmp_path):
    seed_synthetic_model(demo_factory, model_id="candidate", model_code="DEMO-A-500")
    seed_batch(
        demo_factory,
        tmp_path / "storage",
        batch_id="review",
        pages=(
            page(
                fields=(
                    {
                        "raw_text": "型号 DEMO-A-500",
                        "confidence": 0.2,
                        "needs_review": True,
                        "review_reasons": '["low_confidence"]',
                    },
                )
            ),
        ),
    )
    with authenticated_client(app_settings) as client:
        response = client.get(BASE)
        field_id = "review-page-1-field-0"
        edited = client.post(
            f"/api/v1/batches/review/review/fields/{field_id}",
            json={"expected_revision": 0, "value": "0.125", "unit": "mm"},
        )
        assert edited.status_code == 200, edited.text
        updated = client.get(BASE).json()
    assert response.status_code == 200
    payload = response.json()
    assert payload["candidates"][0]["model_code"] == "DEMO-A-500"
    assert payload["candidates"][0]["source_page_no"] == 1
    assert payload["low_confidence_fields"][0]["review_reasons"] == ["low_confidence"]
    assert any("待复核/低置信度" in reason for reason in payload["gate_reasons"])
    assert updated["low_confidence_fields"][0]["edited"] is True
