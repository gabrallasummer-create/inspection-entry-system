"""A3-T19 / T32 / T33 / T34: what the entry says when the pipeline does not succeed.

Every case here injects a *real* failure into a collaborator (the storage adapter, the
control-write CAS, the business commit) and then asserts two things that are easy to get
wrong separately:

* the HTTP answer — the code, and above all that it never claims a success it did not get;
* the **actual database row** — read back through a fresh session, because "the response
  said 500" and "the control row is still ``uploaded``" are different claims.

The preprocess stage of the frozen service has no ``try/except``, so a storage error there
escapes ``ingest()`` entirely: the batch is left mid-flight and the only honest answer is
"terminal state unconfirmed, needs recovery" — never "failed", never "retry fixes it".
"""

import base64

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.application.ingestion_service import (
    IngestionControlError,
    IngestionOutcome,
    IngestionService,
)
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.ocr.synthetic_pages import page_bytes
from src.infrastructure.storage.local_storage import LocalStorage, StorageError
from tests.conftest import seed_synthetic_model

DETECTION_DATE = "2026-01-15"
PAGE_1 = "SYNTHETIC-PAGE-1"
UPLOADS_URL = "/api/v1/uploads"

STATUS_UPLOADED = "uploaded"
STAGE_LOAD = "load"
STAGE_PERSIST = "persist"


def _b64(key: str = PAGE_1) -> str:
    return base64.b64encode(page_bytes(key)).decode("ascii")


def _post(client, *, detection_date: str = DETECTION_DATE):
    return client.post(
        UPLOADS_URL,
        json={
            "detection_date": detection_date,
            "pages": [{"file_name": "synthetic-page-1.png", "data_base64": _b64()}],
        },
    )


def _status_of(db_path, batch_id: str) -> str | None:
    """Read the control row back through a *fresh* connection, never the app's engine."""
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with Session(engine) as session:
            row = session.scalar(select(ScanBatch).where(ScanBatch.id == batch_id))
            return None if row is None else row.status
    finally:
        engine.dispose()


def _only_batch_id(db_path) -> str:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with Session(engine) as session:
            return str(session.scalars(select(ScanBatch.id)).one())
    finally:
        engine.dispose()


# -- A3-T32 -------------------------------------------------------------------------


def test_t32_write_derived_failure_leaves_the_row_at_uploaded_and_says_unconfirmed(
    api_client, demo_factory, app_settings, demo_db_path, monkeypatch
):
    """The preprocess stage has no guard: the error escapes ``ingest()`` (scope §5.9)."""
    seed_synthetic_model(demo_factory, templates=("field_1",))

    def boom(self, *args, **kwargs):
        raise OSError("no space left on device (injected)")

    monkeypatch.setattr(LocalStorage, "write_derived", boom)

    response = _post(api_client)

    assert response.status_code == 500, response.text
    body = response.json()
    assert body["code"] == "TERMINAL_STATE_UNCONFIRMED"
    # Never claim the batch "failed" — the control write that would say so never ran.
    assert "失败" not in body["message"] or "终态未确认" in body["message"]
    assert body.get("status") in (None, "")

    batch_id = _only_batch_id(demo_db_path)
    assert _status_of(demo_db_path, batch_id) == STATUS_UPLOADED, (
        "the control row must still read uploaded, not failed"
    )


def test_t32_reusing_a_batch_that_died_mid_flight_never_reports_success(
    api_client, demo_factory, app_settings, demo_db_path, monkeypatch
):
    """Re-uploading the same content must report the reuse, not a completed run."""

    def boom(self, *args, **kwargs):
        raise OSError("no space left on device (injected)")

    monkeypatch.setattr(LocalStorage, "write_derived", boom)
    assert _post(api_client).status_code == 500
    monkeypatch.undo()

    again = _post(api_client)

    # A reuse is 200, never the 201 a freshly created batch earns.
    assert again.status_code == 200, again.text
    body = again.json()
    assert body["reused"] is True
    assert body["status"] == STATUS_UPLOADED, "nothing ever completed for this batch"
    assert body["batch_id"] == _only_batch_id(demo_db_path)


# -- A3-T33 -------------------------------------------------------------------------


def test_t33a_control_write_failure_is_500_and_does_not_claim_failed(
    api_client, demo_factory, app_settings, demo_db_path, monkeypatch
):
    """When even recording the failure fails, the terminal state is unknown (§5.8)."""
    seed_synthetic_model(demo_factory, templates=("field_1",))

    def storage_boom(self, *args, **kwargs):
        raise StorageError("injected storage refusal")

    def cas_boom(self, *args, **kwargs):
        raise IngestionControlError("failure control write failed (injected)")

    # A stage error makes the pipeline try to record a failure; that record then fails.
    monkeypatch.setattr(LocalStorage, "write_orig", storage_boom)
    monkeypatch.setattr(IngestionService, "cas_status", cas_boom)

    response = _post(api_client)

    assert response.status_code == 500, response.text
    assert response.json()["code"] == "CONTROL_WRITE_FAILED"
    batch_id = _only_batch_id(demo_db_path)
    assert _status_of(demo_db_path, batch_id) == STATUS_UPLOADED


def test_t33b_business_persist_failure_is_a_recorded_failure_not_a_500(
    api_client, demo_factory, app_settings, demo_db_path, monkeypatch
):
    """A business-commit failure is inside the pipeline: it is recorded, so 200 + failed."""
    seed_synthetic_model(demo_factory, templates=("field_1",))

    def commit_boom(self, *args, **kwargs):
        raise SQLAlchemyError("injected business commit failure")

    monkeypatch.setattr(IngestionService, "commit_success", commit_boom)

    response = _post(api_client)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert body["failed_stage"] == STAGE_PERSIST
    assert body["failure_reason"]
    # The failure really was written by the control transaction, not just reported.
    assert _status_of(demo_db_path, body["batch_id"]) == "failed"


def test_t33c_stage_error_is_a_recorded_failure_with_its_stage(
    api_client, demo_factory, app_settings, demo_db_path, monkeypatch
):
    """A guarded stage error names the stage and is persisted as ``failed``."""
    seed_synthetic_model(demo_factory, templates=("field_1",))

    def storage_boom(self, *args, **kwargs):
        raise StorageError("injected storage refusal")

    monkeypatch.setattr(LocalStorage, "write_orig", storage_boom)

    response = _post(api_client)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert body["failed_stage"] == STAGE_LOAD
    assert _status_of(demo_db_path, body["batch_id"]) == "failed"


# -- A3-T34 -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reason,expected_status,expected_code",
    [
        ("unsupported_input", 415, "UNSUPPORTED_INPUT"),
        ("bad_extension", 415, "UNSUPPORTED_INPUT"),
        ("file_too_large", 413, "FILE_TOO_LARGE"),
        ("page_count_exceeded", 413, "PAGE_COUNT_EXCEEDED"),
        ("empty_bundle", 400, "UPLOAD_EMPTY"),
        ("duplicate_page_no", 400, "INVALID_PAGE_NUMBERING"),
    ],
)
def test_t34_outcome_without_batch_or_status_is_mapped_to_4xx(
    api_client, monkeypatch, reason, expected_status, expected_code
):
    """``prepare()`` turns a ``BundleError`` into ``Outcome(None, None)`` — never a 201."""
    monkeypatch.setattr(
        IngestionService,
        "prepare",
        lambda self, request: IngestionOutcome(failed_stage=STAGE_LOAD, failure_reason=reason),
    )

    response = _post(api_client)

    assert response.status_code == expected_status, response.text
    assert response.json()["code"] == expected_code
    assert response.json()["request_trace_id"]


def test_t34_unmappable_refusal_still_never_returns_201(api_client, monkeypatch):
    """An unknown refusal reason degrades to 400, never to a success status."""
    monkeypatch.setattr(
        IngestionService,
        "prepare",
        lambda self, request: IngestionOutcome(failed_stage=STAGE_LOAD, failure_reason=None),
    )

    response = _post(api_client)

    assert response.status_code == 400
    assert response.json()["code"] == "UPLOAD_REJECTED"


def test_t34_ownership_lost_is_not_reported_as_created(api_client, monkeypatch):
    """``status=None`` with a batch id is the ownership-lost window, not a success."""
    captured: dict[str, object] = {}

    def fake_prepare(self, request):
        captured["batch_id"] = "batch-owned-by-someone-else"
        return IngestionOutcome(
            batch_id="batch-owned-by-someone-else", status=None, failure_reason="ownership_lost"
        )

    monkeypatch.setattr(IngestionService, "prepare", fake_prepare)

    response = _post(api_client)

    assert response.status_code == 500, response.text
    assert response.json()["code"] == "TERMINAL_STATE_UNCONFIRMED"


# -- A3-T19 -------------------------------------------------------------------------


def test_t19_orchestration_failure_is_reported_not_masked(
    api_client, demo_factory, app_settings, demo_db_path, monkeypatch
):
    """A3-T19: the UI has to be able to show "<failed_stage>: <failure_reason>"."""
    seed_synthetic_model(demo_factory, templates=("field_1",))

    def commit_boom(self, *args, **kwargs):
        raise SQLAlchemyError("injected business commit failure")

    monkeypatch.setattr(IngestionService, "commit_success", commit_boom)

    response = _post(api_client)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert body["failed_stage"], "a masked failure would arrive with an empty stage"
    assert body["failure_reason"], "a masked failure would arrive with an empty reason"
    assert body["pages"] == [] or body["pages"][0]["field_count"] == 0


def test_failure_answers_never_leak_the_ownership_token_or_paths(
    api_client, demo_factory, app_settings, monkeypatch
):
    """A3-T17 on the failure paths too: refusals are sanitised like everything else."""

    def boom(self, *args, **kwargs):
        raise OSError("/Users/someone/secret-storage/derived/1.png: permission denied")

    monkeypatch.setattr(LocalStorage, "write_derived", boom)

    response = _post(api_client)

    assert response.status_code == 500
    text = response.text
    assert "attempt_token" not in text
    assert "/Users/" not in text
    assert "permission denied" not in text
