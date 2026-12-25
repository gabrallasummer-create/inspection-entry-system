"""Lossless Excel (.xlsx) workbook inspection and auto-fill service.

Supports both simple single-row-header spreadsheets and complex multi-row factory
statistical workbooks (e.g. measurement headers on row 4, identity headers on row
19/20, right-hand SPC summary blocks, and pre-filled formula rows). Never alters
original files; always returns a verified updated copy in memory.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import io
import re
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath
from typing import Any

import openpyxl
from openpyxl.cell.cell import Cell
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from src.application.scan_table_extractor import (
    FIELD_BY_KEY,
    IDENTITY_KEYS,
    MEASUREMENT_KEYS,
    match_canonical_key,
)

MAX_WORKBOOK_BYTES = 30_000_000
MAX_FILL_ROWS = 500
_XLSX_MAGIC = b"PK\x03\x04"
_COL_LETTER_RE = re.compile(r"^[A-Z]{1,3}$")
_SSA_FORMULA_RE = re.compile(r"^=([A-Z]{1,3})\d+\s*-\s*0\.5$", re.I)
_ISO_DATE_RE = re.compile(r"^(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})$")
_SUBHEADER_MARKERS: frozenset[str] = frozenset(
    {
        "单位",
        "lsl",
        "usl",
        "下限",
        "上限",
        "内控",
        "目标",
        "标准",
        "m2/g",
        "g/cm³",
        "g/cm3",
        "um",
        "ppm",
    }
)


class ExcelAutofillError(Exception):
    """Structured error carrying HTTP status, stable code, message and optional hint."""

    def __init__(self, status: int, code: str, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.hint = hint


@dataclass(frozen=True, slots=True)
class MappedColumnInfo:
    key: str
    label: str
    column: str
    header_text: str
    header_row: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "column": self.column,
            "header_text": self.header_text,
            "header_row": self.header_row,
        }


@dataclass(frozen=True, slots=True)
class SheetInspectInfo:
    name: str
    header_rows: tuple[int, ...]
    first_data_row: int
    last_populated_row: int
    next_data_row: int
    mapped_columns: tuple[MappedColumnInfo, ...]
    reported_ssa_formula_offset: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "header_rows": list(self.header_rows),
            "first_data_row": self.first_data_row,
            "last_populated_row": self.last_populated_row,
            "next_data_row": self.next_data_row,
            "mapped_columns": [col.to_dict() for col in self.mapped_columns],
            "reported_ssa_formula_offset": self.reported_ssa_formula_offset,
        }


@dataclass(frozen=True, slots=True)
class WorkbookInspectResult:
    sheets: tuple[SheetInspectInfo, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"sheets": [sheet.to_dict() for sheet in self.sheets]}


@dataclass(frozen=True, slots=True)
class FilledCellRecord:
    cell: str
    row: int
    column: str
    field_key: str
    field_label: str
    value: Any
    formula: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "cell": self.cell,
            "row": self.row,
            "column": self.column,
            "field_key": self.field_key,
            "field_label": self.field_label,
            "value": self.value,
            "formula": self.formula,
        }


@dataclass(frozen=True, slots=True)
class ExcelAutofillResult:
    sheet_name: str
    start_row: int
    end_row: int
    rows_written: int
    filled_cells: tuple[FilledCellRecord, ...]
    skipped_fields: tuple[str, ...]
    readback_verified: bool
    output_file_name: str
    output_bytes: bytes
    output_sha256: str


def _validate_workbook_bytes(xlsx_bytes: bytes) -> None:
    if not xlsx_bytes:
        raise ExcelAutofillError(400, "WORKBOOK_EMPTY", "上传的 Excel 文件为空。")
    if len(xlsx_bytes) > MAX_WORKBOOK_BYTES:
        raise ExcelAutofillError(
            413,
            "WORKBOOK_TOO_LARGE",
            f"Excel 文件超过上限（最大 {MAX_WORKBOOK_BYTES // 1_000_000} MB）。",
        )
    if not xlsx_bytes.startswith(_XLSX_MAGIC):
        raise ExcelAutofillError(
            415,
            "WORKBOOK_FORMAT_UNSUPPORTED",
            "仅支持标准 .xlsx 格式的 Excel 文件。",
            hint="如果文件是旧版 .xls，请先在 Excel/WPS 中另存为 .xlsx。",
        )


def _load_workbook(xlsx_bytes: bytes) -> openpyxl.Workbook:
    _validate_workbook_bytes(xlsx_bytes)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
    except Exception as exc:
        raise ExcelAutofillError(
            400,
            "WORKBOOK_PARSE_FAILED",
            "无法解析上传的 Excel 文件，可能已损坏或受密码保护。",
        ) from exc


def _row_header_matches(
    ws: Worksheet,
    row_idx: int,
    *,
    max_scan_col: int,
    stop_on_gap: bool = True,
) -> dict[int, tuple[str, str]]:
    """Scan a row left-to-right for canonical headers.

    When ``stop_on_gap`` is true, stop after >= 4 consecutive empty cells once we
    have matched >= 3 headers (so sparse test sheets still connect, while far-right
    SPC summary blocks stay isolated).
    """
    matches: dict[int, tuple[str, str]] = {}
    empty_streak = 0
    for col_idx in range(1, max_scan_col + 1):
        val = ws.cell(row=row_idx, column=col_idx).value
        if val is None or (isinstance(val, str) and not val.strip()):
            if len(matches) >= 3:
                empty_streak += 1
                if stop_on_gap and empty_streak >= 4:
                    break
            continue
        empty_streak = 0
        if not isinstance(val, str):
            continue
        if stop_on_gap and len(matches) >= 3 and val.strip() in {"项目", "LSL", "USL"}:
            break
        key = match_canonical_key(val)
        if key is not None:
            matches[col_idx] = (key, val.strip().replace("\n", " "))
    return matches


def _is_subheader_row(ws: Worksheet, row_idx: int, max_scan_col: int) -> bool:
    hits = 0
    non_empty = 0
    for col_idx in range(1, min(max_scan_col, 25) + 1):
        val = ws.cell(row=row_idx, column=col_idx).value
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        non_empty += 1
        if isinstance(val, str):
            low = val.strip().lower().replace(" ", "")
            if any(marker in low for marker in _SUBHEADER_MARKERS) or low.startswith(
                (">", "<", "＞", "＜", "≤", "≥")
            ):
                hits += 1
    return non_empty > 0 and hits >= max(1, min(2, non_empty))


def _inspect_sheet(ws: Worksheet) -> SheetInspectInfo:
    max_row = ws.max_row or 0
    max_col = min(ws.max_column or 0, 80)
    header_scan_rows = min(max_row, 25)

    # 1. Pick measurement header row (most canonical measurement keys in left block).
    meas_row = 0
    meas_matches: dict[int, tuple[str, str]] = {}
    for r in range(1, header_scan_rows + 1):
        row_map = _row_header_matches(ws, r, max_scan_col=max_col, stop_on_gap=True)
        meas_count = sum(1 for key, _ in row_map.values() if key in MEASUREMENT_KEYS)
        best_count = sum(1 for key, _ in meas_matches.values() if key in MEASUREMENT_KEYS)
        if meas_count > best_count or (
            meas_count == best_count and meas_count > 0 and len(row_map) > len(meas_matches)
        ):
            meas_row = r
            meas_matches = row_map

    # 2. Pick identity header row (at or below measurement row).
    id_row = meas_row
    id_matches: dict[int, tuple[str, str]] = {}
    start_id = meas_row if meas_row > 0 else 1
    for r in range(start_id, header_scan_rows + 1):
        # Scan only the left identity region when separating from a right-hand SPC summary.
        row_map = _row_header_matches(ws, r, max_scan_col=min(max_col, 12), stop_on_gap=False)
        id_count = sum(1 for key, _ in row_map.values() if key in IDENTITY_KEYS)
        best_id_count = sum(1 for key, _ in id_matches.values() if key in IDENTITY_KEYS)
        if id_count > best_id_count:
            id_row = r
            id_matches = row_map

    combined_by_col: dict[int, tuple[str, str, int]] = {}
    if meas_row > 0:
        for col_idx, (key, text) in meas_matches.items():
            combined_by_col[col_idx] = (key, text, meas_row)
    if id_row > 0:
        for col_idx, (key, text) in id_matches.items():
            if col_idx <= 12 or key in IDENTITY_KEYS:
                combined_by_col[col_idx] = (key, text, id_row)

    # Deduplicate by canonical key (keep leftmost column).
    seen_keys: set[str] = set()
    mapped: list[MappedColumnInfo] = []
    for col_idx in sorted(combined_by_col):
        key, text, hrow = combined_by_col[col_idx]
        if key in seen_keys:
            continue
        seen_keys.add(key)
        spec = FIELD_BY_KEY[key]
        mapped.append(
            MappedColumnInfo(
                key=key,
                label=spec.label,
                column=get_column_letter(col_idx),
                header_text=text,
                header_row=hrow,
            )
        )

    header_rows = tuple(sorted({r for r in (meas_row, id_row) if r > 0}))
    first_data_row = (max(header_rows) + 1) if header_rows else 1
    while first_data_row <= max_row and _is_subheader_row(ws, first_data_row, max_col):
        first_data_row += 1

    # Detect last genuinely populated row (ignoring formula-only derived columns like reported_ssa).
    primary_cols = [
        openpyxl.utils.column_index_from_string(col.column)
        for col in mapped
        if col.key != "reported_ssa"
    ]
    last_populated_row = 0
    if primary_cols and max_row >= first_data_row:
        for r in range(first_data_row, max_row + 1):
            has_data = False
            for col_idx in primary_cols:
                val = ws.cell(row=r, column=col_idx).value
                if val is None:
                    continue
                if isinstance(val, str):
                    stripped = val.strip()
                    if not stripped or stripped.startswith("="):
                        continue
                has_data = True
                break
            if has_data:
                last_populated_row = r

    next_data_row = (
        (last_populated_row + 1) if last_populated_row >= first_data_row else first_data_row
    )

    # Check if reported_ssa column follows the `=M{r}-0.5` formula pattern.
    reported_ssa_offset: float | None = None
    rep_col = next((c.column for c in mapped if c.key == "reported_ssa"), None)
    ssa_col = next((c.column for c in mapped if c.key == "ssa"), None)
    if rep_col is not None and ssa_col is not None:
        rep_idx = openpyxl.utils.column_index_from_string(rep_col)
        sample_rows = [
            r
            for r in (
                first_data_row,
                first_data_row + 1,
                last_populated_row,
                last_populated_row - 1,
            )
            if r >= first_data_row and r <= max_row
        ]
        for sr in sample_rows:
            raw_val = ws.cell(row=sr, column=rep_idx).value
            if isinstance(raw_val, str):
                m = _SSA_FORMULA_RE.match(raw_val.strip())
                if m and m.group(1).upper() == ssa_col.upper():
                    reported_ssa_offset = -0.5
                    break

    return SheetInspectInfo(
        name=ws.title,
        header_rows=header_rows,
        first_data_row=first_data_row,
        last_populated_row=last_populated_row,
        next_data_row=next_data_row,
        mapped_columns=tuple(mapped),
        reported_ssa_formula_offset=reported_ssa_offset,
    )


def inspect_workbook(xlsx_bytes: bytes) -> WorkbookInspectResult:
    """Inspect every worksheet of an uploaded ``.xlsx`` workbook."""
    wb = _load_workbook(xlsx_bytes)
    sheets = tuple(_inspect_sheet(ws) for ws in wb.worksheets)
    wb.close()
    return WorkbookInspectResult(sheets=sheets)


def _copy_cell_style(src: Cell, dst: Cell) -> None:
    if src.has_style:
        dst.font = copy.copy(src.font)
        dst.border = copy.copy(src.border)
        dst.fill = copy.copy(src.fill)
        dst.number_format = src.number_format
        dst.alignment = copy.copy(src.alignment)


def _parse_numeric(value: str) -> float | None:
    text = value.strip().replace(",", "")
    if not text:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    return float(dec)


def _parse_date_if_template_expects_date(value: str, template_cell: Cell | None) -> dt.date | str:
    text = value.strip()
    m = _ISO_DATE_RE.match(text)
    if not m:
        return text
    try:
        parsed = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return text
    if template_cell is not None and (
        isinstance(template_cell.value, (dt.date, dt.datetime)) or template_cell.is_date
    ):
        return parsed
    return parsed.strftime("%Y/%m/%d")


def _output_file_name(orig_name: str) -> str:
    stem = PurePosixPath(orig_name.replace("\\", "/")).stem.strip() or "workbook"
    return f"{stem}_已自动填入.xlsx"


def autofill_workbook(
    xlsx_bytes: bytes,
    *,
    sheet_name: str,
    rows: Sequence[Mapping[str, str]],
    column_overrides: Mapping[str, str] | None = None,
    file_name: str = "workbook.xlsx",
) -> ExcelAutofillResult:
    """Append structured rows into ``sheet_name`` on an in-memory copy and verify read-back."""
    if not rows:
        raise ExcelAutofillError(400, "NO_ROWS_TO_FILL", "请至少选择或填写一行数据后再填入。")
    if len(rows) > MAX_FILL_ROWS:
        raise ExcelAutofillError(400, "TOO_MANY_ROWS", f"单次最多自动填入 {MAX_FILL_ROWS} 行数据。")

    wb = _load_workbook(xlsx_bytes)
    if sheet_name not in wb.sheetnames:
        wb.close()
        raise ExcelAutofillError(404, "SHEET_NOT_FOUND", f"工作簿中不存在工作表：{sheet_name}")

    ws = wb[sheet_name]
    info = _inspect_sheet(ws)
    col_map: dict[str, str] = {col.key: col.column for col in info.mapped_columns}
    if column_overrides:
        for key, col_letter in column_overrides.items():
            clean_col = col_letter.strip().upper()
            if not clean_col:
                col_map.pop(key, None)
                continue
            if not _COL_LETTER_RE.match(clean_col):
                wb.close()
                raise ExcelAutofillError(
                    400,
                    "INVALID_COLUMN_OVERRIDE",
                    f"列字母不合法：{key} -> {col_letter}",
                )
            col_map[key] = clean_col

    if not col_map:
        wb.close()
        raise ExcelAutofillError(
            422,
            "NO_MAPPED_COLUMNS",
            f"工作表 {sheet_name} 未识别到可写入的表头列，请手动指定列映射。",
        )

    start_row = info.next_data_row
    template_row = info.last_populated_row if info.last_populated_row >= info.first_data_row else 0
    filled_records: list[FilledCellRecord] = []
    skipped_set: set[str] = set()
    expected_readback: dict[str, Any] = {}

    for offset, row_data in enumerate(rows):
        target_row = start_row + offset
        ssa_written_num: float | None = None
        ssa_col_letter = col_map.get("ssa")

        for field_key, raw_val in row_data.items():
            text = str(raw_val).strip()
            if not text:
                continue
            mapped_col = col_map.get(field_key)
            if mapped_col is None:
                skipped_set.add(field_key)
                continue
            col_idx = openpyxl.utils.column_index_from_string(mapped_col)
            dst_cell = ws.cell(row=target_row, column=col_idx)
            tpl_cell = ws.cell(row=template_row, column=col_idx) if template_row > 0 else None
            if tpl_cell is not None:
                _copy_cell_style(tpl_cell, dst_cell)

            spec = FIELD_BY_KEY.get(field_key)
            label = spec.label if spec is not None else field_key
            write_val: Any
            if spec is not None and spec.numeric:
                parsed_num = _parse_numeric(text)
                write_val = parsed_num if parsed_num is not None else text
                if field_key == "ssa" and parsed_num is not None:
                    ssa_written_num = parsed_num
            elif field_key == "production_date":
                write_val = _parse_date_if_template_expects_date(text, tpl_cell)
            else:
                write_val = text

            dst_cell.value = write_val
            coord = f"{mapped_col}{target_row}"
            expected_readback[coord] = write_val
            filled_records.append(
                FilledCellRecord(
                    cell=coord,
                    row=target_row,
                    column=mapped_col,
                    field_key=field_key,
                    field_label=label,
                    value=write_val.isoformat() if isinstance(write_val, dt.date) else write_val,
                )
            )

        # Auto-write reported_ssa = M{row}-0.5 formula if template has that column/pattern
        # and the caller did not explicitly supply reported_ssa.
        rep_col_letter = col_map.get("reported_ssa")
        has_explicit_rep = bool(str(row_data.get("reported_ssa", "")).strip())
        if (
            rep_col_letter is not None
            and ssa_col_letter is not None
            and ssa_written_num is not None
            and not has_explicit_rep
        ):
            formula = f"={ssa_col_letter}{target_row}-0.5"
            rep_idx = openpyxl.utils.column_index_from_string(rep_col_letter)
            dst_rep = ws.cell(row=target_row, column=rep_idx)
            if template_row > 0:
                _copy_cell_style(ws.cell(row=template_row, column=rep_idx), dst_rep)
            dst_rep.value = formula
            rep_coord = f"{rep_col_letter}{target_row}"
            expected_readback[rep_coord] = formula
            filled_records.append(
                FilledCellRecord(
                    cell=rep_coord,
                    row=target_row,
                    column=rep_col_letter,
                    field_key="reported_ssa",
                    field_label=FIELD_BY_KEY["reported_ssa"].label,
                    value=round(ssa_written_num - 0.5, 4),
                    formula=formula,
                )
            )

    if not filled_records:
        wb.close()
        raise ExcelAutofillError(
            422,
            "NO_VALUES_WRITTEN",
            "没有匹配到可写入目标工作表的有效数值，请检查列映射或输入行。",
        )

    out_buf = io.BytesIO()
    wb.save(out_buf)
    wb.close()
    output_bytes = out_buf.getvalue()

    # Independent read-back verification against the serialized bytes.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        verify_wb = openpyxl.load_workbook(io.BytesIO(output_bytes), data_only=False)
    try:
        vws = verify_wb[sheet_name]
        for coord, expected in expected_readback.items():
            actual = vws[coord].value
            if isinstance(expected, dt.date) and isinstance(actual, dt.datetime):
                matched = actual.date() == expected
            elif isinstance(expected, float) and isinstance(actual, (int, float)):
                matched = abs(float(actual) - expected) <= 1e-9
            else:
                matched = actual == expected
            if not matched:
                raise ExcelAutofillError(
                    500,
                    "READBACK_VERIFICATION_FAILED",
                    f"写回校验失败：单元格 {coord} 期望 {expected!r}，读回 {actual!r}",
                )
    finally:
        verify_wb.close()

    end_row = start_row + len(rows) - 1
    return ExcelAutofillResult(
        sheet_name=sheet_name,
        start_row=start_row,
        end_row=end_row,
        rows_written=len(rows),
        filled_cells=tuple(filled_records),
        skipped_fields=tuple(sorted(skipped_set)),
        readback_verified=True,
        output_file_name=_output_file_name(file_name),
        output_bytes=output_bytes,
        output_sha256=hashlib.sha256(output_bytes).hexdigest(),
    )
