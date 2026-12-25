"""HTTP endpoints for OCR table row extraction and lossless Excel (.xlsx) auto-fill.

All responses carry ``Cache-Control: no-store``. Original uploaded workbooks are
never persisted on disk or mutated; the service returns an in-memory verified copy
as base64 alongside an explicit cell-by-cell fill preview.
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel

from src.api.deps import get_query_service, require_batch_access
from src.api.errors import ApiError
from src.api.uploads import _read_limited_body
from src.application.evidence_query_service import EvidenceQueryService
from src.application.excel_autofill_service import (
    MAX_FILL_ROWS,
    MAX_WORKBOOK_BYTES,
    ExcelAutofillError,
    autofill_workbook,
    inspect_workbook,
)
from src.application.scan_table_extractor import PageExtractionInput, extract_batch_rows

router = APIRouter(prefix="/api/v1")

# Base64 overhead (~4/3) plus JSON envelope slack for a 30 MB workbook.
RAW_WORKBOOK_BODY_LIMIT = 45_000_000
MAX_FILE_NAME_LENGTH = 255


class InspectWorkbookRequest(BaseModel):
    file_name: str
    workbook_base64: str


class AutofillWorkbookRequest(BaseModel):
    file_name: str
    workbook_base64: str
    sheet_name: str
    rows: list[dict[str, str]]
    column_overrides: dict[str, str] | None = None


def _decode_workbook_base64(encoded: str) -> bytes:
    if not encoded or not isinstance(encoded, str):
        raise ApiError(400, "INVALID_BASE64", "Excel 文件内容不能为空。")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ApiError(400, "INVALID_BASE64", "Excel 文件 base64 编码不合法。") from exc
    if len(data) > MAX_WORKBOOK_BYTES:
        raise ApiError(
            413,
            "WORKBOOK_TOO_LARGE",
            f"Excel 文件超过上限（最大 {MAX_WORKBOOK_BYTES // 1_000_000} MB）。",
        )
    return data


async def _parse_json_body(request: Request, limit: int) -> dict[str, Any]:
    raw = await _read_limited_body(request, limit)
    if not raw.strip():
        raise ApiError(400, "INVALID_PAYLOAD", "请求体不能为空。")
    try:
        payload: object = json.loads(raw)
    except ValueError as exc:
        raise ApiError(400, "INVALID_PAYLOAD", "请求体不是合法 JSON。") from exc
    if not isinstance(payload, dict):
        raise ApiError(400, "INVALID_PAYLOAD", "请求体必须是 JSON 对象。")
    return payload


def _validate_file_name(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return "workbook.xlsx"
    clean = raw.strip()
    if len(clean) > MAX_FILE_NAME_LENGTH:
        raise ApiError(400, "METADATA_TOO_LARGE", "Excel 文件名过长。")
    return clean


@router.get(
    "/batches/{batch_id}/extracted-rows",
    dependencies=[Depends(require_batch_access)],
)
def get_extracted_rows(
    batch_id: str,
    response: Response,
    service: Annotated[EvidenceQueryService, Depends(get_query_service)],
) -> dict[str, Any]:
    """Return structured, editable candidate rows extracted from the batch's OCR tokens."""
    response.headers["Cache-Control"] = "no-store"
    batch = service.get_batch(batch_id)
    if batch is None:
        raise ApiError(404, "BATCH_NOT_FOUND", "找不到该批次", hint="请返回列表重新选择")
    pages = service.list_pages(batch_id)
    inputs = [
        PageExtractionInput(
            page_no=page.page_no,
            width=page.width,
            height=page.height,
            fields=service.list_fields(batch_id, page.page_no),
        )
        for page in pages
    ]
    return extract_batch_rows(batch_id, inputs).to_dict()


@router.post("/excel-autofill/inspect")
async def inspect_excel_workbook(request: Request, response: Response) -> dict[str, Any]:
    """Inspect worksheets, detected column mappings, and next blank row of an .xlsx file."""
    response.headers["Cache-Control"] = "no-store"
    payload = await _parse_json_body(request, RAW_WORKBOOK_BODY_LIMIT)
    file_name = _validate_file_name(payload.get("file_name"))
    raw_b64 = payload.get("workbook_base64")
    if not isinstance(raw_b64, str):
        raise ApiError(400, "INVALID_BASE64", "缺少 workbook_base64 字符串。")
    xlsx_bytes = _decode_workbook_base64(raw_b64)
    try:
        result = inspect_workbook(xlsx_bytes)
    except ExcelAutofillError as exc:
        if exc.hint:
            raise ApiError(exc.status, exc.code, exc.message, hint=exc.hint) from exc
        raise ApiError(exc.status, exc.code, exc.message) from exc
    return {"file_name": file_name, **result.to_dict()}


@router.post(
    "/batches/{batch_id}/excel-autofill",
    dependencies=[Depends(require_batch_access)],
)
async def autofill_batch_excel_workbook(
    batch_id: str,
    request: Request,
    response: Response,
    service: Annotated[EvidenceQueryService, Depends(get_query_service)],
) -> dict[str, Any]:
    """Append confirmed scan rows into the uploaded .xlsx workbook and return verified bytes."""
    response.headers["Cache-Control"] = "no-store"
    if service.get_batch(batch_id) is None:
        raise ApiError(404, "BATCH_NOT_FOUND", "找不到该批次", hint="请返回列表重新选择")

    payload = await _parse_json_body(request, RAW_WORKBOOK_BODY_LIMIT)
    file_name = _validate_file_name(payload.get("file_name"))
    raw_b64 = payload.get("workbook_base64")
    sheet_name = payload.get("sheet_name")
    raw_rows = payload.get("rows")
    raw_overrides = payload.get("column_overrides")

    if not isinstance(raw_b64, str):
        raise ApiError(400, "INVALID_BASE64", "缺少 workbook_base64 字符串。")
    if not isinstance(sheet_name, str) or not sheet_name.strip():
        raise ApiError(400, "SHEET_REQUIRED", "请选择要写入的目标工作表。")
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ApiError(400, "NO_ROWS_TO_FILL", "请至少选择一行数据后再自动填入。")
    if len(raw_rows) > MAX_FILL_ROWS:
        raise ApiError(400, "TOO_MANY_ROWS", f"单次最多自动填入 {MAX_FILL_ROWS} 行数据。")

    rows: list[dict[str, str]] = []
    for item in raw_rows:
        if not isinstance(item, dict):
            raise ApiError(400, "INVALID_ROW", "行数据必须是对象。")
        clean_row: dict[str, str] = {}
        for k, v in item.items():
            if not isinstance(k, str):
                raise ApiError(400, "INVALID_ROW", "行字段名必须是字符串。")
            if v is None:
                continue
            if not isinstance(v, (str, int, float)) or isinstance(v, bool):
                raise ApiError(400, "INVALID_ROW", f"字段 {k} 的值不合法。")
            clean_row[k] = str(v)
        rows.append(clean_row)

    overrides: dict[str, str] | None = None
    if raw_overrides is not None:
        if not isinstance(raw_overrides, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_overrides.items()
        ):
            raise ApiError(400, "INVALID_COLUMN_OVERRIDE", "column_overrides 格式不合法。")
        overrides = dict(raw_overrides)

    xlsx_bytes = _decode_workbook_base64(raw_b64)
    try:
        result = autofill_workbook(
            xlsx_bytes,
            sheet_name=sheet_name.strip(),
            rows=rows,
            column_overrides=overrides,
            file_name=file_name,
        )
    except ExcelAutofillError as exc:
        if exc.hint:
            raise ApiError(exc.status, exc.code, exc.message, hint=exc.hint) from exc
        raise ApiError(exc.status, exc.code, exc.message) from exc

    return {
        "batch_id": batch_id,
        "sheet_name": result.sheet_name,
        "start_row": result.start_row,
        "end_row": result.end_row,
        "rows_written": result.rows_written,
        "filled_cells": [cell.to_dict() for cell in result.filled_cells],
        "skipped_fields": list(result.skipped_fields),
        "readback_verified": result.readback_verified,
        "output_file_name": result.output_file_name,
        "output_sha256": result.output_sha256,
        "output_base64": base64.b64encode(result.output_bytes).decode("ascii"),
    }
