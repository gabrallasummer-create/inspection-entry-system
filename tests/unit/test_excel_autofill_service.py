from __future__ import annotations

import datetime as dt
import io

import openpyxl
import pytest

from src.application.excel_autofill_service import (
    ExcelAutofillError,
    autofill_workbook,
    inspect_workbook,
)


def _factory_workbook_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "TEST-500"
    ws["G4"] = "D00"
    ws["H4"] = "D10"
    ws["I4"] = "D50"
    ws["L4"] = "振实\n密度"
    ws["M4"] = "比表面积"
    ws["N4"] = "报告比表"
    ws["O4"] = "磁性物"
    ws["R4"] = "水分"
    # Right-hand SPC summary block separated by >= 2 blank columns — must NOT collide!
    ws["Y4"] = "D10"
    ws["Z4"] = "D50"
    # Identity headers at row 19
    ws["A19"] = "生产日期"
    ws["B19"] = "班组"
    ws["C19"] = "序号"
    ws["D19"] = "批次"
    # Existing populated row 20
    ws["A20"] = dt.date(2026, 11, 20)
    ws["A20"].number_format = "yyyy/mm/dd"
    ws["B20"] = "1-1"
    ws["C20"] = "1"
    ws["D20"] = "261120-1"
    ws["G20"] = 4.5
    ws["H20"] = 8.2
    ws["I20"] = 14.3
    ws["L20"] = 1.09
    ws["M20"] = 2.65
    ws["N20"] = "=M20-0.5"
    # Trailing formula-only row 21 — must be ignored when finding next_data_row!
    ws["N21"] = "=M21-0.5"
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def test_inspect_and_autofill_factory_multi_row_workbook() -> None:
    raw = _factory_workbook_bytes()
    info = inspect_workbook(raw)
    assert len(info.sheets) == 1
    sheet = info.sheets[0]
    assert sheet.name == "TEST-500"
    assert sheet.header_rows == (4, 19)
    assert sheet.last_populated_row == 20
    assert sheet.next_data_row == 21
    assert sheet.reported_ssa_formula_offset == -0.5

    col_by_key = {c.key: c.column for c in sheet.mapped_columns}
    assert col_by_key["production_date"] == "A"
    assert col_by_key["d10"] == "H"  # NOT right-hand SPC col Y!
    assert col_by_key["d50"] == "I"  # NOT right-hand SPC col Z!
    assert col_by_key["ssa"] == "M"
    assert col_by_key["reported_ssa"] == "N"

    result = autofill_workbook(
        raw,
        sheet_name="TEST-500",
        rows=[
            {
                "production_date": "2026-11-21",
                "batch_no": "TH261121",
                "d00": "4.612",
                "d10": "8.45",
                "d50": "14.51",
                "tap_density": "1.08",
                "ssa": "2.70",
                "unmapped_extra": "ignored",
            }
        ],
        file_name="stats.xlsx",
    )
    assert result.readback_verified is True
    assert result.start_row == 21
    assert result.end_row == 21
    assert result.skipped_fields == ("unmapped_extra",)
    assert result.output_file_name == "stats_已自动填入.xlsx"

    wb = openpyxl.load_workbook(io.BytesIO(result.output_bytes), data_only=False)
    ws = wb["TEST-500"]
    assert ws["A21"].value == dt.datetime(2026, 11, 21, 0, 0)
    assert ws["D21"].value == "TH261121"
    assert ws["G21"].value == 4.612
    assert ws["M21"].value == 2.7
    assert ws["N21"].value == "=M21-0.5"
    assert ws["N20"].value == "=M20-0.5"  # Existing row untouched
    wb.close()


def test_inspect_and_autofill_single_row_sheet() -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Sheet1"
    ws.append(["日期", "批号", "D10", "D50", "水分"])
    ws.append(["2026/11/01", "B1", 8.1, 14.0, 0.05])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()

    info = inspect_workbook(buf.getvalue())
    assert info.sheets[0].next_data_row == 3

    res = autofill_workbook(
        buf.getvalue(),
        sheet_name="Sheet1",
        rows=[{"production_date": "2026-11-02", "batch_no": "B2", "d10": "8.2", "d50": "14.1"}],
    )
    assert res.start_row == 3
    assert res.readback_verified is True


def test_autofill_rejects_invalid_format_and_unknown_sheet() -> None:
    with pytest.raises(ExcelAutofillError) as exc:
        inspect_workbook(b"not-a-zip-file")
    assert exc.value.code == "WORKBOOK_FORMAT_UNSUPPORTED"

    raw = _factory_workbook_bytes()
    with pytest.raises(ExcelAutofillError) as exc2:
        autofill_workbook(raw, sheet_name="MISSING", rows=[{"d10": "8.0"}])
    assert exc2.value.code == "SHEET_NOT_FOUND"
