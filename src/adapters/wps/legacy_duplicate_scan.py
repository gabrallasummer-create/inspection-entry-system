"""Read-only C/D duplicate observation for the four verified legacy layouts."""

from collections.abc import Set
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from src.adapters.wps.errors import WpsSyncError
from src.adapters.wps.et_http_policy import WpsHttpPolicyError
from src.adapters.wps.legacy_sheet_layout import BATCH_COLUMN, LEGACY_LAYOUTS, PACKAGE_COLUMN
from src.adapters.wps.ports import Cell
from src.adapters.wps.readonly_headers import FILE_ID
from src.adapters.wps.readonly_worksheets import SheetMetadata

_MAX_ROWS = 4096
_ROWS_PER_READ = 96


class RangeReader(Protocol):
    def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple[Cell, ...]: ...


class DuplicateObservation(StrEnum):
    NOT_OBSERVED = "not_observed"
    REVIEW_REQUIRED = "review_required"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True, slots=True)
class DuplicateScan:
    observation: DuplicateObservation
    row_indices: tuple[int, ...] = ()


def _identity_values(
    cells: tuple[Cell, ...], low: int, high: int
) -> dict[int, dict[int, Set[str]]] | None:
    by_row: dict[int, dict[int, Set[str]]] = {}
    for cell in cells:
        if (
            type(cell.row) is not int
            or not low <= cell.row <= high
            or type(cell.col) is not int
            or cell.col not in (PACKAGE_COLUMN, BATCH_COLUMN)
            or not isinstance(cell.value, str)
            or not isinstance(cell.display, str)
        ):
            return None
        row = by_row.setdefault(cell.row, {})
        if cell.col in row:
            return None
        row[cell.col] = {cell.value, cell.display} - {""}
    return by_row


def scan_legacy_duplicates(
    reader: RangeReader, sheet: SheetMetadata, *, batch_no: str, package_no: str
) -> DuplicateScan:
    """Observe pairs on one verified sheet. An empty result grants no send permission."""
    incomplete = DuplicateScan(DuplicateObservation.INCOMPLETE)
    layout = LEGACY_LAYOUTS.get(sheet.name)
    if (
        layout is None
        or sheet.sheet_id != layout.sheet_id
        or type(sheet.max_row) is not int
        or not layout.first_data_row < sheet.max_row <= _MAX_ROWS
        or type(sheet.max_col) is not int
        or sheet.max_col <= BATCH_COLUMN
        or sheet.area is None
        or not 0 <= sheet.area[0] <= sheet.area[1] < sheet.max_row
        or not isinstance(batch_no, str)
        or not isinstance(package_no, str)
        or not batch_no.strip()
        or not package_no.strip()
        or max(len(batch_no), len(package_no)) > 64
    ):
        return incomplete
    matches: list[int] = []
    for start in range(layout.first_data_row, sheet.max_row, _ROWS_PER_READ):
        end = min(start + _ROWS_PER_READ - 1, sheet.max_row - 1)
        try:
            cells = reader.find_rows(
                FILE_ID, sheet.sheet_id, f"range:{start}:{end}:{PACKAGE_COLUMN}:{BATCH_COLUMN}"
            )
        except (WpsSyncError, WpsHttpPolicyError):
            return incomplete
        rows = _identity_values(cells, start, end)
        if rows is None:
            return incomplete
        for index, columns in rows.items():
            packages = columns.get(PACKAGE_COLUMN, set())
            batches = columns.get(BATCH_COLUMN, set())
            # Raw and displayed values can disagree (for example 123 and 000123).
            # A partial matching pair also requires an operator to inspect the row.
            if (package_no in packages and (batch_no in batches or not batches)) or (
                batch_no in batches and not packages
            ):
                matches.append(index)
    if matches:
        return DuplicateScan(DuplicateObservation.REVIEW_REQUIRED, tuple(sorted(matches)))
    return DuplicateScan(DuplicateObservation.NOT_OBSERVED)
