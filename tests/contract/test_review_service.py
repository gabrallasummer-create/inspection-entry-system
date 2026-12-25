"""Human edit transactions, version conflicts and evidence preservation in temporary DBs."""

import json

import pytest
from sqlalchemy import select

from src.application.review_service import ReviewError, ReviewService
from src.infrastructure.db.extraction_tables import ExtractedField
from src.infrastructure.db.review_tables import HumanReview, HumanReviewAudit
from tests.contract.test_evidence_query_api import page, seed_batch


@pytest.fixture
def review_world(demo_factory, tmp_path):
    seed_batch(demo_factory, tmp_path / "storage", batch_id="review", pages=(page(fields=({},)),))
    return ReviewService(demo_factory), demo_factory


def edit(service, **overrides):
    args = dict(
        batch_id="review",
        actor="fixture-user",
        trace_id="trace-review",
        expected_revision=0,
        field_id="review-page-1-field-0",
        value="0.125",
        unit="mm",
    )
    args.update(overrides)
    return service.edit_field(**args)


def test_edit_keeps_ocr_geometry_and_audits_both_values(review_world):
    service, factory = review_world
    result = edit(service)
    assert result["revision"] == 1 and not result["data_confirmed"]
    assert result["quality_release"] is False
    with factory() as session:
        field = session.get(ExtractedField, "review-page-1-field-0")
        assert field.normalized_value == "0.125"
        assert field.raw_text == "<0.05" and field.bbox_width is not None
        audit = session.scalars(select(HumanReviewAudit)).one()
        assert audit.actor == "fixture-user" and audit.trace_id == "trace-review"
        assert audit.edited_by_human is True
        assert json.loads(audit.before)["fields"][0]["normalized_value"] == "0.05"
        assert json.loads(audit.after)["fields"][0]["normalized_value"] == "0.125"


def test_stale_revision_does_not_overwrite_or_add_audit(review_world):
    service, factory = review_world
    edit(service)
    with pytest.raises(ReviewError, match="REVIEW_REVISION_CONFLICT"):
        edit(service, value="9")
    assert (
        service.read(batch_id="review", actor="fixture-user")["fields"][0]["normalized_value"]
        == "0.125"
    )
    with factory() as session:
        assert len(list(session.scalars(select(HumanReviewAudit)))) == 1


@pytest.mark.parametrize("value,unit", [("NaN", "mm"), ("1%", "ppm"), ("junk", "mm")])
def test_invalid_numeric_or_mismatched_units_never_change_data(review_world, value, unit):
    service, factory = review_world
    with pytest.raises(ReviewError):
        edit(service, value=value, unit=unit)
    with factory() as session:
        assert session.get(ExtractedField, "review-page-1-field-0").normalized_value == "0.05"
        assert session.get(HumanReview, "review") is None


def test_foreign_owner_cannot_read_or_edit(review_world):
    service, _factory = review_world
    with pytest.raises(ReviewError, match="BATCH_NOT_FOUND"):
        service.read(batch_id="review", actor="other-user")
    with pytest.raises(ReviewError, match="BATCH_NOT_FOUND"):
        edit(service, actor="other-user")


def test_audit_failure_rolls_back_field_and_revision(review_world, monkeypatch):
    service, factory = review_world

    def fail(*_args):
        raise RuntimeError("synthetic audit failure")

    monkeypatch.setattr(service, "_audit", fail)
    with pytest.raises(RuntimeError, match="synthetic audit failure"):
        edit(service)
    with factory() as session:
        assert session.get(ExtractedField, "review-page-1-field-0").normalized_value == "0.05"
        assert session.get(HumanReview, "review") is None
        assert list(session.scalars(select(HumanReviewAudit))) == []
