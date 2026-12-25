"""Verify selected header coordinates on the four previously identified sheets."""

from typing import Any

import httpx2

from src.adapters.wps.legacy_sheet_layout import (
    BATCH_COLUMN,
    LEGACY_LAYOUTS,
    MEASURED_SURFACE_COLUMN,
    PACKAGE_COLUMN,
    REPORTED_SURFACE_COLUMN,
)
from src.adapters.wps.local_setup_protocol import SetupFailure
from src.adapters.wps.readonly_worksheets import (
    SheetMetadata,
    VerifiedTarget,
    nonnegative,
    read_wps_json,
)

FILE_ID = "DEMO_FILE_ID_001"
SHEET_IDS = tuple(layout.sheet_id for layout in LEGACY_LAYOUTS.values())
IDENTITY = {0: "生产日期", 1: "班组", PACKAGE_COLUMN: "序号", BATCH_COLUMN: "批次"}
SURFACE = {MEASURED_SURFACE_COLUMN: "比表面积", REPORTED_SURFACE_COLUMN: "报告比表"}


def _verify_range(body: Any, row: int, titles: dict[int, str]) -> None:
    if not isinstance(body, dict) or type(body.get("code")) is not int or body["code"] != 0:
        raise SetupFailure()
    data = body.get("data")
    cells = data.get("range_data") if isinstance(data, dict) else None
    left, right = min(titles), max(titles)
    if not isinstance(cells, list) or len(cells) > right - left + 1:
        raise SetupFailure()

    covered: set[int] = set()
    matched: set[int] = set()
    for cell in cells:
        if not isinstance(cell, dict):
            raise SetupFailure()
        start, end = nonnegative(cell.get("col_from")), nonnegative(cell.get("col_to"))
        if (
            nonnegative(cell.get("row_from")) != row
            or nonnegative(cell.get("row_to")) != row
            or not left <= start <= end <= right
        ):
            raise SetupFailure()
        columns = set(range(start, end + 1))
        if covered & columns:
            raise SetupFailure()
        covered.update(columns)
        if columns.intersection(titles):
            if start != end or cell.get("is_cell_pic") is not False:
                raise SetupFailure()
            title = cell.get("cell_text")
            if not isinstance(title, str) or title.strip() != titles[start]:
                raise SetupFailure()
            matched.add(start)
    if matched != set(titles):
        raise SetupFailure()


def verify_headers(
    client: httpx2.Client, target: VerifiedTarget, token: str, sheets: tuple[SheetMetadata, ...]
) -> None:
    expected = tuple((name, layout.sheet_id) for name, layout in LEGACY_LAYOUTS.items())
    if target.file_id != FILE_ID or tuple((s.name, s.sheet_id) for s in sheets) != expected:
        raise SetupFailure()

    for sheet in sheets:
        layout = LEGACY_LAYOUTS[sheet.name]
        metals = layout.metals_start_column
        is_tg = metals == 21
        identity = (layout.identity_header_row, IDENTITY if is_tg else {**IDENTITY, 4: "发货批次"})
        measurements = (
            3,
            {**SURFACE, metals - 1: "石墨化度", metals: "Fe"}
            if is_tg
            else {**SURFACE, metals: "Fe", metals + 1: "Cr"},
        )
        path = f"/v7/sheets/{target.file_id}/worksheets/{sheet.sheet_id}/range_data"
        for row, titles in (identity, measurements):
            left, right = min(titles), max(titles)
            if row >= sheet.max_row or right >= sheet.max_col:
                raise SetupFailure()
            body = read_wps_json(
                client,
                path,
                token,
                params={"row_from": row, "row_to": row, "col_from": left, "col_to": right},
            )
            _verify_range(body, row, titles)
