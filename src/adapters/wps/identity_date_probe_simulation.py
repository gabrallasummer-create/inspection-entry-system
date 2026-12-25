"""In-memory simulation of the fixed identifier/date probe; never performs HTTP.

This model only exercises control-flow contracts. Rows and target verification are
synthetic and do not prove any WPS behavior or authorize an actual request.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from src.adapters.wps.identity_date_probe_candidate import (
    MARKER,
    PACKAGE_TEXT,
    PRODUCTION_DATE,
    Observation,
    classify_readback,
)
from src.adapters.wps.identity_date_probe_ledger import AttemptState, prepare_attempt


class SendMode(StrEnum):
    ACKNOWLEDGED = "acknowledged"
    TIMEOUT_AFTER_APPLY = "timeout_after_apply"
    TIMEOUT_BEFORE_APPLY = "timeout_before_apply"


class SimulationOutcome(StrEnum):
    OBSERVED_EXACT = "observed_exact"
    OBSERVED_OTHER = "observed_other"
    RECONCILE_ONLY = "reconcile_only"
    STOP = "stop"


@dataclass(frozen=True, slots=True)
class SyntheticRow:
    """Already observed raw/display pairs, or None for an empty cell."""

    date: tuple[str, str] | None = None
    package: tuple[str, str] | None = None
    marker: tuple[str, str] | None = None


@dataclass(slots=True)
class SyntheticTable:
    """Standalone in-memory fixture; scan includes every row in this list.

    Not a live adapter: this object has no URL, callbacks, network, credentials,
    arbitrary payloads, or APIs for modifying an existing row.
    """

    rows: list[SyntheticRow] = field(default_factory=list)
    target_matches_fixture: bool = True
    scan_succeeds: bool = True
    read_succeeds: bool = True
    send_mode: SendMode = SendMode.ACKNOWLEDGED
    send_attempts: int = 0

    def scan(self) -> tuple[int, ...]:
        if not self.scan_succeeds:
            raise ValueError("synthetic scan failure")
        return tuple(i for i, row in enumerate(self.rows) if row.marker and MARKER in row.marker)

    def append_fixed(self) -> None:
        self.send_attempts += 1
        if self.send_mode is not SendMode.TIMEOUT_BEFORE_APPLY:
            self.rows.append(
                SyntheticRow(
                    (PRODUCTION_DATE, PRODUCTION_DATE),
                    (PACKAGE_TEXT, PACKAGE_TEXT),
                    (MARKER, MARKER),
                )
            )
        if self.send_mode is not SendMode.ACKNOWLEDGED:
            raise TimeoutError("simulated ambiguous response")

    def read_row(self, row_number: int) -> object:
        if not self.read_succeeds:
            raise ValueError("synthetic read failure")
        row = self.rows[row_number]
        cells = []
        for column, pair in ((0, row.date), (2, row.package), (3, row.marker)):
            if pair is not None:
                cells.append(
                    {
                        "row_from": row_number,
                        "row_to": row_number,
                        "col_from": column,
                        "col_to": column,
                        "is_cell_pic": False,
                        "original_cell_value": pair[0],
                        "cell_text": pair[1],
                    }
                )
        return {"code": 0, "data": {"range_data": cells}}


def _reconcile(table: SyntheticTable) -> SimulationOutcome:
    try:
        rows = table.scan()
        if len(rows) != 1:
            return SimulationOutcome.RECONCILE_ONLY
        result = classify_readback(
            scan_complete=True, marker_rows=rows, response=table.read_row(rows[0])
        )
    except (ValueError, IndexError):
        return SimulationOutcome.RECONCILE_ONLY
    return (
        SimulationOutcome.OBSERVED_EXACT
        if result.observation is Observation.EXACT_VALUES_ONLY
        else SimulationOutcome.OBSERVED_OTHER
    )


def run_simulation(table: SyntheticTable, directory: Path) -> SimulationOutcome:
    """Run one simulated attempt or reconcile. Never grants real send permission.

    Safety properties apply only to this in-memory model and the same trusted
    local ledger directory. A future live runner requires a separate design and
    review of target, full scan, locking, credentials, and send boundary.
    """
    if type(table) is not SyntheticTable or table.target_matches_fixture is not True:
        return SimulationOutcome.STOP
    if type(table.send_mode) is not SendMode:
        return SimulationOutcome.STOP
    try:
        rows = table.scan()
    except ValueError:
        return SimulationOutcome.STOP
    # Marker already present without a trustworthy prior attempt: never create a
    # new sentinel to claim it. Existing sentinel status is checked first.
    if rows:
        from src.adapters.wps.identity_date_probe_ledger import ATTEMPT_NAME

        if not (directory / ATTEMPT_NAME).exists():
            return SimulationOutcome.STOP
    ledger = prepare_attempt(directory)
    if ledger.state is AttemptState.STOP_UNTRUSTED:
        return SimulationOutcome.STOP
    if ledger.state is AttemptState.RECONCILE_ONLY:
        return _reconcile(table)
    if rows:
        # Cannot legitimately be PREPARED_OFFLINE after a preexisting marker.
        return SimulationOutcome.STOP
    # A request may have been applied: never retry, only observe.
    with suppress(TimeoutError):
        table.append_fixed()
    return _reconcile(table)
