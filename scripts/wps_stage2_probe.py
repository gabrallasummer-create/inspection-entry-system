"""M5-a 阶段 2：**跨进程**崩溃窗口与恢复探针（范围 §11.6）。

为什么必须是独立进程
--------------------
§11.6 写死：**只用进程内 dict 或 `:memory:` 数据库，不能算"重启恢复"通过**。
所以本单元不做"在同一个 pytest 进程里模拟崩溃"，而是：

* 父进程用 `subprocess.run([sys.executable, "-m", "scripts.wps_stage2_probe", ...])`
  起一个**独立进程**跑"前半段"，按窗口在指定点 `os._exit` 掉；
* mock 的目标行与调用计数**落在 JSON 状态文件**里，认领行落在**临时 SQLite 文件**里，
  两者都在崩溃**之前**就已提交；
* 父进程再起**第二个独立进程**跑恢复，读同一份文件并输出结果。

子进程**不继承**开发库 DSN：DB 与状态文件路径都由命令行显式传入（§11.6 G4）。

窗口与崩溃点（§5.9）
--------------------
| mode                  | 崩溃点                          | 磁盘状态   | 外部写调用 |
|-----------------------|---------------------------------|------------|------------|
| `crash-before-claim`  | 认领事务提交**之前**（W1）      | 无行       | 0          |
| `crash-after-claim`   | 认领已提交、`SENT` 未提交（W2） | `CLAIMED`  | 0          |
| `crash-before-call`   | `SENT` 已提交、未调用外部（W3） | `SENT`     | 0          |
| `crash-after-write`   | 外部写成功、结果未保存（W4/W5） | `SENT`     | 1          |

恢复侧**不**重新选择 current（`ProbeRunPointer(())`），且重入发送（W2 第 ① 路）
必须显式出示 `--claim-token`；不给 ⇒ 拿不出凭证 ⇒ 不发送（编排边界第 6 条）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from src.adapters.wps.claim import ClaimRequest
from src.adapters.wps.idempotency import (
    OperationKeyInputs,
    build_operation_key,
    build_payload_digest,
    build_payload_snapshot,
)
from src.adapters.wps.mock_adapter import (
    CRASH_EXIT_CODE,
    MockFault,
    MockSheetAdapter,
    MockTargetConfig,
)
from src.adapters.wps.sync_log import (
    WpsSyncOperation,
    WpsSyncOperationRepository,
    create_wps_sync_tables,
)
from src.application.wps_sync_service import (
    CandidateSpec,
    RunPointer,
    SyncReport,
    SyncRequest,
    WpsSyncService,
)


class ProbeRunPointer:
    """固定的运行指针源：恢复路径**不得**重新选择 current（§8.3 / `C8-9`）。

    恢复子命令传空元组 ⇒ 若编排在恢复时去查 current，`Service` 会因此判
    `RUN_POINTER_CHANGED`；用例据此断言"恢复路径不查 current"。
    """

    def __init__(self, runs: tuple[RunPointer, ...]) -> None:
        self._runs = runs
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        return self._runs


def build_probe_payload(values: dict[str, str], mapping_version: str) -> tuple[str, str]:
    snapshot = build_payload_snapshot(values)
    return snapshot, build_payload_digest(snapshot.encode("utf-8"), mapping_version)


def read_first_operation_key(session: Session) -> str | None:
    row = session.scalar(select(WpsSyncOperation))
    return None if row is None else str(row.operation_key)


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


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="scripts.wps_stage2_probe")
    sub = parser.add_subparsers(dest="command", required=True)

    attempt = sub.add_parser("attempt", help="跑前半段（可注入崩溃窗口与故障）")
    attempt.add_argument("--db", required=True)
    attempt.add_argument("--state", required=True)
    attempt.add_argument("--mode", required=True)
    attempt.add_argument("--fault", default="")
    attempt.add_argument("--platform", default="kdocs")
    attempt.add_argument("--sheet-kind", default="ksheet_v1")
    attempt.add_argument("--file-id", default="file-aaa")
    attempt.add_argument("--sheet-id", default="sheet-1")
    attempt.add_argument("--batch-id", default="batch-1")
    attempt.add_argument("--run-id", default="run-1")
    attempt.add_argument("--record-key", default="rec-1")
    attempt.add_argument("--values-json", default="")
    attempt.add_argument("--mapping-version", default="map-v1")
    attempt.add_argument("--now", required=True)
    attempt.add_argument("--lease", type=int, default=30)
    attempt.add_argument("--token", default="")
    attempt.add_argument("--human-confirmed", action="store_true")
    attempt.add_argument("--confirmation-ref", default="")
    attempt.add_argument("--reconcile-key", default="记录键")

    recover = sub.add_parser("recover", help="独立进程执行恢复（入口 B 重放）")
    recover.add_argument("--db", required=True)
    recover.add_argument("--state", required=True)
    recover.add_argument("--operation-key", default="")
    recover.add_argument("--platform", default="kdocs")
    recover.add_argument("--sheet-kind", default="ksheet_v1")
    recover.add_argument("--file-id", default="file-aaa")
    recover.add_argument("--sheet-id", default="sheet-1")
    recover.add_argument("--mapping-version", default="map-v1")
    recover.add_argument("--now", required=True)
    recover.add_argument("--lease", type=int, default=30)
    recover.add_argument("--token", default="")
    # 重入发送（W2 第 ① 路）**必须**出示行上当前的 claim_token；不给 ⇒ 不发送。
    recover.add_argument("--claim-token", default="")
    recover.add_argument("--reconcile-key", default="记录键")

    return parser.parse_args(argv)


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _exit_crash(payload: dict[str, Any]) -> None:
    payload["crashed"] = True
    _emit(payload)
    os._exit(CRASH_EXIT_CODE)


def _open_session(db_path: str) -> tuple[Any, Session]:
    engine: Any = create_engine(f"sqlite:///{db_path}")
    create_wps_sync_tables(engine)
    return engine, Session(engine)


def _values(args: argparse.Namespace) -> dict[str, str]:
    if getattr(args, "values_json", ""):
        loaded = json.loads(str(args.values_json))
        return {str(key): str(value) for key, value in loaded.items()}
    # `记录键` = **显式注入的模拟键列**（§4.4 第 2 条），供恢复对账定位。
    return {"批号": "B1", "包号": "P1", "粒径": "12.5", "记录键": "rec-1"}


def _adapter(args: argparse.Namespace, columns: tuple[str, ...]) -> MockSheetAdapter:
    return MockSheetAdapter(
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


def _claim_request(args: argparse.Namespace, values: dict[str, str]) -> tuple[str, str, str]:
    snapshot, digest = build_probe_payload(values, args.mapping_version)
    operation_key = build_operation_key(
        OperationKeyInputs(
            platform=args.platform,
            principal_id="tenant-1",
            file_ref=args.file_id,
            sheet_id=args.sheet_id,
            judgment_run_id=args.run_id,
            record_key=args.record_key,
            op_kind="append",
            operation_discriminator="",
        )
    )
    return snapshot, digest, operation_key


def cmd_attempt(args: argparse.Namespace) -> int:
    now = datetime.fromisoformat(args.now)
    values = _values(args)
    adapter = _adapter(args, tuple(sorted(values)))
    engine, session = _open_session(args.db)
    token = args.token or uuid.uuid4().hex
    run_pointer = ProbeRunPointer(
        (
            RunPointer(
                judgment_run_id=args.run_id,
                input_digest="digest-1",
                status="active",
                record_count=1,
                is_current=True,
            ),
        )
    )
    service = WpsSyncService(
        session=session,
        adapter=adapter,
        run_pointer=run_pointer,
        probe=adapter,
        clock=lambda: now,
        lease_seconds=args.lease,
        token_factory=lambda: token,
        reconcile_key_column=args.reconcile_key or None,
    )

    if args.mode == "crash-before-claim":
        _exit_crash({"kind": "attempt", "mode": args.mode, "operation_key": ""})

    if args.mode in {"crash-after-claim", "crash-before-call", "crash-after-write"}:
        # 直接走仓储，把崩溃点**精确**落在认领之后 / SENT 之后（§5.9 W2 / W3）。
        snapshot, digest, operation_key = _claim_request(args, values)
        repo = WpsSyncOperationRepository(session)
        claimed = repo.claim(
            ClaimRequest(
                platform=args.platform,
                principal_id="tenant-1",
                file_id=args.file_id,
                file_token=None,
                sheet_id=args.sheet_id,
                judgment_run_id=args.run_id,
                record_key=args.record_key,
                op_kind="append",
                operation_discriminator="",
                payload_snapshot=snapshot,
                mapping_version=args.mapping_version,
                payload_digest=digest,
            ),
            operation_key=operation_key,
            claim_token=token,
            now=now,
            lease_seconds=args.lease,
        )
        if claimed.handle is None:
            _emit({"kind": "attempt", "mode": args.mode, "error": "claim_not_granted"})
            engine.dispose()
            return 1
        if args.mode == "crash-after-claim":
            _exit_crash({"kind": "attempt", "mode": args.mode, "operation_key": operation_key})
        outcome = repo.mark_sent(claimed.handle, now=now)
        if args.mode == "crash-before-call":
            _exit_crash(
                {
                    "kind": "attempt",
                    "mode": args.mode,
                    "operation_key": operation_key,
                    "mark_sent": outcome.value,
                }
            )
        # W4/W5：外部写**已成功并落盘**（mock 在返回前 `_flush`），结果尚未保存。
        # 崩溃发生在 `_persist_result` 之前 ⇒ 磁盘 `SENT` + 目标 1 行 + 写调用 1。
        adapter.append_rows(args.file_id, args.sheet_id, [[values[c] for c in sorted(values)]])
        _exit_crash(
            {
                "kind": "attempt",
                "mode": args.mode,
                "operation_key": operation_key,
                "mark_sent": outcome.value,
                "written_before_crash": True,
            }
        )

    if args.fault:
        adapter.inject(MockFault(kind=args.fault))

    request = SyncRequest(
        batch_id=args.batch_id,
        platform=args.platform,
        principal_id="tenant-1",
        file_id=args.file_id,
        file_token=None,
        sheet_id=args.sheet_id,
        record_key=args.record_key,
        op_kind="append",
        operation_discriminator="",
        values=values,
        mapping_version=args.mapping_version,
        candidate=CandidateSpec(batch_column="批号", package_column="包号"),
        human_confirmed=args.human_confirmed,
        confirmation_ref=args.confirmation_ref,
    )
    report = service.new_sync(request)
    _emit({"kind": "attempt", "mode": args.mode, **report_to_dict(report)})
    engine.dispose()
    return 0


def cmd_recover(args: argparse.Namespace) -> int:
    now = datetime.fromisoformat(args.now)
    # 列顺序必须与 attempt 一致（列名字典序），否则回读会把值映射到错误的列。
    adapter = _adapter(args, tuple(sorted(("批号", "包号", "粒径", "记录键"))))
    engine, session = _open_session(args.db)
    operation_key = args.operation_key or read_first_operation_key(session) or ""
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
            "kind": "recover",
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
    if args.command == "attempt":
        return cmd_attempt(args)
    return cmd_recover(args)


if __name__ == "__main__":
    sys.exit(main())
