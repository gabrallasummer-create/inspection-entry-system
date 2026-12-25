"""Zero-based coordinates verified for the first four packaging worksheets."""

from dataclasses import dataclass

from src.adapters.wps.readonly_worksheets import SHEET_NAMES

PACKAGE_COLUMN = 2
BATCH_COLUMN = 3
MEASURED_SURFACE_COLUMN = 12
REPORTED_SURFACE_COLUMN = 13


@dataclass(frozen=True)
class LegacySheetLayout:
    sheet_id: str
    identity_header_row: int
    metals_start_column: int

    @property
    def first_data_row(self) -> int:
        return self.identity_header_row + 1


LEGACY_LAYOUTS = dict(
    zip(
        SHEET_NAMES,
        (
            LegacySheetLayout("46", 18, 21),
            LegacySheetLayout("102", 18, 21),
            LegacySheetLayout("47", 19, 20),
            LegacySheetLayout("101", 19, 20),
        ),
        strict=True,
    )
)
