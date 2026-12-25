"""Live WPS 365 writeback assembly for ``WpsSyncService``.

Requires ``wps_mode == "live"``, a clean SQLAlchemy session, an explicit
``LiveEtWriteAdapter`` instance, and a non-None ``ConfirmationGate`` (fail-closed).
Never accepts mock adapters or skips confirmation gating.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from sqlalchemy.orm import Session

from src.adapters.wps.errors import ErrorCode, WpsUsageError
from src.adapters.wps.live_et_write_adapter import LiveEtWriteAdapter
from src.adapters.wps.sync_log import WpsSyncOperationRepository
from src.application.wps_confirmation_gate import ConfirmationGate
from src.application.wps_sync_service import (
    RunPointerSource,
    TargetProbe,
    WpsSyncService,
)

__all__ = ("build_wps_live_write_service",)


def build_wps_live_write_service(
    *,
    wps_mode: str,
    session: Session,
    adapter: LiveEtWriteAdapter,
    run_pointer: RunPointerSource,
    probe: TargetProbe,
    clock: Callable[[], datetime],
    confirmation_gate: ConfirmationGate | None,
    lease_seconds: int = 30,
    token_factory: Callable[[], str] | None = None,
    repository: WpsSyncOperationRepository | None = None,
    reconcile_key_column: str | None = None,
) -> WpsSyncService:
    """Assemble ``WpsSyncService`` wired to a live ``LiveEtWriteAdapter``."""
    if wps_mode != "live":
        raise WpsUsageError(
            ErrorCode.USAGE_ERROR,
            f"live write service requires wps_mode='live', got {wps_mode!r}",
        )
    if not isinstance(adapter, LiveEtWriteAdapter):
        raise WpsUsageError(ErrorCode.USAGE_ERROR, "live write service requires LiveEtWriteAdapter")
    if session.new or session.dirty or session.deleted:
        raise WpsUsageError(ErrorCode.USAGE_ERROR, "session not clean")
    if confirmation_gate is None or not callable(getattr(confirmation_gate, "verify", None)):
        raise WpsUsageError(
            ErrorCode.USAGE_ERROR,
            "live write service requires an explicit ConfirmationGate",
        )
    if token_factory is not None:
        return WpsSyncService(
            session=session,
            adapter=adapter,
            run_pointer=run_pointer,
            probe=probe,
            clock=clock,
            lease_seconds=lease_seconds,
            token_factory=token_factory,
            repository=repository,
            reconcile_key_column=reconcile_key_column,
            confirmation_gate=confirmation_gate,
        )
    return WpsSyncService(
        session=session,
        adapter=adapter,
        run_pointer=run_pointer,
        probe=probe,
        clock=clock,
        lease_seconds=lease_seconds,
        repository=repository,
        reconcile_key_column=reconcile_key_column,
        confirmation_gate=confirmation_gate,
    )
