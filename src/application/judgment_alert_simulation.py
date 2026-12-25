"""Offline delivery validation for the current saved judgment."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from sqlalchemy.orm import Session, sessionmaker

from src.application.audit_service import AuditEvent, AuditService
from src.application.judgment_query_service import JudgmentAlertCandidate, JudgmentQueryService

# "X20A" distinguishes a simulation database from every other SQLite file.
_APPLICATION_ID = 0x58323041


def _initialize_simulation_file(connection: sqlite3.Connection) -> None:
    application_id = connection.execute("PRAGMA application_id").fetchone()[0]
    objects = connection.execute(
        "SELECT name, type FROM sqlite_schema WHERE substr(name, 1, 7) != 'sqlite_'"
    ).fetchall()
    if application_id == _APPLICATION_ID and objects == [("alert_simulation", "table")]:
        return
    if application_id != 0 or objects:
        raise ValueError("alert simulation requires a dedicated SQLite file")
    connection.execute(
        """CREATE TABLE alert_simulation (
            alert_key TEXT PRIMARY KEY NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('in_progress', 'delivered', 'uncertain'))
        )"""
    )
    connection.execute(f"PRAGMA application_id = {_APPLICATION_ID}")


@dataclass(frozen=True, slots=True)
class AlertSimulationResult:
    status: str
    alert_key: str | None = None


class AlertSimulationService:
    """Exercise durable deduplication in a separate, local SQLite simulation file."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        simulation_file: Path,
        mock_sink: Callable[[JudgmentAlertCandidate], None],
    ) -> None:
        self._query = JudgmentQueryService(factory)
        self._audit = AuditService(factory)
        self._simulation_file = simulation_file
        self._mock_sink = mock_sink

    def run(self, batch_id: str) -> AlertSimulationResult:
        preview = self._query.preview_alert(batch_id)
        candidate = preview.candidate
        if candidate is None:
            return AlertSimulationResult(preview.status)
        key = candidate.alert_key
        trace = uuid4().hex

        # Commit the claim before invoking the sink. A separate process sees the
        # same claim, even if the winner exits before recording the outcome.
        with closing(sqlite3.connect(self._simulation_file)) as connection:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                _initialize_simulation_file(connection)
                claim = connection.execute(
                    """INSERT INTO alert_simulation (alert_key, status)
                       VALUES (?, 'in_progress') ON CONFLICT(alert_key) DO NOTHING""",
                    (key,),
                )
                if claim.rowcount == 0:
                    existing = connection.execute(
                        "SELECT status FROM alert_simulation WHERE alert_key = ?", (key,)
                    ).fetchone()
                    return AlertSimulationResult(existing[0], key)
                self._audit.batch_event(
                    event=AuditEvent.ALERT_PUSH,
                    batch_id=batch_id,
                    trace_id=trace,
                    after={"mode": "mock", "status": "started", "alert_key": key},
                )

            status = "delivered"
            try:
                self._mock_sink(candidate)
            except Exception:
                # The sink may have accepted the message before raising.
                status = "uncertain"
            with connection:
                updated = connection.execute(
                    "UPDATE alert_simulation SET status = ? WHERE alert_key = ?",
                    (status, key),
                )
                if updated.rowcount != 1:
                    raise RuntimeError("alert simulation claim disappeared")
        self._audit.batch_event(
            event=AuditEvent.ALERT_PUSH,
            batch_id=batch_id,
            trace_id=trace,
            after={"mode": "mock", "status": status, "alert_key": key},
        )
        return AlertSimulationResult(status, key)
