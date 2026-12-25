"""Contract tests for the read-only query endpoints (T11–T18, T26, T36).

Everything is SYNTHETIC: a throw-away SQLite database (``demo_factory``) plus a
throw-away storage root (``app_settings.storage_local_path``). The HTTP client already
presents an allowed Host and a loopback peer, so the access guard stays out of the way.

The assertions that repeat across tests are the two hard boundaries of §9:

* the client never supplies a path — only ``batch_id`` + ``page_no``;
* no response body (success **or** error, including nested JSON) carries
  ``attempt_token``, ``storage_prefix`` or an absolute path.

Recorded rulings (decided by team-lead, kept here so the contract is not only implied
by assertions):

* **T15 · 0×0 页面口径**：``locatable`` 的语义是「可定位」，判据**只来自字段自身的 bbox**
  （非 null 且非退化），**不看页面尺寸**。页面尺寸属渲染层：``width/height == 0`` 时前端
  以「不渲染 <img>、不计算 scale」表达，即「locatable 但不可见」。查询服务**不**因此把
  ``locatable`` 置 false，也不做任何除零运算。
* **留白（未定义，不作为契约）**：SQLite 把 NaN 写入 REAL 列后读回为 NULL，故 ``bbox_*``
  为 NaN 的框会退化为 ``bbox=null``。这是**已记录的行为**，未经业务确认，本轮不改
  ``evidence_query_service``，也不把它当作已验证正确的契约。
"""

import re
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from config.settings import Settings
from src.application.ingest_identity import image_ingest_identity
from src.infrastructure.db.base import Base
from src.infrastructure.db.extraction_tables import (
    ExtractedField,
    ScanBatch,
    ScanDocument,
    ScanPage,
)

NOW = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)
DETECTION_DATE = date(2026, 1, 15)

ORIG_BYTES = b"\x89PNG\r\n\x1a\nSYNTHETIC-ORIG-PAYLOAD"
DERIVED_BYTES = b"\x89PNG\r\n\x1a\nSYNTHETIC-DERIVED-PAYLOAD"
DECOY_BYTES = b"\x89PNG\r\n\x1a\nSYNTHETIC-DECOY-NEVER-ADDRESSABLE"

# ORIG-space pixel box on an 800x600 page (§8.3).
PIXEL_BOX = {"x": 100.0, "y": 200.0, "width": 300.0, "height": 150.0, "clipped": False}

FORBIDDEN_KEYS = frozenset(
    {
        "attempt_token",
        "storage_prefix",
        "orig_path",
        "derived_path",
        "params_digest",
        "preprocess_params",
    }
)


def _digest(seed: str) -> str:
    return sha256(seed.encode("utf-8")).hexdigest()


def _write(storage_root: Path, rel_path: str, data: bytes) -> None:
    target = storage_root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _field_defaults(page_id: str, field_id: str) -> dict[str, Any]:
    return {
        "id": field_id,
        "page_id": page_id,
        "field_name": "outer_diameter",
        "raw_text": "<0.05",
        "normalized_value": "0.05",
        "unit": "mm",
        "value_qualifier": "<",
        "value_uncertainty": None,
        "uncertainty_invalid": False,
        "confidence": 0.91,
        "bbox_x": PIXEL_BOX["x"],
        "bbox_y": PIXEL_BOX["y"],
        "bbox_width": PIXEL_BOX["width"],
        "bbox_height": PIXEL_BOX["height"],
        "bbox_clipped": False,
        "provider_bbox_raw_x": PIXEL_BOX["x"],
        "provider_bbox_raw_y": PIXEL_BOX["y"],
        "provider_bbox_raw_width": PIXEL_BOX["width"],
        "provider_bbox_raw_height": PIXEL_BOX["height"],
        "provider_bbox_space": "ORIG",
        "transform_ref": "identity",
        "provider": "mock",
        "provider_version": "synthetic-1",
        "source": "table_cell",
        "group_key": "pkg-1",
        "record_no": 1,
        "row_no": 1,
        "col_no": 2,
        "needs_review": False,
        "review_reasons": "[]",
        "anomalies": "[]",
        "suggestions": "[]",
        "model_bound_id": None,
        "model_state": None,
        "model_binding_basis": None,
        "model_template_applied": False,
        "model_evidence": None,
        "model_guard": None,
        "created_at": NOW,
        "updated_at": NOW,
    }


def seed_batch(
    factory: sessionmaker[Session],
    storage_root: Path,
    *,
    batch_id: str,
    pages: tuple[dict[str, Any], ...],
    status: str = "reviewing",
) -> None:
    """Insert a batch (one document at slot 0) plus pages/fields and their files."""
    with factory() as session:
        session.add(
            ScanBatch(
                id=batch_id,
                owner_user_id="fixture-user",
                source="upload",
                uploaded_by="local-demo",
                file_name="syn-page-1.png",
                file_digest=_digest(batch_id),
                ingest_identity=image_ingest_identity(_digest(batch_id)),
                digest_protocol="page-bundle-v1",
                byte_size=1024,
                page_count=len(pages),
                status=status,
                attempt_count=1,
                failed_stage=None,
                failure_reason=None,
                detection_date=DETECTION_DATE,
                detection_date_source="manual",
                trace_id=f"trace-{batch_id}",
                attempt_token=f"token-{batch_id}",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        document_id = f"{batch_id}-doc-0"
        session.add(
            ScanDocument(
                id=document_id,
                batch_id=batch_id,
                slot_no=0,
                file_name="syn-page-1.png",
                storage_prefix=f"{batch_id}/doc-0",
                mime="image/png",
                extension="png",
                byte_size=1024,
                page_count=len(pages),
                digest=_digest(batch_id),
                created_at=NOW,
                updated_at=NOW,
            )
        )
        for spec in pages:
            page_no = spec["page_no"]
            page_id = f"{batch_id}-page-{page_no}"
            orig_rel = f"{batch_id}/doc-0/orig/page-{page_no}.png"
            derived_rel = spec.get("derived_rel")
            session.add(
                ScanPage(
                    id=page_id,
                    document_id=document_id,
                    page_no=page_no,
                    orig_path=orig_rel,
                    page_digest=_digest(orig_rel),
                    byte_size=len(ORIG_BYTES),
                    derived_path=derived_rel,
                    derived_digest=None if derived_rel is None else _digest(str(derived_rel)),
                    params_digest=None if derived_rel is None else "pdigest",
                    dpi=300,
                    width=spec.get("width", 800),
                    height=spec.get("height", 600),
                    layout_type="table",
                    transform_ref="identity",
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            for index, overrides in enumerate(spec.get("fields", ())):
                values = _field_defaults(page_id, f"{page_id}-field-{index}")
                values.update(overrides)
                session.add(ExtractedField(**values))
        session.commit()

    for spec in pages:
        page_no = spec["page_no"]
        if spec.get("with_orig", True):
            _write(storage_root, f"{batch_id}/doc-0/orig/page-{page_no}.png", ORIG_BYTES)
        derived_rel = spec.get("derived_rel")
        if derived_rel is not None:
            _write(storage_root, str(derived_rel), DERIVED_BYTES)


def page(page_no: int = 1, **overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {"page_no": page_no}
    spec.update(overrides)
    return spec


def _strings(node: Any):  # type: ignore[no-untyped-def]
    """Yield every string reachable from ``node`` (dict keys included)."""
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str):
                yield key
            yield from _strings(value)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _strings(item)
    elif isinstance(node, str):
        yield node


def _numbers(node: Any):  # type: ignore[no-untyped-def]
    if isinstance(node, bool):
        return
    if isinstance(node, (int, float)):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _numbers(value)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _numbers(item)


def assert_desensitised(body: Any, storage_root: Path) -> None:
    """T17: no token, no prefix, no absolute path anywhere in the payload."""
    for key in _strings(body):
        assert key not in FORBIDDEN_KEYS, key
    for text in _strings(body):
        assert "attempt_token" not in text
        assert "storage_prefix" not in text
        assert str(storage_root) not in text
        # The only leading-slash strings allowed are the opaque /api/v1/... URLs.
        if text.startswith("/"):
            assert text.startswith("/api/"), text


# -- T11: an unknown batch is an envelope, never an empty list ----------------------


def test_unknown_batch_is_a_404_envelope(api_client: TestClient) -> None:
    for path in (
        "/api/v1/batches/missing",
        "/api/v1/batches/missing/documents",
        "/api/v1/batches/missing/pages",
        "/api/v1/batches/missing/pages/1/fields",
    ):
        response = api_client.get(path)
        assert response.status_code == 404, path
        body = response.json()
        assert isinstance(body, dict), path
        assert body["code"] == "BATCH_NOT_FOUND", path
        assert body["message"], path
        assert "request_trace_id" in body, path
        assert body != [], path


# -- T12: original bytes, and path-like parameters are inert ------------------------


def test_orig_endpoint_returns_bytes_and_ignores_path_parameters(
    api_client: TestClient, app_settings: Settings, demo_factory: sessionmaker[Session]
) -> None:
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(demo_factory, storage_root, batch_id="batch-a", pages=(page(1, fields=({},)),))

    response = api_client.get("/api/v1/batches/batch-a/pages/1/orig")
    assert response.status_code == 200
    assert response.content == ORIG_BYTES
    assert response.headers["content-type"] == "image/png"

    # Path-shaped parameters are simply not part of the contract: the server keeps
    # using the relative path it recorded on scan_page (§9.2).
    poisoned = api_client.get(
        "/api/v1/batches/batch-a/pages/1/orig",
        params={
            "path": "../../../../etc/passwd",
            "rel_path": "batch-b/doc-0/orig/page-1.png",
            "file": "/etc/passwd",
            "dir": str(storage_root),
        },
    )
    assert poisoned.status_code == 200
    assert poisoned.content == ORIG_BYTES


def test_traversal_in_the_path_is_never_served(
    api_client: TestClient, app_settings: Settings, demo_factory: sessionmaker[Session]
) -> None:
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(demo_factory, storage_root, batch_id="batch-a", pages=(page(1),))

    response = api_client.get("/api/v1/batches/batch-a/pages/..%2F..%2F..%2Fetc%2Fpasswd/orig")
    assert response.status_code != 200
    assert b"root:" not in response.content


def test_missing_orig_file_is_orig_unavailable(
    api_client: TestClient, app_settings: Settings, demo_factory: sessionmaker[Session]
) -> None:
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(demo_factory, storage_root, batch_id="batch-a", pages=(page(1),))
    (storage_root / "batch-a/doc-0/orig/page-1.png").unlink()

    response = api_client.get("/api/v1/batches/batch-a/pages/1/orig")
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "ORIG_UNAVAILABLE"
    # Fail-closed and desensitised: no disk path, no repair attempt.
    assert_desensitised(body, storage_root)
    assert str(storage_root) not in response.text


# -- T13: a field without a box exposes no drawable coordinates ---------------------


def test_unlocatable_field_has_no_drawable_coordinates(
    api_client: TestClient, app_settings: Settings, demo_factory: sessionmaker[Session]
) -> None:
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(
        demo_factory,
        storage_root,
        batch_id="batch-a",
        pages=(
            page(
                1,
                fields=(
                    {
                        "field_name": "unlocated",
                        "bbox_x": None,
                        "bbox_y": None,
                        "bbox_width": None,
                        "bbox_height": None,
                        "provider_bbox_raw_x": None,
                        "provider_bbox_raw_y": None,
                        "provider_bbox_raw_width": None,
                        "provider_bbox_raw_height": None,
                    },
                ),
            ),
        ),
    )

    body = api_client.get("/api/v1/batches/batch-a/pages/1/fields").json()
    assert len(body) == 1
    field = body[0]
    assert field["locatable"] is False
    assert field["bbox"] is None
    assert field["provider_bbox_raw"] is None
    assert field["bbox_space"] == "ORIG"
    # No pixel value survives anywhere in the payload: there is nothing to draw.
    numbers = set(_numbers(field))
    for value in PIXEL_BOX.values():
        if isinstance(value, float):
            assert value not in numbers


# -- T15: bbox is ORIG pixels -------------------------------------------------------


def test_bbox_is_orig_pixels_not_a_ratio(
    api_client: TestClient, app_settings: Settings, demo_factory: sessionmaker[Session]
) -> None:
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(demo_factory, storage_root, batch_id="batch-a", pages=(page(1, fields=({},)),))

    pages_body = api_client.get("/api/v1/batches/batch-a/pages").json()
    assert (pages_body[0]["width"], pages_body[0]["height"]) == (800, 600)

    field = api_client.get("/api/v1/batches/batch-a/pages/1/fields").json()[0]
    assert field["locatable"] is True
    assert field["bbox"] == PIXEL_BOX
    assert field["bbox_space"] == "ORIG"
    assert field["bbox"]["x"] != PIXEL_BOX["x"] / pages_body[0]["width"]
    assert field["provider_bbox_raw"] == {
        "x": PIXEL_BOX["x"],
        "y": PIXEL_BOX["y"],
        "width": PIXEL_BOX["width"],
        "height": PIXEL_BOX["height"],
    }


def test_zero_size_page_is_exposed_and_never_divides(
    api_client: TestClient, app_settings: Settings, demo_factory: sessionmaker[Session]
) -> None:
    """§8.4 case ③: a 0x0 page must not 500 and must not invite a scale computation."""
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(
        demo_factory,
        storage_root,
        batch_id="batch-a",
        pages=(page(1, width=0, height=0, fields=({},)),),
    )

    pages_response = api_client.get("/api/v1/batches/batch-a/pages")
    assert pages_response.status_code == 200
    assert (pages_response.json()[0]["width"], pages_response.json()[0]["height"]) == (0, 0)

    fields_response = api_client.get("/api/v1/batches/batch-a/pages/1/fields")
    assert fields_response.status_code == 200
    field = fields_response.json()[0]
    gate = field["locatable"] and pages_response.json()[0]["width"] > 0
    assert gate is False


# -- T16: numeric evidence stays textual --------------------------------------------


def test_numeric_text_semantics_survive_json(
    api_client: TestClient, app_settings: Settings, demo_factory: sessionmaker[Session]
) -> None:
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(
        demo_factory,
        storage_root,
        batch_id="batch-a",
        pages=(
            page(
                1,
                fields=(
                    {
                        "field_name": "below_limit",
                        "raw_text": "<0.05",
                        "normalized_value": "0.05",
                        "value_qualifier": "<",
                    },
                    {
                        "field_name": "measured",
                        "raw_text": "12.5±0.1",
                        "normalized_value": "12.5",
                        "value_qualifier": "none",
                        "value_uncertainty": "0.1",
                    },
                ),
            ),
        ),
    )

    body = api_client.get("/api/v1/batches/batch-a/pages/1/fields").json()
    below, measured = body

    assert below["raw_text"] == "<0.05"
    assert below["normalized_value"] == "0.05"
    assert below["value_qualifier"] == "<"
    assert isinstance(below["normalized_value"], str)

    assert measured["raw_text"] == "12.5±0.1"
    assert measured["normalized_value"] == "12.5"
    assert measured["value_uncertainty"] == "0.1"
    assert measured["value_qualifier"] == "none"
    assert isinstance(measured["value_uncertainty"], str)


# -- T17: deep desensitisation of success and error bodies --------------------------


def test_every_read_response_is_desensitised(
    api_client: TestClient, app_settings: Settings, demo_factory: sessionmaker[Session]
) -> None:
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(
        demo_factory,
        storage_root,
        batch_id="batch-a",
        pages=(
            page(
                1,
                derived_rel="batch-a/doc-0/derived/page-1.pdigest.odigest.png",
                fields=(
                    {
                        "needs_review": True,
                        "review_reasons": '["low_confidence"]',
                        "anomalies": '["out_of_range"]',
                        "suggestions": '["check_unit"]',
                        "model_bound_id": "syn-model-1",
                        "model_state": "bound",
                        "model_binding_basis": "exact",
                        "model_template_applied": True,
                        "model_evidence": "synthetic-evidence",
                        "model_guard": "synthetic-guard",
                    },
                ),
            ),
        ),
    )

    for path in (
        "/api/v1/batches/batch-a",
        "/api/v1/batches/batch-a/documents",
        "/api/v1/batches/batch-a/pages",
        "/api/v1/batches/batch-a/pages/1/fields",
        "/api/v1/batches/missing",
        "/api/v1/batches/missing/documents",
        "/api/v1/batches/batch-a/pages/9/fields",
        "/api/v1/batches/batch-a/pages/9/orig",
        "/api/v1/batches/batch-a/pages/2/derived",
    ):
        response = api_client.get(path)
        assert response.status_code in (200, 404), path
        if response.headers["content-type"].startswith("application/json"):
            assert_desensitised(response.json(), storage_root)
        assert str(storage_root) not in response.text, path
        assert "attempt_token" not in response.text, path


def test_error_envelope_carries_no_disk_path(
    api_client: TestClient, app_settings: Settings, demo_factory: sessionmaker[Session]
) -> None:
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(demo_factory, storage_root, batch_id="batch-a", pages=(page(1),))
    (storage_root / "batch-a/doc-0/orig/page-1.png").unlink()

    body = api_client.get("/api/v1/batches/batch-a/pages/1/orig").json()
    rendered = str(body)
    assert str(storage_root) not in rendered
    assert "orig" not in rendered.lower().replace("orig_", "")  # no path fragment either
    assert body["code"] == "ORIG_UNAVAILABLE"


# -- T18: batches cannot reach each other's rows ------------------------------------


def test_batch_b_cannot_reach_batch_a_rows(
    api_client: TestClient, app_settings: Settings, demo_factory: sessionmaker[Session]
) -> None:
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(
        demo_factory,
        storage_root,
        batch_id="batch-a",
        pages=(page(1, derived_rel="batch-a/doc-0/derived/page-1.pd.od.png", fields=({},)),),
    )
    seed_batch(
        demo_factory,
        storage_root,
        batch_id="batch-b",
        pages=(page(1, fields=({"field_name": "b_only"},)),),
    )

    pages_b = api_client.get("/api/v1/batches/batch-b/pages").json()
    assert [item["page_id"] for item in pages_b] == ["batch-b-page-1"]

    fields_b = api_client.get("/api/v1/batches/batch-b/pages/1/fields").json()
    assert [item["field_name"] for item in fields_b] == ["b_only"]
    assert {item["field_id"] for item in fields_b}.isdisjoint(
        {
            item["field_id"]
            for item in api_client.get("/api/v1/batches/batch-a/pages/1/fields").json()
        }
    )

    # Batch B has no recorded derived artifact, so A's must not be reachable through B.
    derived = api_client.get("/api/v1/batches/batch-b/pages/1/derived")
    assert derived.status_code == 404
    assert derived.content != b""


# -- T26: only the currently recorded derived artifact ------------------------------


def test_derived_returns_only_the_recorded_artifact(
    api_client: TestClient, app_settings: Settings, demo_factory: sessionmaker[Session]
) -> None:
    storage_root = Path(app_settings.storage_local_path)
    recorded = "batch-a/doc-0/derived/page-1.pdigest.odigest.png"
    seed_batch(
        demo_factory,
        storage_root,
        batch_id="batch-a",
        pages=(page(1, derived_rel=recorded), page(2)),
    )
    # A decoy sitting in the same directory: never addressable, never enumerated.
    _write(storage_root, "batch-a/doc-0/derived/page-1.decoy.png", DECOY_BYTES)

    response = api_client.get("/api/v1/batches/batch-a/pages/1/derived")
    assert response.status_code == 200
    assert response.content == DERIVED_BYTES
    assert DECOY_BYTES not in response.content

    unrecorded = api_client.get("/api/v1/batches/batch-a/pages/2/derived")
    assert unrecorded.status_code == 404
    assert unrecorded.json()["code"] == "DERIVED_UNAVAILABLE"
    assert unrecorded.content != DERIVED_BYTES


def test_no_endpoint_enumerates_storage(api_client: TestClient) -> None:
    paths = api_client.get("/openapi.json").json()["paths"]
    suspicious = [path for path in paths if re.search(r"(enum|directory|walk|/files|/dir)", path)]
    assert suspicious == []
    # Only batch_id + page_no address bytes; nothing accepts an arbitrary path segment.
    assert "/api/v1/batches/{batch_id}/pages/{page_no}/orig" in paths
    assert "/api/v1/batches/{batch_id}/pages/{page_no}/derived" in paths


# -- T36: the demo database is the only database ------------------------------------


def test_queries_only_reach_the_injected_demo_database(
    api_client: TestClient,
    app_settings: Settings,
    demo_factory: sessionmaker[Session],
    demo_db_path: Path,
    tmp_path: Path,
) -> None:
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(demo_factory, storage_root, batch_id="batch-a", pages=(page(1, fields=({},)),))

    engine_url = str(api_client.app.state.resources.engine.url)
    assert str(demo_db_path) in engine_url, engine_url
    assert "var/inspection.db" not in engine_url, engine_url
    assert api_client.get("/api/v1/batches/batch-a").status_code == 200

    # A row written into any other database stays invisible to this app instance.
    outsider = tmp_path / "outsider.db"
    other = create_engine(f"sqlite:///{outsider}")
    try:
        Base.metadata.create_all(other)
        with Session(other) as session:
            session.add(
                ScanBatch(
                    id="outsider-batch",
                    source="upload",
                    uploaded_by="local-demo",
                    file_name="elsewhere.png",
                    file_digest=_digest("outsider"),
                    ingest_identity=image_ingest_identity(_digest("outsider")),
                    digest_protocol="page-bundle-v1",
                    byte_size=1,
                    page_count=0,
                    status="done",
                    attempt_count=1,
                    detection_date=DETECTION_DATE,
                    detection_date_source="manual",
                    trace_id="trace-outsider",
                    attempt_token="token-outsider",
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            session.commit()
        assert api_client.get("/api/v1/batches/outsider-batch").status_code == 404
    finally:
        other.dispose()


def test_batch_detail_reports_recorded_control_state(
    api_client: TestClient, app_settings: Settings, demo_factory: sessionmaker[Session]
) -> None:
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(demo_factory, storage_root, batch_id="batch-a", pages=(page(1),), status="failed")

    body = api_client.get("/api/v1/batches/batch-a").json()
    assert body["status"] == "failed"
    assert body["status_label"] == "failed"
    assert body["trace_id"] == "trace-batch-a"
    assert body["detection_date"] == "2026-01-15"
    assert body["digest_protocol"] == "page-bundle-v1"
    assert "attempt_token" not in body


@pytest.mark.parametrize(
    ("status", "label"),
    [
        ("uploaded", "processing"),
        ("preprocessing", "processing"),
        ("ocr", "processing"),
        ("reviewing", "reviewing"),
        ("done", "done"),
        ("failed", "failed"),
    ],
)
def test_status_label_buckets(
    status: str,
    label: str,
    api_client: TestClient,
    app_settings: Settings,
    demo_factory: sessionmaker[Session],
) -> None:
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(
        demo_factory, storage_root, batch_id=f"batch-{status}", pages=(page(1),), status=status
    )
    body = api_client.get(f"/api/v1/batches/batch-{status}").json()
    assert body["status"] == status
    assert body["status_label"] == label


# -- the synthetic registry endpoints and the access guard boundaries ----------------


def test_registry_lists_only_the_registered_pages(api_client: TestClient) -> None:
    """§7: the fixture registry is server-side and enumerable, so a demo can load it."""
    from src.infrastructure.ocr.synthetic_pages import all_pages

    body = api_client.get("/api/v1/synthetic-pages").json()

    assert len(body) == len(all_pages())
    keys = {item["key"] for item in body}
    assert keys == {spec.key for spec in all_pages()}
    for item in body:
        assert item["page_digest"] == sha256(page_fixture_bytes(item["key"])).hexdigest()
        assert item["bytes_url"] == f"/api/v1/synthetic-pages/{item['key']}/bytes"
        assert item["extension"] == "png", "only PNG is claimable as demoable (§4.3)"
        assert item["width"] > 0 and item["height"] > 0
        assert item["generation_version"]


def page_fixture_bytes(key: str) -> bytes:
    from src.infrastructure.ocr.synthetic_pages import page_bytes

    return page_bytes(key)


def test_registry_bytes_match_the_digest_and_the_upload_precheck(api_client: TestClient) -> None:
    """The bytes handed to the browser are exactly the ones the upload precheck accepts."""
    from src.infrastructure.ocr.synthetic_pages import all_pages

    for spec in all_pages():
        response = api_client.get(f"/api/v1/synthetic-pages/{spec.key}/bytes")
        assert response.status_code == 200, response.text
        assert response.content == page_fixture_bytes(spec.key)
        assert sha256(response.content).hexdigest() == spec.page_digest


def test_unknown_registry_key_is_404_and_never_a_fallback_image(api_client: TestClient) -> None:
    """An unknown key must not fall back to some placeholder image (§7)."""
    response = api_client.get("/api/v1/synthetic-pages/NOT-A-REGISTERED-KEY/bytes")

    assert response.status_code == 404, response.text
    assert response.json()["code"] == "SYNTHETIC_PAGE_NOT_FOUND"
    assert not response.content.startswith(b"\x89PNG")


def test_unknown_route_uses_the_same_envelope_as_every_other_failure(
    api_client: TestClient,
) -> None:
    """§5.0: one failure shape — even Starlette's own 404 is converted."""
    response = api_client.get("/api/v1/definitely-not-a-route")

    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "NOT_FOUND"
    assert body["request_trace_id"] == response.headers["x-trace-id"]
    # Starlette's own body would have been {"detail": "Not Found"}; the envelope keeps the
    # key but never fills it with framework text.
    assert body["detail"] is None
    assert "Not Found" not in response.text


def test_guard_lets_a_websocket_upgrade_scope_through_untouched() -> None:
    """The guard only inspects ``http`` scopes (it must not break other protocols)."""
    from src.api.access_guard import AccessGuard

    seen: list[str] = []

    async def downstream(scope, receive, send):  # pragma: no cover - trivial
        seen.append(scope["type"])

    import asyncio

    asyncio.run(AccessGuard(downstream)({"type": "websocket"}, None, None))
    assert seen == ["websocket"]


def test_guard_refuses_a_non_loopback_peer_that_sends_no_origin() -> None:
    """A caller that merely *claims* to be local is not accepted (§9.5)."""
    from src.api.access_guard import check_access

    refusal = check_access({"headers": [(b"host", b"127.0.0.1:8000")], "client": ("10.0.0.5", 1)})
    assert refusal is not None
    assert refusal[0] == 403
    assert refusal[1] == "ORIGIN_NOT_ALLOWED"


def test_guard_needs_a_real_client_address_not_a_forwarded_header() -> None:
    """``X-Forwarded-For`` is ignored on purpose — only the ASGI peer counts."""
    from src.api.access_guard import check_access, peer_address

    headers = [
        (b"host", b"127.0.0.1:8000"),
        (b"x-forwarded-for", b"127.0.0.1"),
    ]
    scope = {"headers": headers, "client": ("203.0.113.9", 5555)}
    assert peer_address(scope) == "203.0.113.9"
    refusal = check_access(scope)
    assert refusal is not None and refusal[0] == 403
    # No client at all is treated as unknown, i.e. refused.
    assert peer_address({}) == ""


# -- T14: a PROC-space provider still yields ORIG pixels ----------------------------


def test_proc_space_provider_is_reported_and_drawing_stays_in_orig(
    api_client: TestClient, app_settings: Settings, demo_factory: sessionmaker[Session]
) -> None:
    """The alt provider reports PROC + a transform; the UI box stays the ORIG one."""
    storage_root = Path(app_settings.storage_local_path)
    seed_batch(
        demo_factory,
        storage_root,
        batch_id="batch-proc",
        pages=(
            page(
                1,
                fields=(
                    {
                        "raw_text": "1.25E-3 inch",
                        "provider_bbox_space": "PROC",
                        "transform_ref": "synthetic-mock-b/scale-2x",
                        # The provider box lives in the 2x space ...
                        "provider_bbox_raw_x": 200.0,
                        "provider_bbox_raw_y": 400.0,
                        "provider_bbox_raw_width": 600.0,
                        "provider_bbox_raw_height": 300.0,
                        # ... while the stored bbox is the ORIG one the client must draw.
                        "bbox_x": 100.0,
                        "bbox_y": 200.0,
                        "bbox_width": 300.0,
                        "bbox_height": 150.0,
                    },
                ),
            ),
        ),
    )

    body = api_client.get("/api/v1/batches/batch-proc/pages/1/fields").json()
    assert len(body) == 1
    field = body[0]
    assert field["provider_bbox_space"] == "PROC"
    assert field["transform_ref"] == "synthetic-mock-b/scale-2x"
    assert field["bbox_space"] == "ORIG", "drawing must never use the PROC box"
    assert field["bbox"] == PIXEL_BOX
    assert field["provider_bbox_raw"]["width"] == 600.0, "the raw provider box is preserved"


# -- T22: tests only ever touch throw-away resources --------------------------------


def test_tests_never_use_the_shipped_database_or_storage_root(
    app_settings: Settings, api_client: TestClient, tmp_path: Path
) -> None:
    """The demo instance points at tmp resources, never at the shipped ones."""
    engine_url = str(api_client.app.state.resources.engine.url)
    storage = Path(app_settings.storage_local_path)

    assert str(tmp_path) in engine_url
    assert str(tmp_path) in str(storage)
    assert "var/inspection.db" not in engine_url
    assert str(storage).endswith("var/storage") is False


# -- T30: the allowlist applies to reads too ----------------------------------------


def test_read_requests_from_a_foreign_host_are_refused(app_settings: Settings) -> None:
    """§9: any Host outside the two loopback names is refused, GET included."""
    from src.api.main import create_app

    with TestClient(
        create_app(app_settings),
        base_url="http://evil.example:9000",
        client=("127.0.0.1", 55999),
    ) as client:
        response = client.get("/api/v1/batches/anything")
        assert response.status_code == 400
        assert response.json()["code"] == "HOST_NOT_ALLOWED"


def test_read_requests_with_a_foreign_origin_are_refused(app_settings: Settings) -> None:
    """A browser page on another site may not read the demo either."""
    from src.api.main import create_app

    with TestClient(
        create_app(app_settings), base_url="http://127.0.0.1:8000", client=("127.0.0.1", 55999)
    ) as client:
        response = client.get("/api/v1/batches/anything", headers={"Origin": "http://evil.example"})
        assert response.status_code == 403
        assert response.json()["code"] == "ORIGIN_NOT_ALLOWED"


def test_the_allowed_dev_origin_and_a_loopback_peer_without_origin_pass(
    app_settings: Settings,
) -> None:
    """The Vite origin is allowed; a curl-style loopback request has no Origin at all."""
    from src.api.main import create_app

    with TestClient(
        create_app(app_settings), base_url="http://127.0.0.1:8000", client=("127.0.0.1", 55999)
    ) as client:
        allowed = client.get("/healthz", headers={"Origin": "http://127.0.0.1:5173"})
        assert allowed.status_code == 200
        assert client.get("/healthz").status_code == 200


def test_a_loopback_host_with_a_non_loopback_peer_is_still_refused(
    app_settings: Settings,
) -> None:
    """`X-Forwarded`-style spoofing does not buy access: only the ASGI peer counts."""
    from src.api.main import create_app

    with TestClient(
        create_app(app_settings),
        base_url="http://127.0.0.1:8000",
        client=("203.0.113.9", 5555),
    ) as client:
        response = client.get("/healthz", headers={"X-Forwarded-For": "127.0.0.1"})
        assert response.status_code == 403
        assert response.json()["code"] == "ORIGIN_NOT_ALLOWED"


def test_authenticated_schema_and_missing_resource_keep_original_meaning(app_settings):
    from conftest import authenticated_client

    with authenticated_client(app_settings) as client:
        schema = client.get("/openapi.json")
        assert schema.status_code == 200
        assert "/api/v1/uploads" in schema.json()["paths"]
        assert client.get("/api/v1/batches/definitely-missing").status_code == 404
