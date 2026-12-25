"""M5-a 阶段 2：同步日志存什么 / 不存什么 + 两个入口与重放（范围 §11.2 #18）。

落在 §12 的 C6 组（11 条）与 `C9-3c`（发送 / 快照 / 重放三者逐字节一致）：

* `C6-1`  认领行含 §8.1 全部 ✅ 字段（含 `human_confirmed` / `confirmation_ref`）
* `C6-2`  不存什么：无 token 原文、无整表内容、`request_hash` 是哈希不是原文
* `C6-3`  载荷快照不变式：按**权威编码**可复算
* `C6-4`  重放取得到原载荷：**不是**读当前数据重建
* `C6-5`  快照缺失 / 校验失败 ⇒ `REPLAY_REFUSED`，**不得**用当前值替换历史值
* `C6-6`  对已 `CONFIRMED_WRITTEN` 的 key 重放 ⇒ 目标表行数不变
* `C6-7`  补偿写入不在本单元（静态：无自动补偿路径，"回滚"字样带 §8.5 限定）
* `C6-8`  重放未命中 ⇒ 不新建、不发外部请求
* `C6-9`  脱敏**不替换**待写单元格值：快照里没有 `***`，可逐字节恢复
* `C6-10` 两个入口分离：`replay()` **没有**认领分支（静态）
* `C6-11` §8.3 分流表逐格：载荷来源 / 未命中处置 / current 要求 / 是否允许发送
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session
from test_wps_confirmation_gate import FixtureGate

from src.adapters.wps.errors import ErrorCode
from src.adapters.wps.idempotency import (
    expected_payload_digest,
    parse_payload_snapshot,
    restore_written_values,
)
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
RUN_ID = "run-1"
BATCH_ID = "batch-1"
RECONCILE_KEY_COLUMN = "记录键"
VALUES = {"批号": "B1", "包号": "P1", "粒径": "12.5", "记录键": "rec-1"}
COLUMNS = tuple(sorted(VALUES))

# §8.1 认领行**必须**承载的字段（本段逐条断言非空的那些）。
REQUIRED_FIELDS = (
    "operation_key",
    "claim_token",
    "claim_expires_at",
    "platform",
    "principal_id",
    "file_id",
    "sheet_id",
    "judgment_run_id",
    "record_key",
    "op_kind",
    # `operation_discriminator` **故意不在**这一组：首次操作的合法取值就是**空串**
    # （`C3-10` 里复测/更正才带区分值）。它仍然**必须**落库，故在 `C6-1` 里单独断言。
    "payload_snapshot",
    "mapping_version",
    "payload_digest",
    "status",
    "attempt_count",
    "created_at",
    "updated_at",
)


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _RunPointer:
    def __init__(self, runs: tuple[RunPointer, ...]) -> None:
        self._runs = runs
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        return self._runs


@dataclass
class _Env:
    session: Session
    adapter: MockSheetAdapter
    service: WpsSyncService
    run_pointer: _RunPointer


def _build(tmp_path: Path, *, db: str = "wps.sqlite", state: str = "target.json") -> _Env:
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
        tmp_path / state,
    )
    run_pointer = _RunPointer(
        (
            RunPointer(
                judgment_run_id=RUN_ID,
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
        clock=_Clock(T0),
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-A",
        reconcile_key_column=RECONCILE_KEY_COLUMN,
    )
    return _Env(session=session, adapter=adapter, service=service, run_pointer=run_pointer)


def _request(
    *,
    human_confirmed: bool = False,
    confirmation_ref: str = "",
    discriminator: str = "",
) -> SyncRequest:
    return SyncRequest(
        batch_id=BATCH_ID,
        platform="kdocs",
        principal_id="tenant-1",
        file_id=FILE_ID,
        file_token=None,
        sheet_id=SHEET_ID,
        record_key="rec-1",
        op_kind="append",
        operation_discriminator=discriminator,
        values=dict(VALUES),
        mapping_version=MAP_VERSION,
        candidate=CandidateSpec(batch_column="批号", package_column="包号"),
        human_confirmed=human_confirmed,
        confirmation_ref=confirmation_ref,
    )


def _row(env: _Env, operation_key: str) -> WpsSyncOperation:
    row = env.session.scalar(
        select(WpsSyncOperation).where(WpsSyncOperation.operation_key == operation_key)
    )
    assert row is not None
    return row


def _rows_count(env: _Env) -> int:
    return len(env.session.scalars(select(WpsSyncOperation)).all())


def test_c6_1_claim_row_carries_required_fields(tmp_path: Path) -> None:
    env = _build(tmp_path)
    env.service._confirmation_gate = FixtureGate()
    report = env.service.new_sync(
        replace(
            _request(human_confirmed=True, confirmation_ref="ref-1"),
            requires_human_confirmation=True,
        )
    )
    row = _row(env, report.operation_key)
    for name in REQUIRED_FIELDS:
        assert getattr(row, name) not in (None, ""), name
    assert row.human_confirmed is True
    assert row.confirmation_ref == "ref-1"
    assert row.via and row.target_locator and row.row_key
    # 首次操作 ⇒ 区分值为空串（合法）；复测/更正的区分值**确实**落进同一列。
    assert row.operation_discriminator == ""
    retest = env.service.new_sync(
        _request(
            discriminator="retest-1",
            human_confirmed=True,
            confirmation_ref="ref-2",
        )
    )
    assert _row(env, retest.operation_key).operation_discriminator == "retest-1"


def test_c6_2_claim_row_stores_no_raw_secrets_or_sheet_dump(tmp_path: Path) -> None:
    env = _build(tmp_path)
    report = env.service.new_sync(_request())
    row = _row(env, report.operation_key)
    table = WpsSyncOperation.__table__
    # `table.columns` 迭代出来的是 `Column` 对象（对它做 `in` 会抛
    # `NotImplementedError`），列名要取 `.keys()`。
    column_names = tuple(table.columns.keys())
    assert "access_token" not in column_names
    assert "refresh_token" not in column_names
    assert not any("sheet_content" in name or "整表" in name for name in column_names)
    # 请求/响应只存摘要，不存原文。
    assert row.request_hash is None or len(str(row.request_hash)) <= 64
    assert len(str(row.response_digest)) <= 64
    assert "B1" not in str(row.request_hash or "")


def test_c6_3_payload_snapshot_invariant(tmp_path: Path) -> None:
    env = _build(tmp_path)
    report = env.service.new_sync(_request())
    row = _row(env, report.operation_key)
    assert expected_payload_digest(str(row.payload_snapshot), str(row.mapping_version)) == str(
        row.payload_digest
    )


def test_c6_4_replay_uses_stored_snapshot_not_current_data(tmp_path: Path) -> None:
    env = _build(tmp_path)
    report = env.service.new_sync(_request())
    # 目标行在写入后被他人改过 ⇒ 重放**仍**取当初的快照，不是读当前数据重建。
    env.adapter.update_rows(FILE_ID, SHEET_ID, "row-1", [["B1", "P1", "99.9", "rec-1"]])
    replayed = env.service.replay(report.operation_key)
    assert replayed.receipt is not None
    assert replayed.receipt.written_values == tuple(VALUES[column] for column in COLUMNS)
    assert "99.9" not in replayed.receipt.written_values


def test_c6_5_damaged_snapshot_refuses_replay(tmp_path: Path) -> None:
    env = _build(tmp_path)
    report = env.service.new_sync(_request())
    # 计数基准必须取**改坏快照之前**的那一次写入：本用例要验的是"重放不再写"，
    # 不是"全程 0 次写" —— 前一次成功的写入是真的发生过的（写调用 1）。
    before_calls = env.adapter.write_call_count()
    before_rows = env.adapter.row_count()
    env.session.execute(
        update(WpsSyncOperation)
        .where(WpsSyncOperation.operation_key == report.operation_key)
        .values(payload_snapshot="{not-json")
    )
    env.session.commit()
    replayed = env.service.replay(report.operation_key)
    assert replayed.status is SyncStatus.REPLAY_REFUSED
    assert replayed.write_calls == before_calls
    assert env.adapter.row_count() == before_rows
    # 拒绝的原因是**可定位**的：快照形状坏掉有自己的错误码，不是笼统失败。
    assert ErrorCode.PAYLOAD_SNAPSHOT_INVALID.value in replayed.diagnostics


def test_c6_6_replay_of_confirmed_row_adds_nothing(tmp_path: Path) -> None:
    env = _build(tmp_path)
    report = env.service.new_sync(_request())
    before = env.adapter.row_count()
    replayed = env.service.replay(report.operation_key)
    assert replayed.status is SyncStatus.CONFIRMED_WRITTEN
    assert env.adapter.row_count() == before
    assert replayed.write_calls == 1


def test_c6_7_no_compensating_write_path_exists(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    offenders: list[str] = []
    for rel in (
        "src/application/wps_sync_service.py",
        "src/adapters/wps/mock_adapter.py",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        if "compensat" in text.lower():
            offenders.append(rel)
        # "回滚"若出现必须带 §8.5 的限定，否则视为"承诺可回滚"。
        if "回滚" in text and "8.5" not in text and "不提供" not in text:
            offenders.append(rel)
    assert offenders == []


def test_c6_8_replay_miss_does_not_create_operation(tmp_path: Path) -> None:
    env = _build(tmp_path)
    replayed = env.service.replay("no-such-operation-key")
    assert replayed.status is SyncStatus.REPLAY_REFUSED
    assert _rows_count(env) == 0
    assert replayed.write_calls == 0


def test_c6_9_snapshot_keeps_cell_values(tmp_path: Path) -> None:
    env = _build(tmp_path)
    report = env.service.new_sync(_request())
    row = _row(env, report.operation_key)
    snapshot = str(row.payload_snapshot)
    assert "***" not in snapshot
    assert parse_payload_snapshot(snapshot) == VALUES
    assert restore_written_values(snapshot) == VALUES


def test_c6_10_two_entries_are_separate() -> None:
    """入口 B **不新建**操作：源码里不得出现认领调用（`_repo.claim(`）。

    子串口径要精确：`_resume_claim(` / `replay(` 里都含 `claim(` 这几个字符，
    拿裸子串 `claim(` 去匹配会**永远为真**（恒绿），所以按"去掉这些调用名之后再查"。
    """
    body = inspect.getsource(WpsSyncService.replay)
    for call_name in ("self._repo.claim(", "_resume_claim(", "replay(", "claim_token="):
        body = body.replace(call_name, "")
    assert "claim(" not in body
    assert "mark_sent(" not in body.split("def _resume_claim", 1)[0]


def test_c6_11_new_sync_miss_claims_and_replays_refuse(tmp_path: Path) -> None:
    """§8.3 第 3 行：入口 A 未命中 ⇒ 正常认领；入口 B 未命中 ⇒ `REPLAY_REFUSED`。"""
    env = _build(tmp_path)
    new = env.service.new_sync(_request())
    assert new.status is SyncStatus.CONFIRMED_WRITTEN
    assert _rows_count(env) == 1
    replayed = env.service.replay("another-key")
    assert replayed.status is SyncStatus.REPLAY_REFUSED
    assert _rows_count(env) == 1


def test_c6_11_replay_does_not_check_current(tmp_path: Path) -> None:
    """§8.3 第 4 行：恢复**不关心** current。"""
    env = _build(tmp_path)
    report = env.service.new_sync(_request())
    calls_before = env.run_pointer.calls
    env.service.replay(report.operation_key)
    assert env.run_pointer.calls == calls_before


def test_c6_11_replay_of_unconfirmed_claim_never_sends(tmp_path: Path) -> None:
    """§8.3 第 6 行：接管者重入 ⇒ **不对账成功就发送**；本形态下不得发送。"""
    env = _build(tmp_path)
    report = env.service.new_sync(_request())
    env.session.execute(
        update(WpsSyncOperation)
        .where(WpsSyncOperation.operation_key == report.operation_key)
        .values(status=SyncStatus.CLAIMED.value, claim_token="tok-A")
    )
    env.session.commit()
    # 租约过期 ⇒ 接管者重入 ⇒ 只允许落 `UNRESOLVED`，外部写调用不增加。
    # 前半段是"持有者续完"，须**出示**当前 token（编排边界第 6 条）。
    replayed = env.service.replay(report.operation_key, claim_token="tok-A")
    assert replayed.status is SyncStatus.CONFIRMED_WRITTEN  # 租约未过期 ⇒ 持有者续完
    env.session.execute(
        update(WpsSyncOperation)
        .where(WpsSyncOperation.operation_key == report.operation_key)
        .values(status=SyncStatus.CLAIMED.value, claim_token="tok-A")
    )
    env.session.commit()
    later = _Env(
        session=env.session,
        adapter=env.adapter,
        service=WpsSyncService(
            session=env.session,
            adapter=env.adapter,
            run_pointer=env.run_pointer,
            probe=env.adapter,
            clock=_Clock(T0 + timedelta(seconds=LEASE_SECONDS + 1)),
            lease_seconds=LEASE_SECONDS,
            token_factory=lambda: "tok-B",
            reconcile_key_column=RECONCILE_KEY_COLUMN,
        ),
        run_pointer=env.run_pointer,
    )
    taken = later.service.replay(report.operation_key)
    assert taken.status is SyncStatus.UNRESOLVED
    assert taken.write_calls == replayed.write_calls


def test_c9_3c_send_snapshot_replay_are_byte_identical(tmp_path: Path) -> None:
    """实际发送值 = 快照里的值 = 重放恢复的值（I2 保真）。"""
    env = _build(tmp_path)
    report = env.service.new_sync(_request())
    assert report.receipt is not None
    sent = report.receipt.written_values
    row = _row(env, report.operation_key)
    stored = restore_written_values(str(row.payload_snapshot))
    assert tuple(stored[column] for column in COLUMNS) == sent
    replayed = env.service.replay(report.operation_key)
    assert replayed.receipt is not None
    assert replayed.receipt.written_values == sent


def test_target_row_columns_match_injected_mapping(tmp_path: Path) -> None:
    """写入的列**只**是注入的那些，没有偷偷多写系统列（`C4-6` 的运行时形态）。"""
    env = _build(tmp_path)
    env.service.new_sync(_request())
    assert env.adapter.rows_snapshot()[0] == VALUES
