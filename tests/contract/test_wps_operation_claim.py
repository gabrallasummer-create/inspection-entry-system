"""M5-a 阶段 2：认领 / 发送许可 / 结果记录的**编排层**用例（范围 §11.2 #14）。

落在 `docs/reports/M5-a-WorkBuddy实施范围.md` §12 的这些条目：

* `C3-1`  重复提交（串行）不产生第二行，第 2–5 次返回 `CONFIRMED_WRITTEN` 跳过
* `C3-2`  认领竞争：唯一约束只放行一个，另一个 `CONFLICTED_IN_FLIGHT`，目标表 1 行
* `C3-3`  写成功后进程中断 ⇒ 重入走对账，**不重写**
* `C3-4`  确认结果保存失败 ⇒ 不返回成功 + `db_state_unconfirmed=True` + 不重写
* `C3-5`  同键异载荷 ⇒ `PAYLOAD_CONFLICT`，不返回旧成功
* `C3-6`  未知结果无法对账（`et`）⇒ `UNRESOLVED`，自动重写被阻断
* `C3-7`  目标行移动 ⇒ 按旧坐标**不覆盖**；无稳定定位键 ⇒ `UNRESOLVED`
* `C3-8`  命中未完成操作的他人视角 ⇒ `CONFLICTED_IN_FLIGHT`，请求计数 0
* `C3-9`  候选门禁**不被**不同操作键绕过
* `C3-10` 复测 / 更正与原操作区分（不同 `operation_key`）
* `C3-19` 过期持有者恢复：结果写回被拒，行状态不被改写
* `C3-20` 接管者只对账、不自动重发 ⇒ 外部写请求计数**不增加**
* `C3-21` 状态更新必须 CAS（编排层：旧 token 提交 ⇒ 更新 0 行）
* `C3-22` 数据库完全不可写 ⇒ 不返回成功，磁盘保留最后成功提交态，**未声称 UNKNOWN**
* `C3-24` 崩溃窗口 W2 的两路（原持有者可发送 / 接管者不得发送）
* `C3-25` 崩溃窗口 W4/W5：磁盘 `SENT`，重入对账 ⇒ `CONFIRMED_WRITTEN`，不重写
* `C3-27` `db_state_unconfirmed` 标记
* `C3-28`（静态）不宣称外部并发安全
* `C3-29` 发送前 CAS 门禁：旧持有者恢复不得发送 ⇒ **外部写调用 0**
* `C3-30` 崩溃窗口 W3：`SENT` 已提交、外部调用未发出 ⇒ 按"可能已发送"处理

**与阶段 1 的分工**：阶段 1 只断言**数据库层的门禁结果**；本段有编排与 mock，
所有"外部写调用 0 / 1"都是**真实的调用计数**（取自状态落盘的 mock），不是等价形态。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from test_wps_confirmation_gate import FixtureGate

from src.adapters.wps.claim import CasOutcome, ClaimHandle, ClaimKind, ClaimRequest
from src.adapters.wps.errors import ErrorCode, WpsSyncError
from src.adapters.wps.idempotency import (
    OperationKeyInputs,
    build_operation_key,
    build_payload_digest,
    build_payload_snapshot,
)
from src.adapters.wps.mock_adapter import MockFault, MockSheetAdapter, MockTargetConfig
from src.adapters.wps.ports import Cell, SyncStatus
from src.adapters.wps.sync_log import (
    WpsSyncOperation,
    WpsSyncOperationRepository,
    create_wps_sync_tables,
)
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
# `记录键` 是**显式注入的模拟键列**（§4.4 第 2 条）：真实目标表是否具备可核实的
# 稳定定位能力属 §13 D8，本段不内置；这里用它验证**对账算法本身**。
RECONCILE_KEY_COLUMN = "记录键"
DEFAULT_VALUES = {"批号": "B1", "包号": "P1", "粒径": "12.5", "记录键": "rec-1"}
# 写入顺序 = 列名字典序（`WpsSyncService` 与 mock 共用同一口径）。
ROW_VALUES = ["P1", "B1", "12.5", "rec-1"]


# ------------------------------------------------------------------------ 夹具


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


class _RunPointer:
    def __init__(self, runs: tuple[RunPointer, ...]) -> None:
        self._runs = runs
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        return self._runs


class _AdvancingRunPointer:
    """**第 `on_call` 次**查询 current 时，把注入时钟推进 `seconds` 秒。

    R1 返修 P1-2 用：`new_sync()` 只在入口采一次 `clock()`（行 251），
    后续 `mark_sent` / 结果保存都传那一个 `now`。要在"入口之后、租约敏感 CAS
    之前"把**真实时间**推过租约，就必须有一个进程内的触发点 ——
    current 查询是编排自带的、不需要改实现的那一个。
    """

    def __init__(
        self, runs: tuple[RunPointer, ...], clock: _Clock, *, on_call: int, seconds: int
    ) -> None:
        self._runs = runs
        self._clock = clock
        self._on_call = on_call
        self._seconds = seconds
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        if self.calls == self._on_call:
            self._clock.advance(self._seconds)
        return self._runs


class _LeaseCrossingWriteAdapter(MockSheetAdapter):
    """**外部写调用本身**耗时越过租约：写成功落盘后把注入时钟推进 `seconds` 秒。

    R1 返修 P1-2 第 ② 组用它：发送许可是合法拿到的，但外部调用慢到租约过期，
    之后的结果保存**不得**沿用入口时刻。
    """

    def __init__(
        self, config: MockTargetConfig, state_path: Path, clock: _Clock, seconds: int
    ) -> None:
        super().__init__(config, state_path)
        self._clock = clock
        self._seconds = seconds

    def append_rows(self, file_id: str, sheet_id: str, rows):  # type: ignore[no-untyped-def]
        receipt = super().append_rows(file_id, sheet_id, rows)
        self._clock.advance(self._seconds)
        return receipt


class _FailingRepository(WpsSyncOperationRepository):
    """注入"DB 不可写"。用**真实的** `OperationalError`，不是自定义异常。"""

    def __init__(self, session: Session, fail_on: frozenset[str]) -> None:
        super().__init__(session)
        self.fail_on = fail_on
        self.attempted: list[str] = []

    def _maybe_fail(self, name: str) -> None:
        self.attempted.append(name)
        if name in self.fail_on:
            raise OperationalError(f"--{name}--", {}, Exception("database is unavailable"))

    def claim(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        self._maybe_fail("claim")
        return super().claim(*args, **kwargs)  # type: ignore[arg-type]

    def mark_sent(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        self._maybe_fail("mark_sent")
        return super().mark_sent(*args, **kwargs)  # type: ignore[arg-type]

    def transition(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        self._maybe_fail("transition")
        return super().transition(*args, **kwargs)  # type: ignore[arg-type]


@dataclass
class _Env:
    session: Session
    adapter: MockSheetAdapter
    service: WpsSyncService
    clock: _Clock
    repository: WpsSyncOperationRepository
    tokens: list[str] = field(default_factory=list)

    def next_token(self) -> str:
        token = f"tok-{len(self.tokens) + 1}"
        self.tokens.append(token)
        return token


def _run(status: str = "active", record_count: int = 1) -> RunPointer:
    return RunPointer(
        judgment_run_id=RUN_ID,
        input_digest="digest-1",
        status=status,
        record_count=record_count,
        is_current=True,
    )


def _build(
    tmp_path: Path,
    *,
    sheet_kind: str = "ksheet_v1",
    platform: str = "kdocs",
    values: dict[str, str] | None = None,
    runs: tuple[RunPointer, ...] | None = None,
    fail_on: frozenset[str] = frozenset(),
    state: str = "target.json",
    db: str = "wps.sqlite",
    advance_on_current_call: int = 0,
    advance_seconds: int = 0,
    on_write_advance: int = 0,
) -> _Env:
    values = dict(values or DEFAULT_VALUES)
    engine = create_engine(f"sqlite:///{tmp_path / db}")
    create_wps_sync_tables(engine)
    session = Session(engine)
    config = MockTargetConfig(
        platform=platform,
        sheet_kind=sheet_kind,
        file_id=FILE_ID,
        sheet_id=SHEET_ID,
        columns=tuple(sorted(values)),
        mapping_version=MAP_VERSION,
    )
    adapter = MockSheetAdapter(config, tmp_path / state)
    clock = _Clock(T0)
    if on_write_advance:
        adapter = _LeaseCrossingWriteAdapter(config, tmp_path / state, clock, on_write_advance)
    active_runs = runs if runs is not None else (_run(),)
    run_pointer: _RunPointer | _AdvancingRunPointer = (
        _AdvancingRunPointer(
            active_runs, clock, on_call=advance_on_current_call, seconds=advance_seconds
        )
        if advance_on_current_call
        else _RunPointer(active_runs)
    )
    repository: WpsSyncOperationRepository = (
        _FailingRepository(session, fail_on) if fail_on else WpsSyncOperationRepository(session)
    )
    env = _Env(
        session=session,
        adapter=adapter,
        service=None,  # type: ignore[assignment]
        clock=clock,
        repository=repository,
    )
    env.service = WpsSyncService(
        session=session,
        adapter=adapter,
        run_pointer=run_pointer,
        probe=adapter,
        clock=clock,
        lease_seconds=LEASE_SECONDS,
        token_factory=env.next_token,
        repository=repository,
        reconcile_key_column=RECONCILE_KEY_COLUMN,
    )
    return env


def _request(
    *,
    values: dict[str, str] | None = None,
    record_key: str = "rec-1",
    op_kind: str = "append",
    discriminator: str = "",
    human_confirmed: bool = False,
    confirmation_ref: str = "",
    batch_column: str = "批号",
    package_column: str = "包号",
) -> SyncRequest:
    return SyncRequest(
        batch_id=BATCH_ID,
        platform="kdocs",
        principal_id="tenant-1",
        file_id=FILE_ID,
        file_token=None,
        sheet_id=SHEET_ID,
        record_key=record_key,
        op_kind=op_kind,
        operation_discriminator=discriminator,
        # `{}` 是**合法**入参（映射缺失形态），不能被默认值悄悄顶掉
        # —— 用 `or` 会让 `_request(values={})` 变成完整载荷，`C4-4` 因而形同虚设。
        values=DEFAULT_VALUES if values is None else dict(values),
        mapping_version=MAP_VERSION,
        candidate=CandidateSpec(batch_column=batch_column, package_column=package_column),
        human_confirmed=human_confirmed,
        confirmation_ref=confirmation_ref,
    )


def _operation_key(**overrides: str) -> str:
    base = {
        "platform": "kdocs",
        "principal_id": "tenant-1",
        "file_ref": FILE_ID,
        "sheet_id": SHEET_ID,
        "judgment_run_id": RUN_ID,
        "record_key": "rec-1",
        "op_kind": "append",
        "operation_discriminator": "",
    }
    base.update(overrides)
    return build_operation_key(OperationKeyInputs(**base))  # type: ignore[arg-type]


def _row(env: _Env, operation_key: str) -> WpsSyncOperation:
    row = env.session.scalar(
        select(WpsSyncOperation).where(WpsSyncOperation.operation_key == operation_key)
    )
    assert row is not None
    return row


def _row_count(env: _Env) -> int:
    return len(env.session.scalars(select(WpsSyncOperation)).all())


def _claim_only(env: _Env, *, token: str = "tok-A", record_key: str = "rec-1") -> str:
    """只走 P1 认领（供"他人已认领"类夹具使用）。"""
    values = dict(DEFAULT_VALUES)
    snapshot = build_payload_snapshot(values)
    operation_key = _operation_key(record_key=record_key)
    env.repository.claim(
        ClaimRequest(
            platform="kdocs",
            principal_id="tenant-1",
            file_id=FILE_ID,
            file_token=None,
            sheet_id=SHEET_ID,
            judgment_run_id=RUN_ID,
            record_key=record_key,
            op_kind="append",
            operation_discriminator="",
            payload_snapshot=snapshot,
            mapping_version=MAP_VERSION,
            payload_digest=build_payload_digest(snapshot.encode("utf-8"), MAP_VERSION),
        ),
        operation_key=operation_key,
        claim_token=token,
        now=env.clock(),
        lease_seconds=LEASE_SECONDS,
    )
    return operation_key


# ------------------------------------------------------------------------ 用例


def test_c3_1_repeated_submit_writes_exactly_one_row(tmp_path: Path) -> None:
    env = _build(tmp_path)
    reports = [env.service.new_sync(_request()) for _ in range(5)]
    assert [report.status for report in reports] == [SyncStatus.CONFIRMED_WRITTEN] * 5
    assert env.adapter.write_call_count() == 1
    assert env.adapter.row_count() == 1
    assert _row_count(env) == 1


def test_c3_2_claim_race_gives_conflicted_in_flight(tmp_path: Path) -> None:
    env = _build(tmp_path)
    _claim_only(env, token="tok-A")
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert report.write_calls == 0
    assert env.adapter.row_count() == 0
    assert _row_count(env) == 1


def test_c3_3_write_succeeded_then_interrupted_recovers_by_reconcile(tmp_path: Path) -> None:
    """外部写已成功、结果未落库（W4/W5 形态）⇒ 重入走对账，**不重写**。"""
    env = _build(tmp_path)
    operation_key = _claim_only(env, token="tok-A")
    handle = ClaimHandle(
        operation_key=operation_key,
        claim_token="tok-A",
        kind=ClaimKind.ORIGINAL,
        claim_expires_at=T0 + timedelta(seconds=LEASE_SECONDS),
    )
    assert env.repository.mark_sent(handle, now=env.clock()) is CasOutcome.APPLIED
    env.adapter.append_rows(FILE_ID, SHEET_ID, [list(ROW_VALUES)])
    calls_after_write = env.adapter.write_call_count()
    report = env.service.replay(operation_key)
    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert env.adapter.write_call_count() == calls_after_write
    assert env.adapter.row_count() == 1


def test_c3_4_result_persist_failure_does_not_return_success(tmp_path: Path) -> None:
    env = _build(tmp_path, fail_on=frozenset({"transition"}))
    report = env.service.new_sync(_request())
    assert report.status is not SyncStatus.CONFIRMED_WRITTEN
    assert report.db_state_unconfirmed is True
    assert report.receipt is None
    # 外部写**已经发生**，但结果没落库 ⇒ 不得返回成功（§5.4 末行）。
    assert env.adapter.write_call_count() == 1
    assert _row(env, report.operation_key).status == SyncStatus.SENT.value


def test_c3_5_same_key_different_payload_is_conflict(tmp_path: Path) -> None:
    env = _build(tmp_path)
    first = env.service.new_sync(_request())
    assert first.status is SyncStatus.CONFIRMED_WRITTEN
    # 候选门禁会先拦，故带人工确认把 L2 放行，单独考察 L1（同键异载荷）。
    second = env.service.new_sync(
        _request(
            values={"批号": "B1", "包号": "P1", "粒径": "99.9", "记录键": "rec-1"},
            human_confirmed=True,
            confirmation_ref="ref-1",
        )
    )
    assert second.status is SyncStatus.PAYLOAD_CONFLICT
    assert second.operation_key == first.operation_key
    assert second.receipt is None
    assert env.adapter.write_call_count() == 1


def test_c3_6_unknown_result_on_et_is_unresolved(tmp_path: Path) -> None:
    """`et` 无稳定定位能力 ⇒ 对账不提供自动结论，自动重写被阻断（§6.3）。"""
    env = _build(tmp_path, sheet_kind="et", platform="wps365")
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.UNRESOLVED
    assert report.target_rows == 0
    assert _row(env, report.operation_key).status == SyncStatus.UNRESOLVED.value


def test_c3_7_row_moved_does_not_overwrite_by_stale_coordinate(tmp_path: Path) -> None:
    env = _build(tmp_path)
    env.adapter.inject(MockFault(kind="row_moved"))
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.UNRESOLVED
    # 已经写进去的那一行**没有被**按旧坐标覆盖（写调用仍然只有 1 次）。
    assert env.adapter.write_call_count() == 1
    assert env.adapter.row_count() == 1


def test_c3_8_hitting_unfinished_operation_sends_nothing(tmp_path: Path) -> None:
    env = _build(tmp_path)
    _claim_only(env, token="tok-A", record_key="rec-9")
    report = env.service.new_sync(_request(record_key="rec-9"))
    assert report.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert report.write_calls == 0
    assert report.receipt is None


def test_c3_9_candidate_gate_not_bypassed_by_different_operation_key(tmp_path: Path) -> None:
    env = _build(tmp_path)
    first = env.service.new_sync(_request(record_key="rec-1"))
    assert first.status is SyncStatus.CONFIRMED_WRITTEN
    second = env.service.new_sync(_request(record_key="rec-2"))
    assert second.operation_key != first.operation_key
    assert second.status is SyncStatus.BLOCKED_DUPLICATE_CANDIDATE
    assert env.adapter.row_count() == 1
    assert second.receipt is None


def test_c3_10_retest_and_correction_have_distinct_keys(tmp_path: Path) -> None:
    env = _build(tmp_path)
    env.service._confirmation_gate = FixtureGate()
    first = env.service.new_sync(_request())
    retest = env.service.new_sync(
        _request(op_kind="retest", human_confirmed=True, confirmation_ref="ref-r")
    )
    assert retest.operation_key != first.operation_key
    assert retest.status is SyncStatus.CONFIRMED_WRITTEN
    assert env.adapter.row_count() == 2


def test_c3_19_stale_holder_cannot_write_back_result(tmp_path: Path) -> None:
    """旧持有者写回结果被拒。

    **为什么用 `SENT → CONFIRMED_WRITTEN` 这条边**：`ALLOWED_TRANSITIONS[CLAIMED]`
    是空元组（发送许可只能来自 `mark_sent`），拿 `CLAIMED → …` 去验"token 过期"
    会先撞上 `ILLEGAL_TRANSITION`，根本到不了 token 判断 —— 那测的是别的东西。
    所以先把行走 `mark_sent` 到 `SENT`，再用**法定边** + 过期 token 去撞 CAS。
    """
    env = _build(tmp_path)
    operation_key = _claim_only(env, token="tok-A")
    handle = ClaimHandle(
        operation_key=operation_key,
        claim_token="tok-A",
        kind=ClaimKind.ORIGINAL,
        claim_expires_at=T0 + timedelta(seconds=LEASE_SECONDS),
    )
    assert env.repository.mark_sent(handle, now=env.clock()) is CasOutcome.APPLIED
    env.clock.advance(LEASE_SECONDS + 1)
    taken = env.repository.takeover(
        operation_key=operation_key,
        new_claim_token="tok-B",
        now=env.clock(),
        lease_seconds=LEASE_SECONDS,
    )
    assert taken.outcome is CasOutcome.APPLIED
    stale = env.repository.transition(
        operation_key=operation_key,
        claim_token="tok-A",
        expected_status=SyncStatus.SENT,
        new_status=SyncStatus.CONFIRMED_WRITTEN,
        now=env.clock(),
    )
    assert stale is CasOutcome.STALE_TOKEN
    assert _row(env, operation_key).status == SyncStatus.SENT.value


def test_c3_20_takeover_only_reconciles_never_resends(tmp_path: Path) -> None:
    env = _build(tmp_path)
    operation_key = _claim_only(env, token="tok-A")
    env.clock.advance(LEASE_SECONDS + 1)
    report = env.service.replay(operation_key)
    assert report.status is SyncStatus.UNRESOLVED
    assert report.write_calls == 0
    assert env.adapter.row_count() == 0


def test_c3_21_transition_requires_all_three_cas_conditions(tmp_path: Path) -> None:
    """`transition` 的三个 CAS 条件**缺一不可**：token / 期望状态 / 租约。

    三条都走**法定边**（`SENT → CONFIRMED_WRITTEN`），否则先撞
    `ILLEGAL_TRANSITION`，测到的就不是 CAS 了（见 `C3-19` 的说明）。
    """
    env = _build(tmp_path)
    operation_key = _claim_only(env, token="tok-A")
    handle = ClaimHandle(
        operation_key=operation_key,
        claim_token="tok-A",
        kind=ClaimKind.ORIGINAL,
        claim_expires_at=T0 + timedelta(seconds=LEASE_SECONDS),
    )
    assert env.repository.mark_sent(handle, now=env.clock()) is CasOutcome.APPLIED

    # ① token 不匹配 ⇒ `STALE_TOKEN`
    assert (
        env.repository.transition(
            operation_key=operation_key,
            claim_token="tok-wrong",
            expected_status=SyncStatus.SENT,
            new_status=SyncStatus.CONFIRMED_WRITTEN,
            now=env.clock(),
        )
        is CasOutcome.STALE_TOKEN
    )
    # ② 期望状态与磁盘不符 ⇒ `WRONG_STATUS`
    assert (
        env.repository.transition(
            operation_key=operation_key,
            claim_token="tok-A",
            expected_status=SyncStatus.SENT_RESULT_UNKNOWN,
            new_status=SyncStatus.CONFIRMED_WRITTEN,
            now=env.clock(),
        )
        is CasOutcome.WRONG_STATUS
    )
    # ③ 租约已过 ⇒ 连原持有者也被拒 ⇒ `LEASE_EXPIRED`
    assert (
        env.repository.transition(
            operation_key=operation_key,
            claim_token="tok-A",
            expected_status=SyncStatus.SENT,
            new_status=SyncStatus.CONFIRMED_WRITTEN,
            now=T0 + timedelta(seconds=LEASE_SECONDS + 1),
        )
        is CasOutcome.LEASE_EXPIRED
    )
    assert _row(env, operation_key).status == SyncStatus.SENT.value


def test_c3_22_database_totally_unwritable(tmp_path: Path) -> None:
    env = _build(tmp_path, fail_on=frozenset({"claim"}))
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.NOT_SENT
    assert report.db_state_unconfirmed is True
    assert report.write_calls == 0
    assert _row_count(env) == 0


def test_c3_22_database_unwritable_after_claim_keeps_last_committed(tmp_path: Path) -> None:
    env = _build(tmp_path, fail_on=frozenset({"mark_sent"}))
    report = env.service.new_sync(_request())
    # 磁盘保留的是**最后一次成功提交**的态（`CLAIMED`），**不声称** `SENT_RESULT_UNKNOWN`。
    assert _row(env, report.operation_key).status == SyncStatus.CLAIMED.value
    assert report.db_state_unconfirmed is True
    assert report.write_calls == 0
    assert SyncStatus.SENT_RESULT_UNKNOWN.value not in report.status.value


def test_c3_24_w2_original_holder_may_send(tmp_path: Path) -> None:
    """W2 第 ① 路：租约未过期 + **出示**当前 token ⇒ 持有者经 CAS 后可发送（写调用 1）。

    凭证是显式传的：认领行里没有"当前持有者是原持有者还是接管者"这一列
    （`sync_log.py` 属阶段 1 冻结件，不得加列），所以"能不能发"只能由
    调用方是否持当前 `claim_token` 来证明（`C3-29` 就是这条约束的反例）。
    """
    env = _build(tmp_path)
    operation_key = _claim_only(env, token="tok-A")
    report = env.service.replay(operation_key, claim_token="tok-A")
    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert report.write_calls == 1
    assert env.adapter.row_count() == 1


def test_c3_24_w2_takeover_must_not_send(tmp_path: Path) -> None:
    """W2 第 ② 路：租约已过期 ⇒ 接管者**只对账、不得发送**（写调用 0）。"""
    env = _build(tmp_path)
    operation_key = _claim_only(env, token="tok-A")
    env.clock.advance(LEASE_SECONDS + 1)
    report = env.service.replay(operation_key)
    assert report.status is SyncStatus.UNRESOLVED
    assert report.write_calls == 0


def test_takeover_recovery_edge_is_literally_unresolved() -> None:
    """接管恢复的那条边必须是**字面上**的 `CLAIMED → UNRESOLVED`（R2 返修定稿）。

    为什么还要一条**源码级**断言：变异体 S1（接管后把手柄伪装成 `ORIGINAL` 去重入发送）
    与 S2（把恢复入口的 `new_status` 改成 `SENT`）被**完全相同的一组**行为用例抓住 ——
    两者在行为层面都表现为"结果不是 `UNRESOLVED`"，**区分不出来**。
    本条把 S2 单独钉住：它改的正是这里这行字面值；S1 动不到它 ⇒ 二者自此可分辨。

    （本项目已有多条同类静态守卫：`C6-10` / `C8-10` / `C3-28`，口径一致。）
    """
    root = Path(__file__).resolve().parents[2]
    source = (root / "src/application/wps_sync_service.py").read_text(encoding="utf-8")
    body = source.split("def _persist_takeover_recovery", 1)[1].split("\n    def ", 1)[0]
    assert "new_status=SyncStatus.UNRESOLVED" in body
    # `SyncStatus.SENT_RESULT_UNKNOWN` 以 `SyncStatus.SENT` 为前缀 ⇒ 只查**整字**形态
    # （带逗号），否则子串命中会造成恒红。
    assert "new_status=SyncStatus.SENT," not in body


def test_c3_25_w4_w5_disk_sent_reconciles_to_confirmed(tmp_path: Path) -> None:
    env = _build(tmp_path)
    operation_key = _claim_only(env, token="tok-A")
    handle = ClaimHandle(
        operation_key=operation_key,
        claim_token="tok-A",
        kind=ClaimKind.ORIGINAL,
        claim_expires_at=T0 + timedelta(seconds=LEASE_SECONDS),
    )
    assert env.repository.mark_sent(handle, now=env.clock()) is CasOutcome.APPLIED
    env.adapter.append_rows(FILE_ID, SHEET_ID, [list(ROW_VALUES)])
    assert _row(env, operation_key).status == SyncStatus.SENT.value
    report = env.service.replay(operation_key)
    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert env.adapter.row_count() == 1


def test_c3_27_db_state_unconfirmed_only_when_not_persisted(tmp_path: Path) -> None:
    # 两个 env **必须**各用一份目标状态文件：共用 `target.json` 时，第二个 env 会看到
    # 第一个写进去的那一行，于是被 L2 候选门禁拦掉（`BLOCKED_DUPLICATE_CANDIDATE`），
    # 根本走不到"结果持久化失败"这条路 —— 测出来的 `False` 是夹具串味，不是结论。
    ok = _build(tmp_path, db="ok.sqlite", state="ok.json")
    good = ok.service.new_sync(_request())
    assert good.db_state_unconfirmed is False
    bad = _build(tmp_path, db="bad.sqlite", state="bad.json", fail_on=frozenset({"transition"}))
    broken = bad.service.new_sync(_request())
    assert broken.db_state_unconfirmed is True
    assert broken.status is not SyncStatus.CONFIRMED_WRITTEN


def _has_concurrency_safety_claim(text: str) -> bool:
    """判定"**宣称**了外部并发安全"（§5.8）。

    判定口径（**必须**先剔除引述，否则会误报）：
    `claim.py` 里写着"不得出现『认领唯一约束保证并发安全』字样"—— 那是把禁语
    **当作标本引用**来禁止它，不是宣称。所以先把这句禁语原文从文本里摘掉，
    再看剩下的文本里有没有"并发安全"且**不带**否定标记。
    """
    specimen = "认领唯一约束保证并发安全"
    # 只摘**带引号的**引述形态（直引号 / 弯引号 / 直角引号），不带引号的同名句子
    # 仍然算宣称 —— 否则这条守卫会被"自己就是禁语"的写法绕过。
    cleaned = text
    for quote in ('"', "“", "「"):
        closing = {'"': '"', "“": "”", "「": "」"}[quote]
        cleaned = cleaned.replace(f"{quote}{specimen}{closing}", "")
    if "并发安全" not in cleaned:
        return False
    return not any(marker in cleaned for marker in ("不宣称", "不能保证", "不保证", "不得"))


def test_c3_28_no_claim_of_external_concurrency_safety(tmp_path: Path) -> None:
    """静态：`src/**` 里不得出现"保证并发安全"式**宣称**（§5.8）。"""
    root = Path(__file__).resolve().parents[2]
    offenders: list[str] = []
    for pattern in ("src/adapters/wps/*.py", "src/application/wps_sync_service.py"):
        for path in root.glob(pattern):
            if _has_concurrency_safety_claim(path.read_text(encoding="utf-8")):
                offenders.append(str(path.relative_to(root)))
    assert offenders == []
    # 守卫反向自检：**确实**宣称了的样子必须被抓出来，否则这条用例可能恒绿。
    assert _has_concurrency_safety_claim("本模块由认领唯一约束保证并发安全。")
    assert not _has_concurrency_safety_claim('不得出现"认领唯一约束保证并发安全"字样。')


def test_c3_29_stale_holder_cannot_obtain_send_permission(tmp_path: Path) -> None:
    """时序：A 认领 → A 在发送前暂停 → 租约过期 → B 接管 → A 尝试 `CLAIMED → SENT`。"""
    env = _build(tmp_path)
    operation_key = _claim_only(env, token="tok-A")
    env.clock.advance(LEASE_SECONDS + 1)
    taken = env.repository.takeover(
        operation_key=operation_key,
        new_claim_token="tok-B",
        now=env.clock(),
        lease_seconds=LEASE_SECONDS,
    )
    assert taken.outcome is CasOutcome.APPLIED
    stale_handle = ClaimHandle(
        operation_key=operation_key,
        claim_token="tok-A",
        kind=ClaimKind.ORIGINAL,
        claim_expires_at=T0 + timedelta(seconds=LEASE_SECONDS),
    )
    assert env.repository.mark_sent(stale_handle, now=env.clock()) is CasOutcome.STALE_TOKEN
    assert env.adapter.write_call_count() == 0
    assert _row(env, operation_key).status == SyncStatus.CLAIMED.value
    # 第三方走编排也拿不到发送许可：B 的接管**刚给了新租约**，
    # 它既拿不出当前 token（`tok-B` 在 B 手里），也接不了管（租约未过期）。
    # 断言从 `UNRESOLVED` 改为 `CONFLICTED_IN_FLIGHT`：原实现在这里会用行里
    # B 的 token 走 `CLAIMED → SENT` 并**真的发出**外部写调用（实测 1 次），
    # 那才是缺陷；`UNRESOLVED` 反而要求它先落盘一个自己无权得出的结论。
    report = env.service.replay(operation_key)
    assert report.write_calls == 0
    assert report.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert "HOLDER_NOT_PROVEN" in report.error_code


def test_c3_30_w3_sent_committed_without_call_is_treated_as_maybe_sent(tmp_path: Path) -> None:
    """W3：磁盘 `SENT` 但实际外部调用 0 ⇒ 恢复**不得**因"实际没发过"就补发。"""
    env = _build(tmp_path)
    operation_key = _claim_only(env, token="tok-A")
    handle = ClaimHandle(
        operation_key=operation_key,
        claim_token="tok-A",
        kind=ClaimKind.ORIGINAL,
        claim_expires_at=T0 + timedelta(seconds=LEASE_SECONDS),
    )
    assert env.repository.mark_sent(handle, now=env.clock()) is CasOutcome.APPLIED
    assert env.adapter.write_call_count() == 0
    report = env.service.replay(operation_key)
    assert report.status is SyncStatus.UNRESOLVED
    # 报告体上的计数叫 `write_calls`（mock 上那个方法才叫 `write_call_count()`）。
    assert report.write_calls == 0
    assert env.adapter.row_count() == 0


def test_send_permission_denied_outcome_is_reported_not_raised(tmp_path: Path) -> None:
    """`mark_sent` 未命中 ⇒ 报告体给出可定位码，不抛异常、不写外部（§5.7 第 2 条）。

    **注入的是"CAS 拒发"，不是 DB 故障**：DB 完全不可写是另一种形态
    （`C3-22` 专用。它也要被纳管，但结论是"保留 `CLAIMED` + `db_state_unconfirmed`"，
    与"许可没拿到"混在一个用例里会分不清谁被谁掩盖）。
    """

    class _DeniedRepository(WpsSyncOperationRepository):
        def mark_sent(self, handle: ClaimHandle, *, now: datetime) -> CasOutcome:  # type: ignore[override]
            return CasOutcome.STALE_TOKEN

    env = _build(tmp_path)
    env.repository = _DeniedRepository(env.session)
    env.service = WpsSyncService(
        session=env.session,
        adapter=env.adapter,
        run_pointer=_RunPointer((_run(),)),
        probe=env.adapter,
        clock=env.clock,
        lease_seconds=LEASE_SECONDS,
        token_factory=env.next_token,
        repository=env.repository,
        reconcile_key_column=RECONCILE_KEY_COLUMN,
    )
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert "SEND_PERMISSION_DENIED" in report.error_code
    assert CasOutcome.STALE_TOKEN.value in report.error_code
    assert env.adapter.write_call_count() == 0
    assert _row(env, report.operation_key).status == SyncStatus.CLAIMED.value


def test_report_carries_no_retry_hint(tmp_path: Path) -> None:
    """`C7-5`：`CONFLICTED_IN_FLIGHT` 的报告体**不得**带"可重试"标记。"""
    env = _build(tmp_path)
    _claim_only(env, token="tok-A")
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert not any("retry" in name.lower() for name in vars(report))
    assert not any("retry" in item.lower() for item in report.diagnostics)


def test_mapping_missing_blocks_before_claim(tmp_path: Path) -> None:
    env = _build(tmp_path)
    empty = _request(values={})
    report = env.service.new_sync(empty)
    assert report.status is SyncStatus.NOT_SENT
    assert report.error_code == ErrorCode.MAPPING_MISSING.value
    assert _row_count(env) == 0


def test_target_identity_incomplete_blocks(tmp_path: Path) -> None:
    env = _build(tmp_path)
    request = _request()
    object.__setattr__(request, "file_id", None)
    report = env.service.new_sync(request)
    assert report.status is SyncStatus.NOT_SENT
    assert report.error_code == ErrorCode.TARGET_IDENTITY_INCOMPLETE.value


def test_unexpected_sync_error_is_classified_not_swallowed(tmp_path: Path) -> None:
    """编排只 catch 已知类型；`WpsSyncError` 子类在发送阶段被归类而非吞掉。"""
    env = _build(tmp_path)
    env.adapter.inject(MockFault(kind="connection_refused"))
    report = env.service.new_sync(_request())
    assert report.status in {SyncStatus.SENT_RESULT_UNKNOWN, SyncStatus.UNRESOLVED}
    assert report.write_calls == 1
    assert report.db_state_unconfirmed is False


# ------------------------------------------------------------------ R1 返修反例
#
# 这一组来自《M5-a阶段2-Codex独立审核-返修单-2026-10-09》的三条 P1。
# 它们是**反例**：写完后必须**先跑出红**，本轮不改任何实现代码。
# 每条都同时断言"真实外部写调用计数"与"目标行数"，不只用报告状态断言。


def _take_over(env: _Env, operation_key: str, new_token: str = "tok-B") -> object:
    """让租约过期并接管，返回 `CasResult`。供 P1-1 的三条用例共用。"""
    env.clock.advance(LEASE_SECONDS + 1)
    return env.repository.takeover(
        operation_key=operation_key,
        new_claim_token=new_token,
        now=env.clock(),
        lease_seconds=LEASE_SECONDS,
    )


def test_r1_p1_1_takeover_holder_replay_must_not_send(tmp_path: Path) -> None:
    """P1-1：接管者（B）携**自己合法取得**的接管 token 重入 ⇒ **不得**发送。

    根因：`replay()` 从行里读出 `claim_token` 后**硬编码** `kind=ClaimKind.ORIGINAL`
    重建句柄（`wps_sync_service._resume_claim`），把 `sync_log.mark_sent` 的
    X1（`takeover` 句柄不得拿发送许可）绕了过去。认领行**没有**"认领来源"列
    （`sync_log.py` 是阶段 1 冻结件，不得加列）⇒ 跨进程重入时无从区分。
    """
    env = _build(tmp_path)
    operation_key = _claim_only(env, token="tok-A")
    taken = _take_over(env, operation_key)
    assert taken.outcome is CasOutcome.APPLIED  # type: ignore[attr-defined]
    assert taken.handle is not None  # type: ignore[attr-defined]
    assert taken.handle.kind is ClaimKind.TAKEOVER  # type: ignore[attr-defined]
    assert str(_row(env, operation_key).claim_token) == "tok-B"
    # B 在**新租约内**重放：租约有效、token 逐字节匹配 ⇒ 编排会把它当原持有者。
    assert _row(env, operation_key).claim_expires_at > env.clock()

    report = env.service.replay(operation_key, claim_token="tok-B")
    assert report.status is not SyncStatus.CONFIRMED_WRITTEN
    assert report.write_calls == 0
    assert report.target_rows == 0
    assert env.adapter.write_call_count() == 0
    assert env.adapter.row_count() == 0
    # 发送许可未被授予 ⇒ 磁盘不得出现 `SENT` / `CONFIRMED_WRITTEN`。
    assert _row(env, operation_key).status not in (
        SyncStatus.SENT.value,
        SyncStatus.CONFIRMED_WRITTEN.value,
    )


def test_r1_p1_1_takeover_holder_replay_repeated_never_writes(tmp_path: Path) -> None:
    """P1-1 守卫组 ①：B 用同一个接管 token **多次**重放 ⇒ 写调用**始终**不增加。"""
    env = _build(tmp_path)
    operation_key = _claim_only(env, token="tok-A")
    _take_over(env, operation_key)
    assert env.adapter.write_call_count() == 0

    for _ in range(3):
        report = env.service.replay(operation_key, claim_token="tok-B")
        assert report.status is not SyncStatus.CONFIRMED_WRITTEN
    assert env.adapter.write_call_count() == 0
    assert env.adapter.row_count() == 0


def test_r1_p1_1_original_holder_reentry_still_sends(tmp_path: Path) -> None:
    """P1-1 正向对照：原持有者（A）租约内出示自己的凭证 ⇒ **仍**必须能完成。

    这条**现在就是绿的**，它的作用是钉住"修 P1-1 时不得把 A 的合法重入一起误伤"。
    """
    env = _build(tmp_path)
    operation_key = _claim_only(env, token="tok-A")
    report = env.service.replay(operation_key, claim_token="tok-A")
    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert env.adapter.write_call_count() == 1
    assert env.adapter.row_count() == 1


def test_r1_forged_original_handle_with_takeover_token_is_denied(tmp_path: Path) -> None:
    """P1-1 存储层：**伪造** `kind=ORIGINAL` 的句柄 ⇒ 发送许可**必须**被拒。

    与上面几条的区别：这里**绕过编排层**直接调 `repository.mark_sent()`，
    验的是"存储层自己能不能识破伪造"。`sync_log.mark_sent()` 现在只做一条
    进程内判断 `handle.kind is not ClaimKind.ORIGINAL` —— 而 `kind` 是
    **调用方传进来的声明**，伪造者把它写成 `ORIGINAL` 就能直接放行。
    这正是"谁能发送"的判定必须下沉到 SQL WHERE（而非进程内声明）的根据。
    """
    env = _build(tmp_path)
    operation_key = _claim_only(env, token="tok-A")
    taken = _take_over(env, operation_key)
    assert taken.outcome is CasOutcome.APPLIED  # type: ignore[attr-defined]
    row = _row(env, operation_key)
    assert str(row.claim_token) == "tok-B"
    # B 其实是**接管者**，这里故意把它的 token 装进 `ORIGINAL` 句柄。
    forged = ClaimHandle(
        operation_key=operation_key,
        claim_token="tok-B",
        kind=ClaimKind.ORIGINAL,
        claim_expires_at=row.claim_expires_at,
    )
    outcome = env.repository.mark_sent(forged, now=env.clock())
    assert outcome is not CasOutcome.APPLIED
    assert "SEND_DENIED" in outcome.value.upper()
    # 许可未授予 ⇒ 磁盘仍是 `CLAIMED`，且没有发生任何外部写调用。
    assert _row(env, operation_key).status == SyncStatus.CLAIMED.value
    assert env.adapter.write_call_count() == 0
    assert env.adapter.row_count() == 0


def test_r1_p1_2_lease_expires_before_send_denies_send(tmp_path: Path) -> None:
    """P1-2 组 ①：**发送前**租约已过期（前置查询耗时）⇒ **拒绝发送**。

    入口取一次 `now`（行 251），第二次 current 查询时真实时间已到 `T0+31`
    （租约 `T0+30`），但 `mark_sent` 仍拿入口的 `T0` 去判 ⇒ 当前代码放行。
    """
    env = _build(tmp_path, advance_on_current_call=2, advance_seconds=LEASE_SECONDS + 1)
    report = env.service.new_sync(_request())
    # 先证明"时钟确实越过了租约"，否则下面几条断言可能只是没触发。
    assert env.clock() == T0 + timedelta(seconds=LEASE_SECONDS + 1)
    assert _row(env, report.operation_key).claim_expires_at < env.clock()
    assert report.status is not SyncStatus.CONFIRMED_WRITTEN
    assert report.write_calls == 0
    assert report.target_rows == 0
    assert env.adapter.write_call_count() == 0
    assert env.adapter.row_count() == 0
    assert _row(env, report.operation_key).status != SyncStatus.SENT.value


def test_r1_p1_2_lease_expires_after_send_reports_persist_unconfirmed(tmp_path: Path) -> None:
    """P1-2 组 ②：**发送后**租约过期（外部调用耗时）⇒ 如实报告持久化未确认。

    两条一起断言：**不得**把结果落为成功，也**不得**反称"未发送" ——
    外部写是真的发出去了（`write_calls == 1`、目标 1 行）。
    """
    env = _build(tmp_path, on_write_advance=LEASE_SECONDS + 1)
    report = env.service.new_sync(_request())
    assert env.clock() == T0 + timedelta(seconds=LEASE_SECONDS + 1)
    assert _row(env, report.operation_key).claim_expires_at < env.clock()
    # 外部写**真的发生过**：这是"已可能发送"形态，不是"未发送"。
    assert env.adapter.write_call_count() == 1
    assert env.adapter.row_count() == 1
    assert report.write_calls == 1
    assert report.target_rows == 1
    assert report.status is not SyncStatus.NOT_SENT
    # 结果保存用的是入口旧时刻 ⇒ 不得据此落成功，必须报"未确认"。
    assert report.db_state_unconfirmed is True
    assert report.status is not SyncStatus.CONFIRMED_WRITTEN
    assert _row(env, report.operation_key).status != SyncStatus.CONFIRMED_WRITTEN.value


def test_r1_p1_2_lease_boundary_equal_is_expired(tmp_path: Path) -> None:
    """P1-2 组 ③：临界相等 `claim_expires_at == now` ⇒ 按 §5.7 的 `>` 判**已过期**。"""
    env = _build(tmp_path, advance_on_current_call=2, advance_seconds=LEASE_SECONDS)
    report = env.service.new_sync(_request())
    assert env.clock() == T0 + timedelta(seconds=LEASE_SECONDS)
    assert _row(env, report.operation_key).claim_expires_at == env.clock()
    assert report.status is not SyncStatus.CONFIRMED_WRITTEN
    assert report.write_calls == 0
    assert report.target_rows == 0
    assert env.adapter.write_call_count() == 0
    assert env.adapter.row_count() == 0


def test_r1_p1_2_lease_valid_control_still_confirms(tmp_path: Path) -> None:
    """P1-2 组 ④：全程未越过租约的正向对照 ⇒ 必须**照常** `CONFIRMED_WRITTEN`。

    与组 ①③走**同一条**代码路径（同一个 `_AdvancingRunPointer`，只是推进 0 秒），
    用来证明前两条红的是"越过租约"而不是夹具本身弄坏了流程。
    """
    env = _build(tmp_path, advance_on_current_call=2, advance_seconds=0)
    report = env.service.new_sync(_request())
    assert env.clock() == T0
    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert report.write_calls == 1
    assert report.target_rows == 1
    assert env.adapter.row_count() == 1


def test_stage2_service_never_claims_concurrency_safety_in_docstring() -> None:
    # 相对路径在本机 pytest 的 cwd 下不可靠（沙箱会把相对路径解析到别处），
    # 一律用 `__file__` 定位工程根。
    root = Path(__file__).resolve().parents[2]
    source = (root / "src/application/wps_sync_service.py").read_text(encoding="utf-8")
    assert "认领唯一约束保证并发安全" not in source
    assert isinstance(WpsSyncError(ErrorCode.USAGE_ERROR), WpsSyncError)


# ===========================================================================
# P1-3 / M-H：`_persist_result` **第一步** `transition` 的 `SQLAlchemyError` 收口
#
# 四个调用点里只有三个类能进这道闸门（`_after_send_failure` 那条
# `expected_status=SENT_RESULT_UNKNOWN` **永远进不去**），而 M-G 摘的正是
# `_after_send_failure` 的 try/except ⇒ **只跑"发送失败"场景抓的是 M-G，抓不到 M-H**。
# 故本用例走"外部写已发生（磁盘 `SENT`）+ 对账判 `UNRESOLVED`"这条路
# —— `UNRESOLVED` 从 `SENT` 出发要**两步**，第一步正是 M-H 摘掉收口的那一处。
# ===========================================================================


class _FirstStepFailingRepository(WpsSyncOperationRepository):
    """只在 `_persist_result` 的**第一步**（`SENT → SENT_RESULT_UNKNOWN`）抛真实故障。

    为什么**不**整段禁用 `transition`：那样会把 `_reconcile` 以及第二步一起打掉，
    失败点就不再是"第一步"，测到的也就不是 M-H（而 M-H 摘的恰恰只有第一步那一段
    `try/except`）。用**真实的** `OperationalError`，不是自定义异常。
    """

    def __init__(self, session: Session) -> None:
        super().__init__(session)
        self.attempted: list[str] = []

    def transition(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        self.attempted.append("transition")
        if (
            kwargs.get("expected_status") is SyncStatus.SENT
            and kwargs.get("new_status") is SyncStatus.SENT_RESULT_UNKNOWN
        ):
            raise OperationalError("--transition--", {}, Exception("database is unavailable"))
        return super().transition(*args, **kwargs)  # type: ignore[arg-type]


def test_r1_m_h_first_step_db_failure_is_contained_not_escaped(tmp_path: Path) -> None:
    """M-H：第一步 `transition` 抛 `SQLAlchemyError` ⇒ **不许逃逸**，必须返回结构化报告。

    外部写**已经发生过**（磁盘是 `SENT`），所以报告**不得**声称成功，也**不得**
    反称未发送 —— 如实报 `SENT` + `db_state_unconfirmed=True`。
    """
    from src.application.wps_sync_service import Stage2Code  # 局部导入：不动文件头

    env = _build(tmp_path)
    operation_key = _claim_only(env)
    handle = ClaimHandle(
        operation_key=operation_key,
        claim_token="tok-A",
        kind=ClaimKind.ORIGINAL,
        claim_expires_at=T0 + timedelta(seconds=LEASE_SECONDS),
    )
    # 磁盘已是 `SENT`：外部写**已发生**，这正是"不得反称未发送"的形态。
    assert WpsSyncOperationRepository(env.session).mark_sent(handle, now=T0) is (CasOutcome.APPLIED)
    assert _row(env, operation_key).status == SyncStatus.SENT.value

    # `reconcile_key_column=None` ⇒ 定位键取不到 ⇒ 对账判 `UNRESOLVED`
    # ⇒ `_persist_result` 走"两步"闸门，第一步就是 M-H 摘掉收口的那一处。
    failing = _FirstStepFailingRepository(env.session)
    blind = WpsSyncService(
        session=env.session,
        adapter=env.adapter,
        run_pointer=_RunPointer((_run(),)),
        probe=env.adapter,
        clock=_Clock(T0),
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-B",
        repository=failing,
        reconcile_key_column=None,
    )

    report = blind.replay(operation_key)

    # ① **不逃逸**：正常返回 `SyncReport`（M-H 之下这里会直接抛出 `OperationalError`）。
    # ② **不反称未发送**：外部写已发生，不得报 `NOT_SENT`。
    #    顺序是故意的：先做**未窄化**的反向断言，再做正向定值断言 ——
    #    反过来写 mypy 会判 `comparison-overlap`（`SENT` 与 `NOT_SENT` 不相交）。
    assert report.status is not SyncStatus.NOT_SENT
    # ③ **不声称成功**：不是 `UNRESOLVED`、更不是 `CONFIRMED_WRITTEN`。
    assert report.status is SyncStatus.SENT
    assert Stage2Code.DB_PERSIST_FAILED.value in report.error_code
    assert report.db_state_unconfirmed is True
    # ④ 故障点确实是"第一步"这一步，而不是别处。
    assert failing.attempted == ["transition"]
    # ⑤ 重入不得产生新的外部写（`C3-29` 的发送前门禁）。
    assert env.adapter.write_call_count() == 0
    assert env.adapter.row_count() == 0
    assert _row(env, operation_key).status == SyncStatus.SENT.value


@pytest.mark.parametrize("fault", ["negative", "out_of_range", "duplicate"])
@pytest.mark.parametrize("after_write", [False, True])
def test_invalid_coordinates_cannot_bypass_candidate_or_confirm_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, after_write: bool
) -> None:
    env = _build(tmp_path)
    read = env.adapter.find_rows

    def malformed(file_id: str, sheet_id: str, locator: str) -> tuple[Cell, ...]:
        if after_write and not env.adapter.write_call_count():
            return read(file_id, sheet_id, locator)
        if fault == "negative":
            return (Cell(0, -1, "wrong"),)
        if fault == "out_of_range":
            return (Cell(0, len(DEFAULT_VALUES), "wrong"),)
        return (Cell(0, 0, "wrong"), Cell(0, 0, "another"))

    monkeypatch.setattr(env.adapter, "find_rows", malformed)
    report = env.service.new_sync(_request())
    assert report.status is (
        SyncStatus.UNRESOLVED if after_write else SyncStatus.BLOCKED_CANDIDATE_CHECK_UNAVAILABLE
    )
    assert env.adapter.write_call_count() == int(after_write)


def test_replay_with_duplicate_coordinates_remains_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _build(tmp_path)
    operation_key = _claim_only(env)
    handle = ClaimHandle(
        operation_key=operation_key,
        claim_token="tok-A",
        kind=ClaimKind.ORIGINAL,
        claim_expires_at=T0 + timedelta(seconds=LEASE_SECONDS),
    )
    assert env.repository.mark_sent(handle, now=T0) is CasOutcome.APPLIED
    env.clock.advance(LEASE_SECONDS + 1)
    monkeypatch.setattr(
        env.adapter, "find_rows", lambda *_: (Cell(0, 0, "first"), Cell(0, 0, "second"))
    )

    report = env.service.replay(operation_key)

    assert report.status is SyncStatus.UNRESOLVED
    assert _row(env, operation_key).status == SyncStatus.UNRESOLVED.value
    assert env.adapter.write_call_count() == 0
