"""Offline fixed-candidate plan for a future isolated WPS round-trip probe.

No transport, credentials, mutation, persistence or send entry point exists here.
The proposed representations are hypotheses: no WPS behavior is inferred from
this module or its mock tests. A future runner needs a durable pre-send attempt
record, a fully scoped target, and independent reconciliation before any write.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

# One fixed experiment, not a general-purpose business-value encoder.
MARKER = "X20-TEST-IDDATE-20261119-01"
PRODUCTION_DATE = "2026-01-13"
PACKAGE_TEXT = "000123"
# Candidate formula syntax ONLY; not proven to store/return text as required.
PACKAGE_CANDIDATE = '="000123"'
DATE_CANDIDATE = PRODUCTION_DATE


@dataclass(frozen=True, slots=True)
class CandidateCell:
    column: int
    formula: str


@dataclass(frozen=True, slots=True)
class OfflineCandidate:
    marker: str
    cells: tuple[CandidateCell, ...]
    ready_to_send: bool = False
    real_roundtrip_verified: bool = False


def candidate() -> OfflineCandidate:
    """Return only a fixed synthetic shape; no formula is built from user data."""
    return OfflineCandidate(
        marker=MARKER,
        cells=(
            CandidateCell(0, DATE_CANDIDATE),
            CandidateCell(2, PACKAGE_CANDIDATE),
            CandidateCell(3, MARKER),
        ),
    )


def candidate_body() -> dict[str, list[dict[str, int | str]]]:
    """Materialize the fixed candidate request body; never dispatch it."""
    return {
        "range_data": [
            {"col": cell.column, "op_type": "cell_operation_type_formula", "formula": cell.formula}
            for cell in candidate().cells
        ]
    }


class Observation(StrEnum):
    INCOMPLETE = "INCOMPLETE"
    MARKER_NOT_UNIQUE = "MARKER_NOT_UNIQUE"
    NOT_EXACT = "NOT_EXACT"
    EXACT_VALUES_ONLY = "EXACT_VALUES_ONLY"


class NextAction(StrEnum):
    READ_ONLY_RECONCILE_OR_STOP = "READ_ONLY_RECONCILE_OR_STOP"


@dataclass(frozen=True, slots=True)
class ObservationResult:
    observation: Observation
    # Even an exact match is restricted to the observed fixed values; no claim
    # about storage types, future sends, other inputs or production readiness.
    next_action: NextAction = NextAction.READ_ONLY_RECONCILE_OR_STOP
    production_authorized: bool = False


def _result(observation: Observation) -> ObservationResult:
    return ObservationResult(observation)


def classify_readback(
    *, scan_complete: bool, marker_rows: tuple[int, ...], response: object
) -> ObservationResult:
    """Classify fixed candidate after marker scan and one A:D readback.

    ``scan_complete`` and ``marker_rows`` are supplied evidence, not independently
    proven here. A live runner must establish a complete scan of the exact target;
    a mock caller can fabricate either. This function grants no authorization.
    Duplicate/malformed coordinates, missing raw/display fields, or an incomplete
    scan are never promoted to a match.
    """
    if scan_complete is not True or type(marker_rows) is not tuple:
        return _result(Observation.INCOMPLETE)
    if any(type(row) is not int or row < 0 for row in marker_rows):
        return _result(Observation.INCOMPLETE)
    if len(marker_rows) != 1:
        return _result(Observation.MARKER_NOT_UNIQUE)
    row = marker_rows[0]
    if not isinstance(response, dict) or type(response.get("code")) is not int:
        return _result(Observation.INCOMPLETE)
    data = response.get("data")
    entries = data.get("range_data") if isinstance(data, dict) else None
    if response["code"] != 0 or not isinstance(entries, list) or len(entries) > 4:
        return _result(Observation.INCOMPLETE)
    found: dict[int, tuple[str, str]] = {}
    for cell in entries:
        if not isinstance(cell, dict):
            return _result(Observation.INCOMPLETE)
        coords = [cell.get(k) for k in ("row_from", "row_to", "col_from", "col_to")]
        if any(type(value) is not int for value in coords):
            return _result(Observation.INCOMPLETE)
        first_row, last_row, first_col, last_col = coords
        if (
            first_row != row
            or last_row != row
            or first_col != last_col
            or first_col not in (0, 1, 2, 3)
            or first_col in found
            or cell.get("is_cell_pic") is not False
        ):
            return _result(Observation.INCOMPLETE)
        raw, displayed = cell.get("original_cell_value"), cell.get("cell_text")
        if not isinstance(raw, str) or not isinstance(displayed, str):
            return _result(Observation.INCOMPLETE)
        found[first_col] = (raw, displayed)
    expected = {0: PRODUCTION_DATE, 2: PACKAGE_TEXT, 3: MARKER}
    if not expected.keys() <= found.keys():
        return _result(Observation.INCOMPLETE)
    if any(found[col] != (value, value) for col, value in expected.items()):
        return _result(Observation.NOT_EXACT)
    return _result(Observation.EXACT_VALUES_ONLY)
