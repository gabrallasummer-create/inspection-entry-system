"""M5-a 阶段 2：判定侧边界 —— current 选择与"发送前 / 发送后"切换（§10、§10.2）。

落在 §12 的 C8 组（10 条）：

* `C8-1` 无 current ⇒ 拒绝（不取"最新一条"兜底）
* `C8-2` 多 current ⇒ 拒绝（不取第一条）
* `C8-3` current 为阻断运行 / `record_count == 0` ⇒ 拒绝
* `C8-4` 发送前 current 改变 ⇒ 报 `RUN_POINTER_CHANGED` 且**未发送**
* `C8-5` `input_digest` 相同**不替代**定位：仍按 `judgment_run_id` 区分
* `C8-6` 运行身份可审计：认领行含 `judgment_run_id`
* `C8-7`（静态）不复制判定逻辑：不 import 判定 / 版本选择符号
* `C8-8` 发送后 current 改变 ⇒ **不得**报 `NOT_SENT`，只加诊断
* `C8-9` 历史恢复**不重新选择** current
* `C8-10`（静态）恢复与重放路径**不出现**版本选择调用

**§11.2 没给 C8 指定文件**，故单列本文件；用例族与验收条目照申请清单不变。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from src.adapters.wps.mock_adapter import MockSheetAdapter, MockTargetConfig
from src.adapters.wps.ports import SyncStatus
from src.adapters.wps.sync_log import WpsSyncOperation, create_wps_sync_tables
from src.application.wps_sync_service import (
    CandidateSpec,
    RunPointer,
    SyncRequest,
    WpsSyncService,
)

T0 = datetime(2026, 10, 9, 5, 0, 0)
LEASE_SECONDS = 30
FILE_ID = "file-aaa"
SHEET_ID = "sheet-1"
MAP_VERSION = "map-v1"
BATCH_ID = "batch-1"
RECONCILE_KEY_COLUMN = "记录键"
VALUES = {"批号": "B1", "包号": "P1", "粒径": "12.5", "记录键": "rec-1"}
COLUMNS = tuple(sorted(VALUES))


class _StaticRunPointer:
    def __init__(self, runs: tuple[RunPointer, ...]) -> None:
        self._runs = runs
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        return self._runs


class _SwitchingRunPointer:
    """第 `switch_at` 次查询起换一个 current（用于制造"发送前 / 发送后"两种切换）。"""

    def __init__(self, first: RunPointer, second: RunPointer, switch_at: int) -> None:
        self._first = first
        self._second = second
        self._switch_at = switch_at
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        return (self._second,) if self.calls >= self._switch_at else (self._first,)


@dataclass
class _Env:
    session: Session
    adapter: MockSheetAdapter
    service: WpsSyncService


def _run(run_id: str = "run-1", **overrides: object) -> RunPointer:
    base = {
        "judgment_run_id": run_id,
        "input_digest": "digest-1",
        "status": "active",
        "record_count": 1,
        "is_current": True,
    }
    base.update(overrides)
    return RunPointer(**base)  # type: ignore[arg-type]


def _build(tmp_path: Path, run_pointer: object, *, db: str = "wps.sqlite") -> _Env:
    engine = create_engine(f"sqlite:///{tmp_path / db}")
    create_wps_sync_tables(engine)
    session = Session(engine)
    adapter = MockSheetAdapter(
        MockTargetConfig(
            platform="kdocs",
            sheet_kind="ksheet_v1",
            file_id=FILE_ID,
            sheet_id=SHEET_ID,
            columns=COLUMNS,
            mapping_version=MAP_VERSION,
        ),
        tmp_path / "target.json",
    )
    service = WpsSyncService(
        session=session,
        adapter=adapter,
        run_pointer=run_pointer,  # type: ignore[arg-type]
        probe=adapter,
        clock=lambda: T0,
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-A",
        reconcile_key_column=RECONCILE_KEY_COLUMN,
    )
    return _Env(session=session, adapter=adapter, service=service)


def _request() -> SyncRequest:
    return SyncRequest(
        batch_id=BATCH_ID,
        platform="kdocs",
        principal_id="tenant-1",
        file_id=FILE_ID,
        file_token=None,
        sheet_id=SHEET_ID,
        record_key="rec-1",
        op_kind="append",
        operation_discriminator="",
        values=dict(VALUES),
        mapping_version=MAP_VERSION,
        candidate=CandidateSpec(batch_column="批号", package_column="包号"),
    )


def test_c8_1_no_current_is_rejected(tmp_path: Path) -> None:
    env = _build(tmp_path, _StaticRunPointer(()))
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.NOT_SENT
    assert report.error_code == "RUN_NO_CURRENT"
    assert report.write_calls == 0


def test_c8_2_multiple_current_is_rejected(tmp_path: Path) -> None:
    env = _build(tmp_path, _StaticRunPointer((_run("run-1"), _run("run-2"))))
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.NOT_SENT
    assert report.error_code == "RUN_MULTIPLE_CURRENT"
    assert report.write_calls == 0


def test_c8_3_blocked_run_is_rejected(tmp_path: Path) -> None:
    env = _build(tmp_path, _StaticRunPointer((_run(status="blocked"),)))
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.NOT_SENT
    assert report.error_code == "RUN_BLOCKED"


def test_c8_3_empty_run_is_rejected(tmp_path: Path) -> None:
    env = _build(tmp_path, _StaticRunPointer((_run(record_count=0),)))
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.NOT_SENT
    assert report.error_code == "RUN_EMPTY"


def test_c8_4_current_changed_before_send_blocks(tmp_path: Path) -> None:
    """第 2 次查询（发送前门禁）发现 current 变了 ⇒ 阻断且**未发送**。"""
    pointer = _SwitchingRunPointer(_run("run-1"), _run("run-2"), switch_at=2)
    env = _build(tmp_path, pointer)
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.NOT_SENT
    assert report.error_code == "RUN_POINTER_CHANGED"
    assert "RUN_POINTER_CHANGED" in report.diagnostics
    assert report.write_calls == 0
    assert env.adapter.row_count() == 0


def test_c8_5_same_input_digest_still_distinguished_by_run_id(tmp_path: Path) -> None:
    """两条 run 摘要相同 ⇒ 仍按 `judgment_run_id` 定位，不靠摘要替代。"""
    pointer = _StaticRunPointer((_run("run-1"), _run("run-2", is_current=False)))
    env = _build(tmp_path, pointer)
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert report.judgment_run_id == "run-1"


def test_c8_6_run_identity_is_auditable(tmp_path: Path) -> None:
    env = _build(tmp_path, _StaticRunPointer((_run("run-7"),)))
    report = env.service.new_sync(_request())
    row = env.session.scalar(
        select(WpsSyncOperation).where(WpsSyncOperation.operation_key == report.operation_key)
    )
    assert row is not None
    assert row.judgment_run_id == "run-7"


def test_c8_7_judgment_logic_is_not_reimplemented() -> None:
    root = Path(__file__).resolve().parents[2]
    offenders: list[str] = []
    for rel in (
        "src/application/wps_sync_service.py",
        "src/adapters/wps/ports.py",
        "src/adapters/wps/claim.py",
        "src/adapters/wps/sync_log.py",
        "src/adapters/wps/mock_adapter.py",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        if "select_spec_version" in text or "select_by_exact_version" in text:
            offenders.append(rel)
    assert offenders == []


def test_c8_8_current_changed_after_send_is_not_not_sent(tmp_path: Path) -> None:
    """发送后 current 改变 ⇒ 只加诊断，**不得**报 `NOT_SENT`（会让调用方盲目重试）。"""
    pointer = _SwitchingRunPointer(_run("run-1"), _run("run-2"), switch_at=3)
    env = _build(tmp_path, pointer)
    report = env.service.new_sync(_request())
    assert report.status is not SyncStatus.NOT_SENT
    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert "RUN_POINTER_CHANGED" in report.diagnostics


def test_c8_9_recovery_does_not_reselect_current(tmp_path: Path) -> None:
    pointer = _StaticRunPointer((_run(),))
    env = _build(tmp_path, pointer)
    report = env.service.new_sync(_request())
    calls_before = pointer.calls
    env.service.replay(report.operation_key)
    assert pointer.calls == calls_before


def test_c8_10_recovery_path_has_no_version_selection() -> None:
    # 相对路径在本机 pytest 的 cwd 下不可靠，一律用 `__file__` 定位工程根。
    root = Path(__file__).resolve().parents[2]
    source = (root / "src/application/wps_sync_service.py").read_text(encoding="utf-8")
    # 只取 `replay` **方法体**：截到下一个同类缩进的 `def` 为止。
    # 不截断的话会把后面的 `_run_pointer_changed` 也算进来（它本来就该查 current），
    # 断言就永远为真或永远为假都分不清 —— 这里要验的正是"恢复路径本身不查 current"。
    replay_body = source.split("def replay", 1)[1].split("\n    def ", 1)[0]
    assert "select_spec_version" not in replay_body
    assert "select_by_exact_version" not in replay_body
    assert "_run_pointer.current_runs" not in replay_body
