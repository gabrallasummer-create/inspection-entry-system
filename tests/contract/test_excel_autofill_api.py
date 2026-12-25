"""Contract tests for OCR table extraction and lossless Excel auto-fill endpoints."""

from __future__ import annotations

import base64
import io
from datetime import UTC, datetime

import openpyxl
from conftest import (
    TEST_BROWSER_ORIGIN,
    TEST_LOGIN_ORIGIN,
    login_test_client,
    make_test_login_service,
)
from fastapi.testclient import TestClient

from src.api.main import create_app
from src.application.roles import Role
from src.infrastructure.db.extraction_tables import (
    ExtractedField,
    ScanBatch,
    ScanDocument,
    ScanPage,
)


def _client(settings, *, user="fixture-user", role=None):
    mapping = None
    if role is not None:
        mapping = type("Mapping", (), {"lookup": lambda self, **kwargs: role})()
    app = create_app(
        settings,
        login_service=make_test_login_service(user, browser_origin=TEST_BROWSER_ORIGIN),
        role_mapping=mapping,
    )
    client = TestClient(app, base_url=TEST_LOGIN_ORIGIN, client=("127.0.0.1", 55999))
    return client.__enter__()


def _seed_batch_with_table(factory, *, batch_id: str, owner: str) -> None:
    now = datetime.now(UTC)
    with factory() as session:
        session.add(
            ScanBatch(
                id=batch_id,
                owner_user_id=owner,
                uploaded_by=owner,
                source="upload",
                file_name="scan.png",
                file_digest=f"dig-{batch_id}",
                ingest_identity=f"id-{batch_id}",
                digest_protocol="page-bundle-v1",
                trace_id=f"trace-{batch_id}",
                attempt_token=f"att-{batch_id}",
                status="done",
                page_count=1,
                created_at=now,
                updated_at=now,
            )
        )
        session.flush()
        doc = ScanDocument(
            id=f"doc-{batch_id}",
            batch_id=batch_id,
            slot_no=0,
            file_name="scan.png",
            mime="image/png",
            extension="png",
            byte_size=100,
            page_count=1,
            digest=f"docdig-{batch_id}",
            storage_prefix=f"batches/{batch_id}",
            created_at=now,
            updated_at=now,
        )
        session.add(doc)
        session.flush()
        page = ScanPage(
            id=f"page-{batch_id}",
            document_id=doc.id,
            page_no=1,
            width=1000,
            height=1000,
            orig_path=f"{batch_id}/page_1.png",
            page_digest=f"pdig-{batch_id}",
            byte_size=100,
            created_at=now,
            updated_at=now,
        )
        session.add(page)
        session.flush()
        items = [
            ("批号", 100.0, 50.0, 80.0, 22.0),
            ("D10", 250.0, 50.0, 70.0, 22.0),
            ("D50", 380.0, 50.0, 70.0, 22.0),
            ("比表面积", 520.0, 50.0, 90.0, 22.0),
            ("B261125", 100.0, 120.0, 85.0, 22.0),
            ("8.15", 250.0, 120.0, 70.0, 22.0),
            ("14.22", 380.0, 120.0, 75.0, 22.0),
            ("2.55", 520.0, 120.0, 70.0, 22.0),
        ]
        for idx, (text, x, y, w, h) in enumerate(items):
            session.add(
                ExtractedField(
                    id=f"f-{batch_id}-{idx}",
                    page_id=page.id,
                    raw_text=text,
                    value_qualifier="exact",
                    confidence=0.95,
                    source="ocr",
                    provider="apple-vision-offline",
                    provider_version="1.0.0",
                    bbox_x=x,
                    bbox_y=y,
                    bbox_width=w,
                    bbox_height=h,
                    created_at=now,
                    updated_at=now,
                )
            )
        session.commit()


def _sample_workbook_b64() -> str:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "DEMO-500"
    ws["D1"] = "批号"
    ws["H1"] = "D10"
    ws["I1"] = "D50"
    ws["M1"] = "比表面积"
    ws["N1"] = "报告比表"
    ws["D2"] = "OLD-1"
    ws["H2"] = 7.9
    ws["I2"] = 13.9
    ws["M2"] = 2.40
    ws["N2"] = "=M2-0.5"
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_extracted_rows_inspect_and_autofill_end_to_end(app_settings, demo_factory):
    _seed_batch_with_table(demo_factory, batch_id="b-excel-1", owner="fixture-user")
    client = _client(app_settings, role=Role.REVIEWER.value)
    try:
        login_test_client(client)
        csrf = client.get("/auth/wps/me").json()["csrf_token"]
        headers = {"Origin": TEST_BROWSER_ORIGIN, "X-CSRF-Token": csrf}

        # 1. Extracted rows
        r_rows = client.get("/api/v1/batches/b-excel-1/extracted-rows")
        assert r_rows.status_code == 200
        assert r_rows.headers["cache-control"] == "no-store"
        extracted = r_rows.json()
        assert len(extracted["rows"]) == 1
        row_values = extracted["rows"][0]["values"]
        assert row_values == {"batch_no": "B261125", "d10": "8.15", "d50": "14.22", "ssa": "2.55"}

        # 2. Inspect workbook
        wb_b64 = _sample_workbook_b64()
        r_inspect = client.post(
            "/api/v1/excel-autofill/inspect",
            headers=headers,
            json={"file_name": "demo_stats.xlsx", "workbook_base64": wb_b64},
        )
        assert r_inspect.status_code == 200
        assert r_inspect.headers["cache-control"] == "no-store"
        sheet = r_inspect.json()["sheets"][0]
        assert sheet["name"] == "DEMO-500"
        assert sheet["next_data_row"] == 3
        assert sheet["reported_ssa_formula_offset"] == -0.5

        # 3. Autofill workbook
        r_fill = client.post(
            "/api/v1/batches/b-excel-1/excel-autofill",
            headers=headers,
            json={
                "file_name": "demo_stats.xlsx",
                "workbook_base64": wb_b64,
                "sheet_name": "DEMO-500",
                "rows": [row_values],
            },
        )
        assert r_fill.status_code == 200
        assert r_fill.headers["cache-control"] == "no-store"
        payload = r_fill.json()
        assert payload["readback_verified"] is True
        assert payload["start_row"] == 3
        assert payload["end_row"] == 3
        assert payload["output_file_name"] == "demo_stats_已自动填入.xlsx"

        out_bytes = base64.b64decode(payload["output_base64"])
        wb = openpyxl.load_workbook(io.BytesIO(out_bytes), data_only=False)
        ws = wb["DEMO-500"]
        assert ws["D3"].value == "B261125"
        assert ws["H3"].value == 8.15
        assert ws["I3"].value == 14.22
        assert ws["M3"].value == 2.55
        assert ws["N3"].value == "=M3-0.5"
        wb.close()
    finally:
        client.close()


def test_readonly_viewer_cannot_post_excel_autofill(app_settings, demo_factory):
    _seed_batch_with_table(demo_factory, batch_id="b-excel-ro", owner="fixture-user")
    client = _client(app_settings, role=Role.VIEWER.value)
    try:
        login_test_client(client)
        csrf = client.get("/auth/wps/me").json()["csrf_token"]
        headers = {"Origin": TEST_BROWSER_ORIGIN, "X-CSRF-Token": csrf}
        wb_b64 = _sample_workbook_b64()
        assert (
            client.post(
                "/api/v1/excel-autofill/inspect",
                headers=headers,
                json={"file_name": "demo.xlsx", "workbook_base64": wb_b64},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/batches/b-excel-ro/excel-autofill",
                headers=headers,
                json={
                    "file_name": "demo.xlsx",
                    "workbook_base64": wb_b64,
                    "sheet_name": "DEMO-500",
                    "rows": [{"d10": "8.1"}],
                },
            ).status_code
            == 403
        )
    finally:
        client.close()
