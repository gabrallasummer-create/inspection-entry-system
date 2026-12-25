"""M5-a 阶段 2 R1 返修：**接管**与**重放**的跨进程探针（§11.6）。

与 `scripts/wps_stage2_probe.py` 的分工
---------------------------------------
`wps_stage2_probe.py` 是**崩溃窗口**探针：按 §5.9 的窗口在指定点 `os._exit`。
本文件是**接管 / 重放**探针：不崩溃、正常退出、把结构化结果打到 stdout。
两者互不改动 —— 本文件是**新增**文件，不是对既有探针的修改。

为什么接管也必须放在独立进程里
------------------------------
复核方点名的 P1-1 是："跨进程重入时，编排**无法区分**行上当前的 `claim_token`
是初始认领来的，还是接管（takeover）来的"。若接管与重放发生在同一个进程里，
进程内还留着 `ClaimHandle` 对象，`kind` 是调用方自己声明的 —— 那样验出来的
"跨进程"不成立。故本探针把**每一次**数据库变更都放进独立进程：
父进程只**读**磁盘上的 SQLite 文件与 JSON 状态文件，不做任何写。

子命令
------
* `takeover` —— 对既有认领行执行**超时接管**，把新 token 打到 stdout；
* `replay`   —— 打开**同一份** SQLite 文件与 JSON 状态文件，执行入口 B 重放。

路径全部由命令行显式传入（§11.6 G4），不继承父进程 DSN；DB 是**临时 SQLite 文件**，
不是 `:memory:`（§11.6 硬要求）。
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from src.adapters.wps.mock_adapter import MockSheetAdapter, MockTargetConfig
from src.adapters.wps.sync_log import (
    WpsSyncOperation,
    WpsSyncOperationRepository,
    create_wps_sync_tables,
)
from src.application.wps_sync_service import RunPointer, SyncReport, WpsSyncService

# 与 `wps_stage2_probe.py` 的 `_values()` 保持**逐列一致**：列顺序不同会让回读
# 把值映射到错误的列，测到的就不再是目标形态。
VALUES: dict[str, str] = {"批号": "B1", "包号": "P1", "粒径": "12.5", "记录键": "rec-1"}


class ProbeRunPointer:
    """固定的运行指针源：重放路径**不得**重新选择 current（§8.3 / `C8-9`）。"""

    def __init__(self, runs: tuple[RunPointer, ...]) -> None:
        self._runs = runs
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        return self._runs


def report_to_dict(report: SyncReport) -> dict[str, Any]:
    return {
        "operation_key": report.operation_key,
        "status": report.status.value,
        "error_code": report.error_code,
        "db_state_unconfirmed": report.db_state_unconfirmed,
        "write_calls": report.write_calls,
        "target_rows": report.target_rows,
        "judgment_run_id": report.judgment_run_id,
        "diagnostics": list(report.diagnostics),
    }


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _open_session(db_path: str) -> tuple[Any, Session]:
    engine: Any = create_engine(f"sqlite:///{db_path}")
    create_wps_sync_tables(engine)
    return engine, Session(engine)


def _first_operation_key(session: Session) -> str:
    found = session.scalar(select(WpsSyncOperation.operation_key))
    return "" if found is None else str(found)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="scripts.wps_stage2_r1_probe")
    sub = parser.add_subparsers(dest="command", required=True)

    takeover = sub.add_parser("takeover", help="独立进程执行超时接管，输出新 token")
    takeover.add_argument("--db", required=True)
    takeover.add_argument("--operation-key", default="")
    takeover.add_argument("--now", required=True)
    takeover.add_argument("--lease", type=int, default=30)
    takeover.add_argument("--token", default="")

    replay = sub.add_parser("replay", help="独立进程执行入口 B 重放")
    replay.add_argument("--db", required=True)
    replay.add_argument("--state", required=True)
    replay.add_argument("--operation-key", default="")
    replay.add_argument("--platform", default="kdocs")
    replay.add_argument("--sheet-kind", default="ksheet_v1")
    replay.add_argument("--file-id", default="file-aaa")
    replay.add_argument("--sheet-id", default="sheet-1")
    replay.add_argument("--mapping-version", default="map-v1")
    replay.add_argument("--now", required=True)
    replay.add_argument("--lease", type=int, default=30)
    replay.add_argument("--token", default="")
    # 重入发送**必须**出示行上当前的 claim_token；不给 ⇒ 拿不出凭证 ⇒ 不发送。
    replay.add_argument("--claim-token", default="")
    replay.add_argument("--reconcile-key", default="记录键")

    return parser.parse_args(argv)


def cmd_takeover(args: argparse.Namespace) -> int:
    now = datetime.fromisoformat(args.now)
    engine, session = _open_session(args.db)
    operation_key = args.operation_key or _first_operation_key(session)
    token = args.token or uuid.uuid4().hex
    result = WpsSyncOperationRepository(session).takeover(
        operation_key=operation_key,
        new_claim_token=token,
        now=now,
        lease_seconds=args.lease,
    )
    _emit(
        {
            "kind": "takeover",
            "operation_key": operation_key,
            "outcome": result.outcome.value,
            "claim_token": token,
            "handle_kind": None if result.handle is None else result.handle.kind.value,
            "claim_expires_at": (
                None if result.handle is None else result.handle.claim_expires_at.isoformat()
            ),
        }
    )
    engine.dispose()
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    now = datetime.fromisoformat(args.now)
    columns = tuple(sorted(VALUES))
    adapter = MockSheetAdapter(
        MockTargetConfig(
            platform=args.platform,
            sheet_kind=args.sheet_kind,
            file_id=args.file_id,
            sheet_id=args.sheet_id,
            columns=columns,
            mapping_version=args.mapping_version,
        ),
        Path(args.state),
    )
    engine, session = _open_session(args.db)
    operation_key = args.operation_key or _first_operation_key(session)
    run_pointer = ProbeRunPointer(())
    service = WpsSyncService(
        session=session,
        adapter=adapter,
        run_pointer=run_pointer,
        probe=adapter,
        clock=lambda: now,
        lease_seconds=args.lease,
        token_factory=lambda: args.token or uuid.uuid4().hex,
        reconcile_key_column=args.reconcile_key or None,
    )
    before_calls = adapter.write_call_count()
    before_rows = adapter.row_count()
    report = service.replay(operation_key, claim_token=args.claim_token or None)
    _emit(
        {
            "kind": "replay",
            "operation_key": operation_key,
            "claim_token_presented": bool(args.claim_token),
            "before_write_calls": before_calls,
            "before_rows": before_rows,
            "run_pointer_calls": run_pointer.calls,
            **report_to_dict(report),
        }
    )
    engine.dispose()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.command == "takeover":
        return cmd_takeover(args)
    return cmd_replay(args)


if __name__ == "__main__":
    sys.exit(main())
