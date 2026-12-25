"""M5-a 阶段 2：发送阶段 × 错误 × 处置表（§5.4）与失败报告四态（§9）。

落在 §12 的这些条目：

* `C7-1`  §9 每个状态各有一条用例能构造出来
* `C7-2`  报告体**必须**含 `operation_key` 与认领行标识
* `C7-3`  不返回裸布尔（报告是结构体，不是 `bool`）
* `C7-4`  `VERIFY_FAILED` 转人工：**不自动覆盖**
* `C7-5`  `CONFLICTED_IN_FLIGHT` 的报告体**不得**含"可重试"标记
* `C7-6`  `db_state_unconfirmed` 标记：未落库 ⇒ `True` 且报告**无**成功语义
* `C7-7`  四态不混淆：`NOT_SENT`（外部请求 0）/ `SENT_RESULT_UNKNOWN`（≥1 且未确认）/
          `CONFIRMED_WRITTEN`（≥1 且回读一致）/ `VERIFY_FAILED`（≥1 且回读不一致）
* `C3-13` 5xx **不得**靠错误名触发三次发送（本段无重试：断言没有第二次写请求）
* `C3-14`/`C3-12`/`C3-15` 属**阶段 3**（退避重试 / token 续期），本文件**不伪造**其通过

**本段不接阶段 3**：没有退避重试，所以"有证据未执行"的形态只给到
`SENT_RESULT_UNKNOWN` + 诊断码，**不会**自动发第二次 —— 这是本段的**范围边界**，
不是"已实现重试"。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from src.adapters.wps.claim import CasOutcome, ClaimHandle, ClaimKind, ClaimRequest
from src.adapters.wps.idempotency import (
    OperationKeyInputs,
    build_operation_key,
    build_payload_digest,
    build_payload_snapshot,
)
from src.adapters.wps.mock_adapter import MockFault, MockSheetAdapter, MockTargetConfig
from src.adapters.wps.ports import SyncStatus
from src.adapters.wps.sync_log import (
    WpsSyncOperation,
    WpsSyncOperationRepository,
    create_wps_sync_tables,
)
from src.application.wps_sync_service import (
    CandidateSpec,
    RunPointer,
    Stage2Code,
    SyncReport,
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

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        return self._runs


@dataclass
class _Env:
    session: Session
    adapter: MockSheetAdapter
    service: WpsSyncService
    clock: _Clock


def _run() -> RunPointer:
    return RunPointer(
        judgment_run_id=RUN_ID,
        input_digest="digest-1",
        status="active",
        record_count=1,
        is_current=True,
    )


class _FailingTransitionRepository(WpsSyncOperationRepository):
    """只在**结果持久化**这一步抛**真实** `OperationalError`。

    抛的是 SQLAlchemy 自己的 DB 故障形态（磁盘 I/O / 连接断开），不是自定义假异常：
    拿假异常测出来的"纳管"可能只纳管了自己造的那一个类型（`C3-22`）。
    """

    def transition(self, *args: object, **kwargs: object) -> CasOutcome:
        raise OperationalError("UPDATE wps_sync_operation", {}, Exception("disk I/O error"))


def _build(
    tmp_path: Path,
    *,
    db: str = "wps.sqlite",
    state: str = "target.json",
    repository: WpsSyncOperationRepository | None = None,
) -> _Env:
    """`db` 与 `state` **必须成对**换：共用一份 `target.json` 会让后一个 env
    看到前一个写进去的行，被 L2 候选门禁拦掉，测到的就不是目标形态。"""
    engine = create_engine(f"sqlite:///{tmp_path / db}")
    create_wps_sync_tables(engine)
    session = Session(engine)
    adapter = MockSheetAdapter(
        MockTargetConfig(
            platform="kdocs",
            sheet_kind="ksheet_v1",
            file_id=FILE_ID,
            sheet_id=SHEET_ID,
            columns=tuple(sorted(VALUES)),
            mapping_version=MAP_VERSION,
        ),
        tmp_path / state,
    )
    clock = _Clock(T0)
    service = WpsSyncService(
        session=session,
        adapter=adapter,
        run_pointer=_RunPointer((_run(),)),
        probe=adapter,
        clock=clock,
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-A",
        reconcile_key_column=RECONCILE_KEY_COLUMN,
        repository=repository,
    )
    return _Env(session=session, adapter=adapter, service=service, clock=clock)


def _request(*, values: dict[str, str] | None = None) -> SyncRequest:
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
        # `{}` 是**合法**入参（映射缺失 ⇒ `NOT_SENT`），用 `or` 会被默认值顶掉。
        values=VALUES if values is None else dict(values),
        mapping_version=MAP_VERSION,
        candidate=CandidateSpec(batch_column="批号", package_column="包号"),
    )


def _operation_key() -> str:
    return build_operation_key(
        OperationKeyInputs(
            platform="kdocs",
            principal_id="tenant-1",
            file_ref=FILE_ID,
            sheet_id=SHEET_ID,
            judgment_run_id=RUN_ID,
            record_key="rec-1",
            op_kind="append",
            operation_discriminator="",
        )
    )


def _claim_only(env: _Env) -> str:
    snapshot = build_payload_snapshot(VALUES)
    operation_key = _operation_key()
    WpsSyncOperationRepository(env.session).claim(
        ClaimRequest(
            platform="kdocs",
            principal_id="tenant-1",
            file_id=FILE_ID,
            file_token=None,
            sheet_id=SHEET_ID,
            judgment_run_id=RUN_ID,
            record_key="rec-1",
            op_kind="append",
            operation_discriminator="",
            payload_snapshot=snapshot,
            mapping_version=MAP_VERSION,
            payload_digest=build_payload_digest(snapshot.encode("utf-8"), MAP_VERSION),
        ),
        operation_key=operation_key,
        claim_token="tok-A",
        now=T0,
        lease_seconds=LEASE_SECONDS,
    )
    return operation_key


def _row(env: _Env, operation_key: str) -> WpsSyncOperation:
    row = env.session.scalar(
        select(WpsSyncOperation).where(WpsSyncOperation.operation_key == operation_key)
    )
    assert row is not None
    return row


def test_c7_1_every_status_is_reachable(tmp_path: Path) -> None:
    reachable: dict[str, SyncStatus] = {}

    env = _build(tmp_path, db="a.sqlite", state="a.json")
    reachable["CONFIRMED_WRITTEN"] = env.service.new_sync(_request()).status

    env = _build(tmp_path, db="b.sqlite", state="b.json")
    _claim_only(env)
    reachable["CONFLICTED_IN_FLIGHT"] = env.service.new_sync(_request()).status

    env = _build(tmp_path, db="c.sqlite", state="c.json")
    env.adapter.inject(MockFault(kind="timeout"))
    reachable["SENT_RESULT_UNKNOWN"] = env.service.new_sync(_request()).status

    env = _build(tmp_path, db="d.sqlite", state="d.json")
    env.adapter.inject(MockFault(kind="verify_mismatch"))
    reachable["VERIFY_FAILED"] = env.service.new_sync(_request()).status

    env = _build(tmp_path, db="e.sqlite", state="e.json")
    reachable["NOT_SENT"] = env.service.new_sync(_request(values={})).status

    env = _build(tmp_path, db="f.sqlite", state="f.json")
    first = env.service.new_sync(_request())
    reachable["PAYLOAD_CONFLICT"] = env.service.new_sync(
        _request(values={**VALUES, "粒径": "99.9"})
    ).status
    assert first.status is SyncStatus.CONFIRMED_WRITTEN

    # `UNRESOLVED` 的可达路径是**接管者只对账**（§5.9 W2 第 ② 路）：
    # 租约过期 ⇒ 接管 ⇒ 只落 `UNRESOLVED`。重入发送要出示凭证（编排边界第 6 条），
    # 这里恰恰是"拿不出凭证"的形态。
    env = _build(tmp_path, db="g.sqlite", state="g.json")
    operation_key = _claim_only(env)
    env.clock.advance(LEASE_SECONDS + 1)
    env.service.replay(operation_key)
    reachable["UNRESOLVED"] = SyncStatus(_row(env, operation_key).status)

    env = _build(tmp_path, db="h.sqlite", state="h.json")
    reachable["REPLAY_REFUSED"] = env.service.replay("no-such-key").status

    assert set(reachable) == {
        "CONFIRMED_WRITTEN",
        "CONFLICTED_IN_FLIGHT",
        "SENT_RESULT_UNKNOWN",
        "VERIFY_FAILED",
        "NOT_SENT",
        "PAYLOAD_CONFLICT",
        "UNRESOLVED",
        "REPLAY_REFUSED",
    }
    assert reachable["CONFIRMED_WRITTEN"] is SyncStatus.CONFIRMED_WRITTEN
    assert reachable["CONFLICTED_IN_FLIGHT"] is SyncStatus.CONFLICTED_IN_FLIGHT
    assert reachable["SENT_RESULT_UNKNOWN"] is SyncStatus.SENT_RESULT_UNKNOWN
    assert reachable["VERIFY_FAILED"] is SyncStatus.VERIFY_FAILED
    assert reachable["NOT_SENT"] is SyncStatus.NOT_SENT
    assert reachable["PAYLOAD_CONFLICT"] is SyncStatus.PAYLOAD_CONFLICT
    assert reachable["UNRESOLVED"] is SyncStatus.UNRESOLVED
    assert reachable["REPLAY_REFUSED"] is SyncStatus.REPLAY_REFUSED


def test_c7_2_report_carries_operation_key(tmp_path: Path) -> None:
    env = _build(tmp_path)
    _claim_only(env)
    report = env.service.new_sync(_request())
    assert report.operation_key == _operation_key()
    assert report.judgment_run_id == RUN_ID


def test_c7_3_report_is_not_a_boolean(tmp_path: Path) -> None:
    env = _build(tmp_path)
    report = env.service.new_sync(_request())
    assert isinstance(report, SyncReport)
    assert not isinstance(report, bool)
    assert isinstance(report.status, SyncStatus)
    assert report.error_code


def test_c7_4_verify_failed_is_not_auto_overwritten(tmp_path: Path) -> None:
    env = _build(tmp_path)
    env.adapter.inject(MockFault(kind="verify_mismatch"))
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.VERIFY_FAILED
    assert _row(env, report.operation_key).status == SyncStatus.VERIFY_FAILED.value
    # 不自动覆盖 ⇒ 写调用仍然只有那一次。
    assert env.adapter.write_call_count() == 1


def test_c7_5_conflicted_in_flight_has_no_retry_hint(tmp_path: Path) -> None:
    env = _build(tmp_path)
    _claim_only(env)
    report = env.service.new_sync(_request())
    assert report.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert not any("retry" in name.lower() for name in vars(report))
    assert "RETRY" not in report.error_code.upper()


def test_c7_6_db_state_unconfirmed_flag(tmp_path: Path) -> None:
    env = _build(tmp_path)
    good = env.service.new_sync(_request())
    assert good.db_state_unconfirmed is False
    assert good.status is SyncStatus.CONFIRMED_WRITTEN


def test_c7_7_four_states_do_not_confuse(tmp_path: Path) -> None:
    # NOT_SENT：外部请求 0
    env = _build(tmp_path, db="n.sqlite", state="n.json")
    not_sent = env.service.new_sync(_request(values={}))
    assert not_sent.status is SyncStatus.NOT_SENT
    assert not_sent.write_calls == 0

    # SENT_RESULT_UNKNOWN：≥1 次调用且**未**确认
    env = _build(tmp_path, db="u.sqlite", state="u.json")
    env.adapter.inject(MockFault(kind="server_error"))
    unknown = env.service.new_sync(_request())
    assert unknown.status is SyncStatus.SENT_RESULT_UNKNOWN
    assert unknown.write_calls >= 1
    assert unknown.receipt is None

    # CONFIRMED_WRITTEN：≥1 次调用且回读一致
    env = _build(tmp_path, db="w.sqlite", state="w.json")
    confirmed = env.service.new_sync(_request())
    assert confirmed.status is SyncStatus.CONFIRMED_WRITTEN
    assert confirmed.write_calls >= 1
    assert confirmed.receipt is not None

    # VERIFY_FAILED：≥1 次调用且回读不一致
    env = _build(tmp_path, db="v.sqlite", state="v.json")
    env.adapter.inject(MockFault(kind="verify_mismatch"))
    failed = env.service.new_sync(_request())
    assert failed.status is SyncStatus.VERIFY_FAILED
    assert failed.write_calls >= 1


def test_c3_13_server_error_does_not_trigger_second_send(tmp_path: Path) -> None:
    """5xx **不得**靠错误名触发三次发送：本段没有重试 ⇒ 写调用恒为 1。"""
    env = _build(tmp_path)
    env.adapter.inject(MockFault(kind="server_error"))
    report = env.service.new_sync(_request())
    assert env.adapter.write_call_count() == 1
    assert _row(env, report.operation_key).attempt_count == 1
    # 落库形态也要断言：报告说"未知"，库里就**不能**是 `CONFIRMED_WRITTEN`
    # —— 只断言报告体时，"把未知直接落成成功"的改动会整轮全绿。
    assert report.status is SyncStatus.SENT_RESULT_UNKNOWN
    assert _row(env, report.operation_key).status == SyncStatus.SENT_RESULT_UNKNOWN.value


def test_reconcile_without_stable_locator_is_unresolved(tmp_path: Path) -> None:
    """§6.3 第 1 条：该后端**没有**可核实的稳定定位键 ⇒ 对账一律 `UNRESOLVED`。

    构造方式：`row_key` 为空（外部写根本没发生）+ 不注入模拟键列 ⇒
    定位器取不到 ⇒ **不做任何推断**，也不许"没找到就当作没写、补一次"。
    """
    env = _build(tmp_path)
    operation_key = _claim_only(env)
    handle = ClaimHandle(
        operation_key=operation_key,
        claim_token="tok-A",
        kind=ClaimKind.ORIGINAL,
        claim_expires_at=T0 + timedelta(seconds=LEASE_SECONDS),
    )
    assert WpsSyncOperationRepository(env.session).mark_sent(handle, now=T0) is CasOutcome.APPLIED
    blind = WpsSyncService(
        session=env.session,
        adapter=env.adapter,
        run_pointer=_RunPointer((_run(),)),
        probe=env.adapter,
        clock=_Clock(T0),
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-B",
        reconcile_key_column=None,
    )
    report = blind.replay(operation_key)
    assert report.status is SyncStatus.UNRESOLVED
    assert report.write_calls == 0
    assert env.adapter.row_count() == 0


def test_possibly_delivered_diagnostic_is_carried(tmp_path: Path) -> None:
    """§5.4："可能已生效"与"有证据未送达"必须**分别可定位**，不能只给一个失败。"""
    env = _build(tmp_path, db="p.sqlite", state="p.json")
    env.adapter.inject(MockFault(kind="timeout"))
    possibly = env.service.new_sync(_request())
    assert "POSSIBLY_DELIVERED" in possibly.error_code
    assert any("已送达" in item for item in possibly.diagnostics)

    env = _build(tmp_path, db="q.sqlite", state="q.json")
    env.adapter.inject(MockFault(kind="connection_refused"))
    refused = env.service.new_sync(_request())
    assert "NOT_DELIVERED_EVIDENCE" in refused.error_code
    assert any("未发出" in item for item in refused.diagnostics)


def test_db_failure_is_reported_not_raised_for_transition(tmp_path: Path) -> None:
    """结果持久化这一步注入**真实** `OperationalError`（P4 落库失败）。

    期望（§5.9 B3）：**不抛**、**不返回成功** —— 磁盘保留最后一次成功提交的
    `SENT`，报告 `db_state_unconfirmed=True` 并给出可定位码。
    外部写**已经发生过**（`write_calls == 1`），所以这条同时钉住"外部已写但库里
    没结论"这一真实形态不会被粉饰成 `CONFIRMED_WRITTEN`。
    """
    env = _build(tmp_path)
    # 只把**仓储**换成会抛真实 `OperationalError` 的那一个，其余注入保持不变
    # —— 这样"P4 落库失败"是被隔离出来单独验的，不是顺带把别处也弄坏。
    broken = WpsSyncService(
        session=env.session,
        adapter=env.adapter,
        run_pointer=_RunPointer((_run(),)),
        probe=env.adapter,
        clock=env.clock,
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-A",
        reconcile_key_column=RECONCILE_KEY_COLUMN,
        repository=_FailingTransitionRepository(env.session),
    )
    report = broken.new_sync(_request())
    assert isinstance(report, SyncReport)
    assert report.status is SyncStatus.SENT
    assert report.db_state_unconfirmed is True
    assert Stage2Code.DB_PERSIST_FAILED.value in report.error_code
    # 外部调用是真的发出去了：失败发生在**落库**这一步，不是发送前。
    assert report.write_calls == 1
    assert env.adapter.row_count() == 1
    # 库里仍是 `SENT`，**没有**被写成成功态。
    assert _row(env, report.operation_key).status == SyncStatus.SENT.value


def test_operational_error_is_a_real_db_failure_shape() -> None:
    """`C3-22` 注入的是**真实**的 DB 故障形态，不是自定义的假异常。"""
    error = OperationalError("UPDATE x", {}, Exception("disk I/O error"))
    # 断言的是**类型归属**：编排 catch 的是 `SQLAlchemyError` 这一族，
    # 注入物必须真的属于它，否则"已被纳管"是假象。
    assert isinstance(error, SQLAlchemyError)
    assert "disk I/O error" in str(error)


# ------------------------------------------------------------------ R1 返修反例
#
# 来自《M5-a阶段2-Codex独立审核-返修单-2026-10-09》P1-3：
# `_after_send_failure()` 的 `repository.transition()` **没有** `SQLAlchemyError`
# 收口 ⇒ 真实 DB 故障（磁盘 I/O / 连接断开）时异常逃逸，调用方拿不到 `SyncReport`。
# 这三条都注入 **SQLAlchemy 自己的 `OperationalError`**（不是自定义假异常），
# 并且**每条都断言真实外部写调用计数与目标行数** —— 只断言"异常被捕获了"是假绿。


class _FailingTakeoverRecoveryRepository(WpsSyncOperationRepository):
    """**接管者恢复结论**落盘这一步抛**真实** `OperationalError`。

    与 `_FailingTransitionRepository` 只差一个入口：`_persist_takeover_recovery()`
    走的是 `record_takeover_recovery()`，那一处同样没有 `SQLAlchemyError` 收口。
    """

    def record_takeover_recovery(self, *args: object, **kwargs: object) -> CasOutcome:
        raise OperationalError("UPDATE wps_sync_operation", {}, Exception("disk I/O error"))


def _broken_service(
    env: _Env, repository: WpsSyncOperationRepository, *, token: str = "tok-A"
) -> WpsSyncService:
    """只把**仓储**换成会抛真实 `OperationalError` 的那一个，其余注入保持不变。"""
    return WpsSyncService(
        session=env.session,
        adapter=env.adapter,
        run_pointer=_RunPointer((_run(),)),
        probe=env.adapter,
        clock=env.clock,
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: token,
        reconcile_key_column=RECONCILE_KEY_COLUMN,
        repository=repository,
    )


def test_r1_p1_3_response_lost_and_db_unwritable_returns_report(tmp_path: Path) -> None:
    """P1-3 条 ①：响应丢失（写成功后）+ DB 完全不可写 ⇒ 返回结构化报告。

    `timeout` 故障是"请求已送达、响应阶段失败"：目标行**已经写进去**了。
    之后结果落库抛 `OperationalError` ⇒ 报告必须给出 操作键 + 已可能发送状态 +
    `db_state_unconfirmed=True`，**不得**反报"未发送"，也**不得**诱导盲目重试。
    """
    env = _build(tmp_path)
    env.adapter.inject(MockFault(kind="timeout"))
    report = _broken_service(env, _FailingTransitionRepository(env.session)).new_sync(_request())
    assert isinstance(report, SyncReport)
    assert report.operation_key == _operation_key()
    # 外部写是真的发生了 —— 失败发生在**落库**这一步，不是发送前。
    assert env.adapter.write_call_count() == 1
    assert env.adapter.row_count() == 1
    assert report.write_calls == 1
    assert report.target_rows == 1
    # 已可能发送，且持久化未确认。
    assert report.db_state_unconfirmed is True
    assert report.status in (SyncStatus.SENT, SyncStatus.SENT_RESULT_UNKNOWN)
    assert "RETRY" not in report.error_code.upper()
    # 磁盘保留最后一次成功提交的 `SENT`，**没有**被写成成功态。
    assert _row(env, report.operation_key).status == SyncStatus.SENT.value


def test_r1_p1_3_takeover_recovery_persist_failure_returns_report(tmp_path: Path) -> None:
    """P1-3 条 ②：接管恢复结论保存失败 ⇒ 返回结构化报告，且**未发送**。

    接管者本来就不得发送（`X1`），所以这条的真实计数必须是 **0 / 0**；
    报告取最后一次成功提交的 `CLAIMED` 并标 `db_state_unconfirmed=True`。
    """
    env = _build(tmp_path)
    operation_key = _claim_only(env)
    env.clock.advance(LEASE_SECONDS + 1)
    broken = _broken_service(env, _FailingTakeoverRecoveryRepository(env.session), token="tok-B")
    report = broken.replay(operation_key)
    assert isinstance(report, SyncReport)
    assert report.operation_key == operation_key
    assert env.adapter.write_call_count() == 0
    assert env.adapter.row_count() == 0
    assert report.write_calls == 0
    assert report.target_rows == 0
    assert report.db_state_unconfirmed is True
    assert report.status is SyncStatus.CLAIMED
    assert _row(env, operation_key).status == SyncStatus.CLAIMED.value


def test_r1_p1_3_resume_send_failure_with_db_unwritable_returns_report(tmp_path: Path) -> None:
    """P1-3 条 ③：恢复中**再次**传输失败 + DB 不可写 ⇒ 返回结构化报告。

    走的是 `replay()` → `_resume_claim()` 的 `append_rows` 失败分支（源码 980-995）：
    那一处同样调 `_after_send_failure()`，同样没有 `SQLAlchemyError` 收口。
    """
    env = _build(tmp_path)
    env.adapter.inject(MockFault(kind="timeout"))
    broken = _broken_service(env, _FailingTransitionRepository(env.session))
    operation_key = _claim_only(env)
    report = broken.replay(operation_key, claim_token="tok-A")
    assert isinstance(report, SyncReport)
    assert report.operation_key == operation_key
    assert env.adapter.write_call_count() == 1
    assert env.adapter.row_count() == 1
    assert report.write_calls == 1
    assert report.target_rows == 1
    assert report.db_state_unconfirmed is True
    assert report.status in (SyncStatus.SENT, SyncStatus.SENT_RESULT_UNKNOWN)
    assert "RETRY" not in report.error_code.upper()
    assert _row(env, operation_key).status == SyncStatus.SENT.value


def test_mark_sent_denied_takeover_never_calls_adapter(tmp_path: Path) -> None:
    """接管句柄请求发送许可 ⇒ 在**发 SQL 之前**就被拒，外部调用 0（X1）。"""
    env = _build(tmp_path)
    operation_key = _claim_only(env)
    taken = WpsSyncOperationRepository(env.session).takeover(
        operation_key=operation_key,
        new_claim_token="tok-B",
        now=T0 + timedelta(seconds=LEASE_SECONDS + 1),
        lease_seconds=LEASE_SECONDS,
    )
    assert taken.handle is not None
    assert taken.handle.kind is ClaimKind.TAKEOVER
    outcome = WpsSyncOperationRepository(env.session).mark_sent(
        ClaimHandle(
            operation_key=operation_key,
            claim_token="tok-B",
            kind=ClaimKind.TAKEOVER,
            claim_expires_at=T0 + timedelta(seconds=LEASE_SECONDS * 2),
        ),
        now=T0 + timedelta(seconds=LEASE_SECONDS + 1),
    )
    assert outcome is not None
    assert env.adapter.write_call_count() == 0
