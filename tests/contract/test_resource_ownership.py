"""U3 owner isolation. Synthetic data and temporary SQLite only."""

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from hashlib import sha256

import pytest
from fastapi import Request
from sqlalchemy import event, select, text

from src.api.auth_context import Principal
from src.api.deps import current_principal
from src.api.errors import ApiError
from src.application.ingestion_service import RETRYABLE_REASONS, IngestionRequest, PageInput
from src.application.resource_ownership import ResourceOwnershipService, validate_owner_user_id
from src.infrastructure.db.extraction_tables import ScanBatch, ScanDocument
from src.infrastructure.ocr.synthetic_pages import lookup_by_digest, page_bytes
from tests.conftest import authenticated_client, seed_synthetic_model

KEY = "SYNTHETIC-PAGE-1"
DAY = "2026-01-15"


def payload():
    return {
        "detection_date": DAY,
        "pages": [
            {"file_name": "page.png", "data_base64": base64.b64encode(page_bytes(KEY)).decode()}
        ],
    }


def request_for(owner):
    data = page_bytes(KEY)
    page = lookup_by_digest(sha256(data).hexdigest())
    assert page is not None
    return IngestionRequest(
        pages=(PageInput(1, data, page.extension, page.key, page.width, page.height),),
        file_name="page.png",
        uploaded_by="internal-fixture",
        owner_user_id=owner,
        detection_date=date.fromisoformat(DAY),
        detection_date_source="manual",
    )


def insert_batch(factory, key, owner, identity=None):
    now = datetime(2026, 1, 15, tzinfo=UTC)
    with factory() as s:
        s.add(
            ScanBatch(
                id=key,
                uploaded_by="local-demo",
                owner_user_id=owner,
                file_name="fixture.png",
                file_digest="a" * 64,
                ingest_identity=identity or sha256(key.encode()).hexdigest(),
                trace_id=key,
                attempt_token=key,
                created_at=now,
                updated_at=now,
            )
        )
        s.commit()


@pytest.mark.parametrize(
    "value,error",
    [
        (None, TypeError),
        (True, TypeError),
        (1, TypeError),
        ([], TypeError),
        ("", ValueError),
        ("x" * 257, ValueError),
    ],
)
def test_owner_shape_is_runtime_validated(value, error):
    with pytest.raises(error):
        validate_owner_user_id(value)
    with pytest.raises(error):
        IngestionRequest(
            pages=(), file_name="x", uploaded_by="x", owner_user_id=value
        ) if value is not None else ResourceOwnershipService(lambda: None).owns_batch(
            batch_id="x", owner_user_id=value
        )


@pytest.mark.parametrize("owner", ["A", "用户甲", "é", "e\u0301", "x" * 256])
def test_opaque_identity_is_not_normalized_or_truncated(demo_factory, owner):
    insert_batch(demo_factory, "owned", owner)
    service = ResourceOwnershipService(demo_factory)
    assert service.owns_batch(batch_id="owned", owner_user_id=owner)
    assert not service.owns_batch(
        batch_id="owned", owner_user_id=owner + "z" if len(owner) < 256 else "x" * 255
    )
    if owner == "é":
        assert not service.owns_batch(batch_id="owned", owner_user_id="e\u0301")


def test_null_missing_and_foreign_are_false_and_sql_is_only_select(demo_factory):
    insert_batch(demo_factory, "null", None)
    insert_batch(demo_factory, "B", "B")
    statements = []
    engine = demo_factory.kw["bind"]

    def observed(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", observed)
    try:
        service = ResourceOwnershipService(demo_factory)
        assert not service.owns_batch(batch_id="null", owner_user_id="A")
        assert not service.owns_batch(batch_id="B", owner_user_id="A")
        assert not service.owns_batch(batch_id="missing", owner_user_id="A")
    finally:
        event.remove(engine, "before_cursor_execute", observed)
    assert len(statements) == 3 and all(s.lstrip().upper().startswith("SELECT") for s in statements)
    assert all("owner_user_id" in s and "scan_batch.id" in s for s in statements)


@pytest.mark.parametrize(
    "principal,code",
    [(None, "AUTH_UNCONFIGURED"), (Principal("A", "other-company", "csrf"), "SESSION_REQUIRED")],
)
def test_missing_or_other_company_context_fails_closed(principal, code):
    req = Request({"type": "http", "state": {"principal": principal}})
    with pytest.raises(ApiError) as error:
        current_principal(req)
    assert error.value.payload.code == code


@pytest.fixture
def world(app_settings, demo_factory):
    seed_synthetic_model(demo_factory, templates=("field_1", "field_2", "field_3"))
    with (
        authenticated_client(app_settings, user_id="A") as a,
        authenticated_client(app_settings, user_id="B") as b,
    ):
        r = a.post("/api/v1/uploads", json=payload())
        assert r.status_code == 201, r.text
        yield a, b, r.json()["batch_id"], demo_factory


ROUTES = [
    ("GET", "", None),
    ("GET", "/documents", None),
    ("GET", "/pages", None),
    ("GET", "/pages/1/fields", None),
    ("GET", "/pages/1/orig", None),
    ("GET", "/pages/1/derived", None),
    ("POST", "/judgments", {"field_item_map": {}}),
    ("GET", "/judgments", None),
    ("GET", "/judgments/runs", None),
    ("GET", "/judgments/runs/missing-run", None),
]


@pytest.mark.parametrize("method,suffix,body", ROUTES)
@pytest.mark.parametrize("subject", ["foreign", "null", "missing"])
def test_foreign_owner_denied_before_any_business_or_file_call(
    world, monkeypatch, method, suffix, body, subject
):
    a, b, batch, factory = world
    if subject == "null":
        insert_batch(factory, "null-resource", None)
        batch = "null-resource"
    elif subject == "missing":
        batch = "missing-resource"
    resources = b.app.state.resources
    touched = []

    def forbidden(*args, **kwargs):
        touched.append(True)
        raise AssertionError("unauthorized business/file entry")

    for obj, names in [
        (
            resources.query_service,
            [
                "get_batch",
                "list_documents",
                "list_pages",
                "list_fields",
                "get_orig_rel_path",
                "get_derived_rel_path",
            ],
        ),
        (resources.judgment_query_service, ["get_batch", "list_runs", "get_run"]),
        (resources.judgment_service, ["run_batch"]),
        (resources.storage, ["read_file"]),
    ]:
        for name in names:
            if hasattr(obj, name):
                monkeypatch.setattr(obj, name, forbidden)
    with factory() as s:
        before = s.execute(text("SELECT COUNT(*) FROM judgment_run")).scalar_one()
    r = b.request(method, "/api/v1/batches/" + batch + suffix, json=body)
    assert r.status_code == 404 and r.json()["code"] == "BATCH_NOT_FOUND", r.text
    assert touched == []
    with factory() as s:
        assert s.execute(text("SELECT COUNT(*) FROM judgment_run")).scalar_one() == before


@pytest.mark.parametrize("method,suffix,body", ROUTES)
def test_owner_reaches_existing_handler_contract(world, method, suffix, body):
    a, b, batch, factory = world
    r = a.request(method, "/api/v1/batches/" + batch + suffix, json=body)
    if suffix.endswith("missing-run"):
        assert r.status_code == 404 and r.json()["code"] == "RUN_NOT_FOUND", r.text
    elif method == "POST":
        assert r.status_code in {200, 409, 422}, r.text
        assert r.json().get("code") != "BATCH_NOT_FOUND"
    else:
        assert r.status_code == 200, r.text


def test_unknown_null_and_missing_have_the_same_masked_envelope(world):
    a, b, batch, factory = world
    insert_batch(factory, "unknown", None)
    answers = [b.get("/api/v1/batches/" + key) for key in [batch, "unknown", "missing"]]
    assert all(r.status_code == 404 for r in answers)
    normalized = [{k: v for k, v in r.json().items() if k != "request_trace_id"} for r in answers]
    assert normalized[0] == normalized[1] == normalized[2]
    assert len({r.json()["request_trace_id"] for r in answers}) == 3
    assert all(r.json()["request_trace_id"] for r in answers)


def test_same_source_is_owned_separately_and_header_cannot_impersonate(world):
    a, b, first, factory = world
    second = b.post("/api/v1/uploads", json=payload(), headers={"X-Owner-User-Id": "A"})
    again = a.post("/api/v1/uploads", json=payload())
    assert second.status_code == 201 and again.status_code in {200, 201}
    other = second.json()["batch_id"]
    assert other != first and again.json()["batch_id"] == first
    again_b = b.post("/api/v1/uploads", json=payload())
    assert again_b.status_code in {200, 201}, again_b.text
    assert again_b.json()["batch_id"] == other
    with factory() as s:
        one = s.get(ScanBatch, first)
        two = s.get(ScanBatch, other)
        assert one.owner_user_id == "A" and two.owner_user_id == "B"
        assert one.ingest_identity == two.ingest_identity and one.file_digest == two.file_digest
        docs = s.scalars(
            select(ScanDocument).where(ScanDocument.batch_id.in_([first, other]))
        ).all()
        assert len({d.storage_prefix for d in docs}) == 2
    poisoned = payload()
    poisoned["owner_user_id"] = "A"
    assert b.post("/api/v1/uploads", json=poisoned).status_code == 400
    assert b.get("/api/v1/batches/" + first).status_code == 404
    assert a.get("/api/v1/batches/" + other).status_code == 404


def test_old_null_content_is_never_reused_or_assigned_to_http_user(app_settings, demo_factory):
    seed_synthetic_model(demo_factory, templates=("field_1", "field_2", "field_3"))
    with authenticated_client(app_settings, user_id="A") as a:
        old = a.app.state.resources.ingestion_service.prepare(request_for(None))
        assert old.batch_id
        fresh = a.post("/api/v1/uploads", json=payload())
        assert fresh.status_code == 201, fresh.text
        assert fresh.json()["batch_id"] != old.batch_id
        again = a.post("/api/v1/uploads", json=payload())
        assert again.status_code in {200, 201}, again.text
        assert again.json()["batch_id"] == fresh.json()["batch_id"]
        with demo_factory() as s:
            assert s.get(ScanBatch, old.batch_id).owner_user_id is None
        assert a.get("/api/v1/batches/" + old.batch_id).status_code == 404


@pytest.mark.parametrize("owners", [("A", "A"), ("A", "B"), (None, None)])
def test_concurrent_prepare_uses_the_correct_uniqueness_domain(app_settings, demo_factory, owners):
    with authenticated_client(app_settings, user_id="A") as a:
        service = a.app.state.resources.ingestion_service
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda owner: service.prepare(request_for(owner)), owners))
        assert all(o.batch_id for o in outcomes)
        assert len({o.batch_id for o in outcomes}) == (1 if owners[0] == owners[1] else 2)
        assert sum(o.reused for o in outcomes) == (1 if owners[0] == owners[1] else 0)


def test_retry_denies_foreign_and_legacy_before_content_validation(
    app_settings, demo_factory, monkeypatch
):
    insert_batch(demo_factory, "owned", "A")
    with authenticated_client(app_settings, user_id="A") as a:
        service = a.app.state.resources.ingestion_service

        def forbidden(*args, **kwargs):
            raise AssertionError("content validation before owner check")

        monkeypatch.setattr(service, "_validate_bundle", forbidden)
        for owner in ["B", None]:
            out = service.retry("owned", request_for(owner))
            assert out.failure_reason == "batch_not_found"
            with demo_factory() as s:
                row = s.get(ScanBatch, "owned")
                assert (
                    row.owner_user_id == "A"
                    and row.attempt_count == 1
                    and row.attempt_token == "owned"
                )
                claim = service.claim_retry(s, "owned", owner_user_id=owner)
                assert not claim.claimed and claim.reason == "batch_not_found"


def test_owner_is_in_retry_cas_not_only_initial_read(app_settings, demo_factory, monkeypatch):
    insert_batch(demo_factory, "owned", "A")
    with demo_factory() as s:
        row = s.get(ScanBatch, "owned")
        row.status = "failed"
        row.failure_reason = next(iter(RETRYABLE_REASONS))
        s.commit()
    with authenticated_client(app_settings, user_id="A") as a, demo_factory() as session:
        service = a.app.state.resources.ingestion_service
        original = session.execute
        raced = []

        def execute(statement, *args, **kwargs):
            if str(statement).lstrip().upper().startswith("UPDATE") and not raced:
                raced.append(True)
                original(text("UPDATE scan_batch SET owner_user_id='B' WHERE id='owned'"))
            return original(statement, *args, **kwargs)

        monkeypatch.setattr(session, "execute", execute)
        claim = service.claim_retry(session, "owned", owner_user_id="A")
        assert raced and not claim.claimed and claim.reason == "cas_missed"
        session.rollback()
    with demo_factory() as s:
        row = s.get(ScanBatch, "owned")
        assert row.owner_user_id == "A" and row.attempt_count == 1


def test_exact_synthetic_public_surface_is_unchanged(app_settings):
    from fastapi.testclient import TestClient

    from src.api.main import create_app

    with TestClient(
        create_app(app_settings), base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)
    ) as client:
        for path in [
            "/api/v1/synthetic-pages",
            "/api/v1/synthetic-pages/SYNTHETIC-PAGE-1/bytes",
            "/api/v1/synthetic-pages/SYNTHETIC-PAGE-2/bytes",
        ]:
            assert client.get(path).status_code == 200
        assert client.get("/api/v1/synthetic-pages/SYNTHETIC-PAGE-X/bytes").status_code == 503


@pytest.mark.parametrize("owner", ["用户甲", "x" * 256])
def test_http_preserves_opaque_identity_full_width(app_settings, demo_factory, owner):
    with authenticated_client(app_settings, user_id=owner) as a:
        r = a.post("/api/v1/uploads", json=payload())
        assert r.status_code == 201, r.text
        batch = r.json()["batch_id"]
        with demo_factory() as session:
            assert session.get(ScanBatch, batch).owner_user_id == owner
        assert a.get("/api/v1/batches/" + batch).status_code == 200


def test_date_conflicts_expose_only_the_current_owners_batch(world):
    a, b, batch, factory = world
    changed = payload()
    changed["detection_date"] = "2026-01-16"
    conflict = a.post("/api/v1/uploads", json=changed)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["existing_batch_id"] == batch
    other = b.post("/api/v1/uploads", json=changed)
    assert other.status_code == 201, other.text
    assert other.json()["batch_id"] != batch


def test_pdf_ownership_and_reuse_are_also_separate(app_settings, demo_factory):
    from src.infrastructure.pdf.synthetic_pdfs import pdf_bytes

    settings = app_settings.model_copy(update={"pdf_ingest_enabled": True})
    content = {
        "detection_date": DAY,
        "pages": [
            {
                "file_name": "synthetic.pdf",
                "data_base64": base64.b64encode(pdf_bytes("SYNTHETIC-PDF-1")).decode(),
            }
        ],
    }
    with (
        authenticated_client(settings, user_id="A") as a,
        authenticated_client(settings, user_id="B") as b,
    ):
        first = a.post("/api/v1/uploads", json=content)
        other = b.post("/api/v1/uploads", json=content)
        again = a.post("/api/v1/uploads", json=content)
        assert first.status_code == other.status_code == 201, first.text + other.text
        assert again.status_code in {200, 201}, again.text
        x, y = first.json()["batch_id"], other.json()["batch_id"]
        assert x != y and again.json()["batch_id"] == x
        with demo_factory() as session:
            row_a, row_b = session.get(ScanBatch, x), session.get(ScanBatch, y)
            assert row_a.owner_user_id == "A" and row_b.owner_user_id == "B"
            assert row_a.ingest_identity == row_b.ingest_identity
            assert row_a.source_digest == row_b.source_digest
        assert b.get("/api/v1/batches/" + x).status_code == 404


def test_valid_owner_retry_keeps_owner_and_fencing_contract(app_settings, demo_factory):
    seed_synthetic_model(demo_factory, templates=("field_1", "field_2", "field_3"))
    with authenticated_client(app_settings, user_id="A") as a:
        service = a.app.state.resources.ingestion_service
        req = request_for("A")
        prepared = service.prepare(req)
        with demo_factory() as session:
            row = session.get(ScanBatch, prepared.batch_id)
            row.status = "failed"
            row.failure_reason = next(iter(RETRYABLE_REASONS))
            original_token = row.attempt_token
            session.commit()
        outcome = service.retry(prepared.batch_id, req)
        assert outcome.batch_id == prepared.batch_id and outcome.failed_stage is None
        with demo_factory() as session:
            row = session.get(ScanBatch, prepared.batch_id)
            assert row.owner_user_id == "A" and row.attempt_count == 2
            assert row.attempt_token != original_token
