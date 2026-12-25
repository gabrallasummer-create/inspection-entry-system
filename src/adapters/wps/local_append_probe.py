"""One-shot append probe for the already verified DEMO-A-350 legacy worksheet."""

from __future__ import annotations

import json
import os
import time
from contextlib import suppress
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx2

from src.adapters.wps.legacy_append_payload import build_synthetic_append_cells
from src.adapters.wps.legacy_sheet_layout import (
    BATCH_COLUMN,
    LEGACY_LAYOUTS,
    MEASURED_SURFACE_COLUMN,
    PACKAGE_COLUMN,
    REPORTED_SURFACE_COLUMN,
)
from src.adapters.wps.local_setup_protocol import MAX_BODY, SetupFailure, unique_json
from src.adapters.wps.readonly_headers import FILE_ID
from src.adapters.wps.readonly_worksheets import (
    SheetMetadata,
    VerifiedTarget,
    nonnegative,
    read_metadata,
    read_wps_json,
)

SHEET_NAME = "示例DEMO-A-350"
LAYOUT = LEGACY_LAYOUTS[SHEET_NAME]
SHEET_ID = LAYOUT.sheet_id
MARKER = "X20-TEST-20261111-01"
FORMULA_ROW = 622
REPORT_FORMULA = "=M622-0.5"
VALUES = {PACKAGE_COLUMN: MARKER, BATCH_COLUMN: MARKER, MEASURED_SURFACE_COLUMN: "10"}
MAX_SCAN_ROWS = 4096
SCAN_CHUNK = 96
PATH = f"/v7/sheets/{FILE_ID}/worksheets/{SHEET_ID}"


def _range_cells(
    client: httpx2.Client,
    token: str,
    first: int,
    last: int,
    left: int,
    right: int,
    *,
    display: bool = False,
    require_blank_report: bool = False,
) -> dict[tuple[int, int], str]:
    time.sleep(0.12)
    body = read_wps_json(
        client,
        PATH + "/range_data",
        token,
        params={"row_from": first, "row_to": last, "col_from": left, "col_to": right},
    )
    if not isinstance(body, dict) or type(body.get("code")) is not int or body["code"] != 0:
        raise SetupFailure()
    data = body.get("data")
    entries = data.get("range_data") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise SetupFailure()
    cells: dict[tuple[int, int], str] = {}
    for cell in entries:
        if not isinstance(cell, dict):
            raise SetupFailure()
        row, col = nonnegative(cell.get("row_from")), nonnegative(cell.get("col_from"))
        coord = row, col
        if (
            not first <= row <= last
            or nonnegative(cell.get("row_to")) != row
            or not left <= col <= right
            or nonnegative(cell.get("col_to")) != col
            or cell.get("is_cell_pic") is not False
            or coord in cells
        ):
            raise SetupFailure()
        value = cell.get("cell_text" if display else "original_cell_value")
        if require_blank_report and col == REPORTED_SURFACE_COLUMN and cell.get("cell_text") != "":
            raise SetupFailure()
        if not isinstance(value, str):
            raise SetupFailure()
        cells[coord] = value
    return cells


def _locate(client: httpx2.Client, token: str, sheets: tuple[SheetMetadata, ...]) -> list[int]:
    sheet = next((item for item in sheets if item.name == SHEET_NAME), None)
    if sheet is None or sheet.sheet_id != SHEET_ID or sheet.area is None or sheet.max_col < 14:
        raise SetupFailure()
    end = sheet.area[1]
    if not LAYOUT.first_data_row <= end < min(MAX_SCAN_ROWS, sheet.max_row):
        raise SetupFailure()
    rows: set[int] = set()
    for first in range(LAYOUT.first_data_row, end + 1, SCAN_CHUNK):
        cells = _range_cells(
            client, token, first, min(end, first + SCAN_CHUNK - 1), PACKAGE_COLUMN, BATCH_COLUMN
        )
        rows.update(row for (row, _), value in cells.items() if value == MARKER)
    return sorted(rows)


def _append(client: httpx2.Client, token: str) -> None:
    request = httpx2.Request(
        "POST",
        "https://openapi.wps.cn" + PATH + "/rows",
        headers={"Authorization": "Bearer " + token},
        json={
            "range_data": build_synthetic_append_cells(
                package_no=VALUES[PACKAGE_COLUMN],
                batch_no=VALUES[BATCH_COLUMN],
                measured_surface=Decimal(VALUES[MEASURED_SURFACE_COLUMN]),
            )
        },
    )
    request.extensions["timeout"] = httpx2.Timeout(10).as_dict()
    # Even an HTTP success does not identify the inserted row. Always reconcile by marker.
    response = client.send(request, stream=True, auth=None, follow_redirects=False)
    response.close()


def _decimal(text: str) -> Decimal | None:
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def probe_append(
    client: httpx2.Client,
    target: VerifiedTarget,
    token: str,
    sheets: tuple[SheetMetadata, ...],
    attempt_path: Path,
) -> tuple[int, str]:
    """Return 1-based row and N value classification only after exact readback."""
    if (
        target.file_id != FILE_ID
        or not token.isascii()
        or not token
        or any(ord(ch) < 33 or ord(ch) == 127 for ch in token)
    ):
        raise SetupFailure()
    rows = _locate(client, token, sheets)
    if rows:
        try:
            with attempt_path.open("rb") as attempt:
                if attempt.read(len(MARKER) + 2) != (MARKER + "\n").encode("ascii"):
                    raise SetupFailure()
        except OSError:
            raise SetupFailure() from None
    else:
        try:
            with attempt_path.open("x", encoding="ascii") as attempt:
                attempt.write(MARKER + "\n")
                attempt.flush()
                os.fsync(attempt.fileno())
            directory_fd = os.open(attempt_path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            raise SetupFailure() from None
        # A transport failure can occur after the service received the write.
        with suppress(httpx2.HTTPError):
            _append(client, token)
        rows = _locate(client, token, read_metadata(client, target, token))
    if len(rows) != 1:
        raise SetupFailure()
    row = rows[0]
    cells = _range_cells(client, token, row, row, PACKAGE_COLUMN, REPORTED_SURFACE_COLUMN)
    if (
        cells.get((row, PACKAGE_COLUMN)) != MARKER
        or cells.get((row, BATCH_COLUMN)) != MARKER
        or _decimal(cells.get((row, MEASURED_SURFACE_COLUMN), ""))
        != Decimal(VALUES[MEASURED_SURFACE_COLUMN])
    ):
        raise SetupFailure()
    report = cells.get((row, REPORTED_SURFACE_COLUMN), "")
    status = (
        "blank"
        if not report
        else "expected_value"
        if _decimal(report) == Decimal("9.5")
        else "other"
    )
    return row + 1, status


def probe_report_formula(
    client: httpx2.Client,
    target: VerifiedTarget,
    token: str,
    sheets: tuple[SheetMetadata, ...],
    attempt_path: Path,
) -> bool:
    """Return whether WPS acknowledged the write after confirming the display value."""
    row = FORMULA_ROW - 1
    if target.file_id != FILE_ID or _locate(client, token, sheets) != [row]:
        raise SetupFailure()
    try:
        with attempt_path.open("rb") as attempt:
            if attempt.read(len(MARKER) + 2) != (MARKER + "\n").encode("ascii"):
                raise SetupFailure()
    except OSError:
        raise SetupFailure() from None
    cells = _range_cells(
        client, token, row, row, PACKAGE_COLUMN, REPORTED_SURFACE_COLUMN, require_blank_report=True
    )
    if (
        cells.get((row, PACKAGE_COLUMN)) != MARKER
        or cells.get((row, BATCH_COLUMN)) != MARKER
        or _decimal(cells.get((row, MEASURED_SURFACE_COLUMN), ""))
        != Decimal(VALUES[MEASURED_SURFACE_COLUMN])
        or cells.get((row, REPORTED_SURFACE_COLUMN), "") != ""
    ):
        raise SetupFailure()

    request = httpx2.Request(
        "POST",
        "https://openapi.wps.cn" + PATH + "/range_data/batch_update",
        headers={"Authorization": "Bearer " + token},
        json={
            "range_data": [
                {
                    "op_type": "cell_operation_type_formula",
                    "row_from": row,
                    "row_to": row,
                    "col_from": REPORTED_SURFACE_COLUMN,
                    "col_to": REPORTED_SURFACE_COLUMN,
                    "formula": REPORT_FORMULA,
                }
            ]
        },
    )
    request.extensions["timeout"] = httpx2.Timeout(10).as_dict()
    acknowledged = True
    try:
        response = client.send(request, stream=True, auth=None, follow_redirects=False)
        try:
            body = bytearray()
            for chunk in response.iter_bytes():
                if len(body) + len(chunk) > MAX_BODY:
                    raise SetupFailure()
                body.extend(chunk)
            result = json.loads(body, object_pairs_hook=unique_json)
            if response.status_code != 200 or not isinstance(result, dict):
                raise SetupFailure()
            if type(result.get("code")) is not int or result["code"] != 0:
                raise SetupFailure()
        finally:
            response.close()
    except httpx2.ReadTimeout:
        # The server may already have applied the write. Reconcile by reading only.
        acknowledged = False

    shown = _range_cells(
        client, token, row, row, REPORTED_SURFACE_COLUMN, REPORTED_SURFACE_COLUMN, display=True
    )
    if _decimal(shown.get((row, REPORTED_SURFACE_COLUMN), "")) != Decimal("9.5"):
        raise SetupFailure()
    return acknowledged
