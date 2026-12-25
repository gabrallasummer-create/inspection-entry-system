"""Read-only observation of the fixed identifier/date marker on the DEMO-A-350 sheet.

This entry is independent of the production writer. Results are limited to the
fixed candidate; no general identifier/date encoding is thereby established.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import httpx2

from src.adapters.wps.identity_date_probe_candidate import (
    MARKER,
    Observation,
    classify_readback,
)
from src.adapters.wps.local_setup_protocol import SetupFailure
from src.adapters.wps.readonly_headers import FILE_ID
from src.adapters.wps.readonly_worksheets import (
    SheetMetadata,
    VerifiedTarget,
    nonnegative,
    read_metadata,
    read_wps_json,
)

SHEET_NAME = "示例DEMO-A-350"
SHEET_ID = "102"
PATH = f"/v7/sheets/{FILE_ID}/worksheets/{SHEET_ID}"
MAX_ROWS = 4096
CHUNK_ROWS = 96


@dataclass(frozen=True, slots=True)
class ProbeResult:
    observation: Observation
    request_attempted: bool
    # Never interpret acknowledgement, exact display, or this result as release.
    production_authorized: bool = False


def _sheet(sheets: tuple[SheetMetadata, ...]) -> SheetMetadata:
    matches = [s for s in sheets if s.name == SHEET_NAME]
    if len(matches) != 1:
        raise SetupFailure()
    sheet = matches[0]
    if (
        sheet.sheet_id != SHEET_ID
        or type(sheet.max_row) is not int
        or not 1 <= sheet.max_row <= MAX_ROWS
        or type(sheet.max_col) is not int
        or sheet.max_col < 4
        or sheet.area is None
        or not 0 <= sheet.area[0] <= sheet.area[1] < sheet.max_row
    ):
        raise SetupFailure()
    return sheet


def _scan(client: httpx2.Client, token: str, sheet: SheetMetadata) -> tuple[int, ...]:
    # Scan the entire declared sheet height, including headers and blank tail.
    # Refuse a larger sheet rather than silently truncating the scan.
    found: list[int] = []
    for first in range(0, sheet.max_row, CHUNK_ROWS):
        last = min(first + CHUNK_ROWS - 1, sheet.max_row - 1)
        time.sleep(0.12)
        body = read_wps_json(
            client,
            PATH + "/range_data",
            token,
            params={"row_from": first, "row_to": last, "col_from": 3, "col_to": 3},
        )
        if not isinstance(body, dict) or type(body.get("code")) is not int or body["code"] != 0:
            raise SetupFailure()
        data = body.get("data")
        entries = data.get("range_data") if isinstance(data, dict) else None
        if not isinstance(entries, list) or len(entries) > last - first + 1:
            raise SetupFailure()
        seen: set[int] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise SetupFailure()
            row = nonnegative(entry.get("row_from"))
            if (
                not first <= row <= last
                or nonnegative(entry.get("row_to")) != row
                or nonnegative(entry.get("col_from")) != 3
                or nonnegative(entry.get("col_to")) != 3
                or row in seen
                or entry.get("is_cell_pic") is not False
            ):
                raise SetupFailure()
            seen.add(row)
            raw, display = entry.get("original_cell_value"), entry.get("cell_text")
            if not isinstance(raw, str) or not isinstance(display, str):
                raise SetupFailure()
            if MARKER in (raw, display):
                found.append(row)
    return tuple(found)


def _reconcile(client: httpx2.Client, target: VerifiedTarget, token: str) -> Observation:
    # No network failure or malformed response can authorize a retry.
    metadata = read_metadata(client, target, token)
    sheet = _sheet(metadata)
    rows = _scan(client, token, sheet)
    if len(rows) != 1:
        return Observation.MARKER_NOT_UNIQUE
    time.sleep(0.12)
    row = rows[0]
    response = read_wps_json(
        client,
        PATH + "/range_data",
        token,
        params={"row_from": row, "row_to": row, "col_from": 0, "col_to": 3},
    )
    return classify_readback(scan_complete=True, marker_rows=rows, response=response).observation


def probe_identity_date(
    client: httpx2.Client,
    target: VerifiedTarget,
    token: str,
    sheets: tuple[SheetMetadata, ...],
) -> ProbeResult:
    """Observe a fixed synthetic marker with GET only; never authorize a write.

    A local ledger cannot coordinate separate machines using the same shared
    workbook. Appending requires independently reviewed isolation or server-side
    atomic idempotency; this entry has no opt-in switch to bypass that gate.
    """
    if target.file_id != FILE_ID:
        raise SetupFailure()
    _sheet(sheets)  # Refuse unsupported or unverifiable sheet bounds.
    return ProbeResult(_reconcile(client, target, token), False)
