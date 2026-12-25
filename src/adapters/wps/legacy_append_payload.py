"""Build C/D/M cells for synthetic legacy append probes."""

import re
from decimal import Decimal
from typing import TypedDict

from src.adapters.wps.legacy_sheet_layout import (
    BATCH_COLUMN,
    MEASURED_SURFACE_COLUMN,
    PACKAGE_COLUMN,
)

# This endpoint transports literal values through its formula operation.
# Only synthetic markers are supported until business identifiers round-trip as text.
_IDENTIFIER = re.compile(r"X20-TEST-[A-Z0-9][A-Z0-9_-]{0,54}")


class AppendCell(TypedDict):
    col: int
    op_type: str
    formula: str


def build_synthetic_append_cells(
    *, package_no: str, batch_no: str, measured_surface: Decimal | None
) -> list[AppendCell]:
    if not _IDENTIFIER.fullmatch(package_no) or not _IDENTIFIER.fullmatch(batch_no):
        raise ValueError("batch and package identifiers are outside the verified append format")
    values = {PACKAGE_COLUMN: package_no, BATCH_COLUMN: batch_no}
    if measured_surface is not None:
        if (
            not measured_surface.is_finite()
            or measured_surface < 0
            or abs(measured_surface.adjusted()) > 32
            or len(measured_surface.as_tuple().digits) > 32
        ):
            raise ValueError("invalid measured surface")
        values[MEASURED_SURFACE_COLUMN] = format(measured_surface, "f") if measured_surface else "0"
    return [
        {"col": column, "op_type": "cell_operation_type_formula", "formula": value}
        for column, value in values.items()
    ]
