"""Mock写回装配工厂：装配WpsSyncService用于隔离Mock写目标。"""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from src.adapters.wps.errors import ErrorCode, WpsUsageError
from src.adapters.wps.mock_adapter import MockSheetAdapter, MockTargetConfig
from src.adapters.wps.sync_log import WpsSyncOperationRepository
from src.application.wps_confirmation_gate import ConfirmationGate
from src.application.wps_sync_service import (
    RunPointerSource,
    TargetProbe,
    WpsSyncService,
)


def build_wps_mock_write_service(
    *,
    session: Session,
    config: MockTargetConfig,
    state_path: Path,
    run_pointer: RunPointerSource,
    probe_factory: Callable[[MockSheetAdapter], TargetProbe],
    clock: Callable[[], datetime],
    lease_seconds: int = 30,
    token_factory: Callable[[], str] | None = None,
    repository: WpsSyncOperationRepository | None = None,
    reconcile_key_column: str | None = None,
    confirmation_gate: ConfirmationGate | None = None,
) -> WpsSyncService:
    """装配Mock写服务。

    - 前置拒绝session.new/dirty/deleted非空：抛WpsUsageError/USAGE_ERROR，
      零adapter文件写入、零probe调用、零commit/rollback，session原状态保留。
    - 固定构造MockSheetAdapter(config, state_path)，不创建真实client。
    - probe_factory绑定实际创建的adapter。
    - token_factory=None时省略，让WpsSyncService原默认生效。
    - 工厂不创建/迁移DB；session/engine/临时目录由caller拥有。
    """
    if session.new or session.dirty or session.deleted:
        raise WpsUsageError(ErrorCode.USAGE_ERROR, "session not clean")
    adapter = MockSheetAdapter(config, state_path)
    probe = probe_factory(adapter)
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
