"""Owner-bound manual review candidates never create review or send state."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import seed_synthetic_model
from sqlalchemy import event, select

from src.application.manual_review_candidate import ManualReviewCandidateService
from src.application.manual_scan_service import ManualScanError, ManualScanService
from src.application.review_service import REVIEW_SHEETS
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.db.manual_scan_tables import ManualScanAudit, ManualScanDraft
from src.infrastructure.db.model_tables import ModelMaster
from src.infrastructure.db.review_tables import HumanReview, HumanWpsPlan
from tests.contract.test_manual_scan_draft import KEY, png
from tests.contract.test_manual_scan_fields import KEY_A, KEY_B, field, write


@pytest.fixture
def fixture(demo_db_path, demo_factory):
    demo_db_path.chmod(0o600)
    demo_db_path.parent.chmod(0o700)
    manual = ManualScanService(demo_factory.kw["bind"], demo_factory)
    draft = manual.create(actor="owner", trace_id="fixture", key=KEY, data=png())["draft_id"]
    seed_synthetic_model(demo_factory, model_id="model", model_code="DEMO-A-500")
    return manual, demo_factory, draft


def args(draft, **changes):
    return {
        "draft_id": draft,
        "actor": "owner",
        "expected_revision": 0,
        "model_id": "model",
        "target_sheet": REVIEW_SHEETS[0],
        "detection_date": "2026-01-15",
        "production_date": "2026-01-12",
        "batch_no": "batch-01",
        "package_no": "000123",
        "single_package_confirmed": True,
        "field_columns": {},
        **changes,
    }


def test_candidate_binds_explicit_inputs_and_never_creates_business_state(fixture):
    manual, factory, draft = fixture
    first = write(manual, draft, KEY_A, 0, field("surface", "0", "m²/g"))
    field_id = first["field_id"]
    svc = ManualReviewCandidateService(manual)
    request = args(draft, expected_revision=1, field_columns={field_id: "M"})
    result = svc.preview(**request)
    assert result == svc.preview(**request)
    assert result["identity"]["production_date"] == "2026-01-12"
    assert result["identity"]["detection_date"] == "2026-01-15"
    assert result["identity"]["package_no"] == "000123"
    assert result["fields"][0]["value"] == "0"
    assert result["fields"][0]["source"] == "manual"
    assert "confidence" not in result["fields"][0] and "provider" not in result["fields"][0]
    assert result["fields"][0]["bbox"] == {"x": 0.0, "y": 0.0, "width": 2.0, "height": 1.0}
    assert {i["code"] for i in result["issues"]} == {"STANDARD_SELECTION_UNVERIFIED"}
    assert not result["review_confirmed"] and not result["execution_eligible"]
    assert not result["quality_release"]
    assert len(result["candidate_digest"]) == 64
    with factory() as session:
        assert session.scalars(select(ScanBatch)).all() == []
        assert session.scalars(select(HumanReview)).all() == []
        assert session.scalars(select(HumanWpsPlan)).all() == []
        assert len(session.scalars(select(ManualScanAudit)).all()) == 2


def test_no_date_or_unit_inference_and_missing_result_is_not_zero(fixture):
    manual, _, draft = fixture
    first = write(manual, draft, KEY_A, 0, field("water", None, None))
    result = ManualReviewCandidateService(manual).preview(
        **args(
            draft, expected_revision=1, production_date=None, field_columns={first["field_id"]: "R"}
        )
    )
    codes = {i["code"] for i in result["issues"]}
    assert {
        "PRODUCTION_DATE_REQUIRED",
        "MISSING_RESULT_REQUIRES_REVIEW",
        "UNIT_CONFIRMATION_REQUIRED",
    } <= codes
    assert result["identity"]["production_date"] is None
    assert result["fields"][0]["value"] is None


@pytest.mark.parametrize("value", ["<0.05", "1±0.2", "1O", "NaN"])
def test_unparseable_or_qualified_manual_values_are_not_adopted(fixture, value):
    manual, _, draft = fixture
    first = write(manual, draft, KEY_A, 0, field("surface", value, "m²/g"))
    result = ManualReviewCandidateService(manual).preview(
        **args(draft, expected_revision=1, field_columns={first["field_id"]: "M"})
    )
    assert result["fields"][0]["value"] == value
    assert any(i["code"] == "MEASUREMENT_REVIEW_REQUIRED" for i in result["issues"])


def test_owner_revision_and_explicit_column_validation(fixture):
    manual, _, draft = fixture
    first = write(manual, draft, KEY_A, 0, field("surface", "1", "m²/g"))
    second = write(manual, draft, KEY_B, 1, field("surface2", "2", "m²/g"))
    svc = ManualReviewCandidateService(manual)
    cases = [
        (args(draft, actor="other", expected_revision=2), "MANUAL_NOT_FOUND"),
        (args(draft, expected_revision=1), "MANUAL_REVISION_CONFLICT"),
        (
            args(draft, expected_revision=2, field_columns={"foreign": "M"}),
            "MANUAL_CANDIDATE_MAPPING_INVALID",
        ),
        (
            args(draft, expected_revision=2, field_columns={first["field_id"]: "N"}),
            "MANUAL_CANDIDATE_MAPPING_INVALID",
        ),
        (
            args(
                draft,
                expected_revision=2,
                field_columns={first["field_id"]: "M", second["field_id"]: "M"},
            ),
            "MANUAL_CANDIDATE_MAPPING_INVALID",
        ),
        (args(draft, expected_revision=True), "MANUAL_REVISION_INVALID"),
        (args(draft, detection_date="2026-2-1"), "MANUAL_CANDIDATE_INVALID"),
    ]
    for request, code in cases:
        with pytest.raises(ManualScanError, match=code):
            svc.preview(**request)
    result = svc.preview(**args(draft, expected_revision=2))
    assert sum(i["code"] == "FIELD_MAPPING_REQUIRED" for i in result["issues"]) == 2


def test_model_must_be_explicit_enabled_matching_and_effective(fixture):
    manual, factory, draft = fixture
    svc = ManualReviewCandidateService(manual)
    for changes in (
        {"model_id": None},
        {"target_sheet": REVIEW_SHEETS[1]},
        {"detection_date": "2023-12-31"},
    ):
        result = svc.preview(**args(draft, **changes))
        assert any(i["code"] == "MODEL_IDENTITY_UNAVAILABLE" for i in result["issues"])
    first = svc.preview(**args(draft))
    with factory.begin() as session:
        model = session.get(ModelMaster, "model")
        model.status = "disabled"
    changed = svc.preview(**args(draft))
    assert changed["candidate_digest"] != first["candidate_digest"]
    assert any(i["code"] == "MODEL_IDENTITY_UNAVAILABLE" for i in changed["issues"])


def test_corrupt_image_and_audit_block_candidate(fixture):
    manual, factory, draft = fixture
    svc = ManualReviewCandidateService(manual)
    with factory.begin() as session:
        session.get(ManualScanDraft, draft).original_png = b"invalid"
    with pytest.raises(ManualScanError, match="MANUAL_IMAGE_CORRUPT"):
        svc.preview(**args(draft))


def test_candidate_uses_one_snapshot_during_concurrent_manual_and_model_change(fixture):
    manual, factory, draft = fixture
    engine = factory.kw["bind"]
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    triggered = []

    def after_draft(conn, cursor, statement, parameters, context, executemany):
        if "FROM manual_scan_audit" in statement and not triggered:
            triggered.append(True)

            def update():
                write(manual, draft, KEY_A, 0, field("new", "1", "um"))
                with factory.begin() as session:
                    session.get(ModelMaster, "model").status = "disabled"

            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(update).result(timeout=5)

    event.listen(engine, "before_cursor_execute", after_draft)
    try:
        result = ManualReviewCandidateService(manual).preview(**args(draft))
    finally:
        event.remove(engine, "before_cursor_execute", after_draft)
    assert triggered and result["draft_revision"] == 0 and result["fields"] == []
    assert result["model_context"]["status"] == "enabled"
    with pytest.raises(ManualScanError, match="MANUAL_REVISION_CONFLICT"):
        ManualReviewCandidateService(manual).preview(**args(draft))


def test_corrupt_audit_blocks_candidate(fixture):
    manual, factory, draft = fixture
    with factory.begin() as session:
        audit = session.scalar(select(ManualScanAudit).where(ManualScanAudit.draft_id == draft))
        audit.after = "{}"
    with pytest.raises(ManualScanError, match="MANUAL_AUDIT_CORRUPT"):
        ManualReviewCandidateService(manual).preview(**args(draft))


def test_standard_version_even_without_items_changes_digest(fixture):
    from datetime import date, datetime

    from src.infrastructure.db.judgment_tables import SpecVersion

    manual, factory, draft = fixture
    svc = ManualReviewCandidateService(manual)
    before = svc.preview(**args(draft))
    with factory.begin() as session:
        session.add(
            SpecVersion(
                id="version-id",
                spec_version="version-1",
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
    after = svc.preview(**args(draft))
    assert after["candidate_digest"] != before["candidate_digest"]
    assert after["standard_versions"][0]["spec_version"] == "version-1"
    assert any(i["code"] == "STANDARD_SELECTION_UNVERIFIED" for i in after["issues"])


def test_digest_binds_target_and_selected_column_metadata(fixture, monkeypatch):
    from dataclasses import replace

    from src.adapters.wps.legacy_preview_columns import PreviewColumn
    from src.application import manual_review_candidate as module

    manual, _, draft = fixture
    created = write(manual, draft, KEY_A, 0, field("surface", "1", "m²/g"))
    request = args(draft, expected_revision=1, field_columns={created["field_id"]: "M"})
    svc = ManualReviewCandidateService(manual)
    initial = svc.preview(**request)
    assert initial["target_context"]["sheet_id"] == "46"
    assert initial["column_context"] == [
        {"field_id": created["field_id"], "column": "M", "title": "比表面积", "unit": "m²/g"}
    ]
    monkeypatch.setattr(module, "FILE_ID", "different-fixture-file")
    different_file = svc.preview(**request)
    assert different_file["candidate_digest"] != initial["candidate_digest"]
    monkeypatch.setattr(module, "FILE_ID", initial["target_context"]["file_id"])
    changed_layouts = dict(module.LEGACY_LAYOUTS)
    changed_layouts[REVIEW_SHEETS[0]] = replace(changed_layouts[REVIEW_SHEETS[0]], sheet_id="999")
    monkeypatch.setattr(module, "LEGACY_LAYOUTS", changed_layouts)
    assert svc.preview(**request)["candidate_digest"] != initial["candidate_digest"]
    monkeypatch.undo()
    original = module.preview_columns
    monkeypatch.setattr(
        module,
        "preview_columns",
        lambda sheet: tuple(
            PreviewColumn(c.column, "changed title", c.unit) if c.column == "M" else c
            for c in original(sheet)
        ),
    )
    assert svc.preview(**request)["candidate_digest"] != initial["candidate_digest"]
    monkeypatch.setattr(
        module,
        "preview_columns",
        lambda sheet: tuple(
            PreviewColumn(c.column, c.title, "changed-unit") if c.column == "M" else c
            for c in original(sheet)
        ),
    )
    unit_changed = svc.preview(**request)
    assert unit_changed["candidate_digest"] != initial["candidate_digest"]
    assert any(i["code"] == "UNIT_CONFIRMATION_REQUIRED" for i in unit_changed["issues"])


def test_catalog_keeps_one_snapshot_during_concurrent_draft_and_model_change(fixture):
    manual, factory, draft = fixture
    engine = factory.kw["bind"]
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    triggered = []

    def after_draft(conn, cursor, statement, parameters, context, executemany):
        if "FROM manual_scan_audit" in statement and not triggered:
            triggered.append(True)

            def update():
                write(manual, draft, KEY_A, 0, field("new", "1", "um"))
                with factory.begin() as session:
                    session.get(ModelMaster, "model").status = "disabled"

            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(update).result(timeout=5)

    event.listen(engine, "before_cursor_execute", after_draft)
    try:
        result = ManualReviewCandidateService(manual).catalog(draft_id=draft, actor="owner")
    finally:
        event.remove(engine, "before_cursor_execute", after_draft)
    assert triggered and result["draft_revision"] == 0
    assert [model["model_id"] for model in result["models"]] == ["model"]
    current = ManualReviewCandidateService(manual).catalog(draft_id=draft, actor="owner")
    assert current["draft_revision"] == 1 and current["models"] == []
