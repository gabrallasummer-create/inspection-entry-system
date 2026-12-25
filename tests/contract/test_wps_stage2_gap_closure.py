"""M5-a 阶段 3 **T04**：阶段 2 缺口闭合契约。

原授权落点就是本文件。架构设计 §9.2（`M5-a-阶段3-架构设计与任务分解.md`
第 1051 / 1054 行）写死：落点固定为 `tests/contract/test_wps_stage2_gap_closure.py`，
并标注「**截至本轮尚未创建**」。本文件把它建起来，逐条闭合
`outputs/m5a-stage3-verify/83_coverage_gap_notes.md` 里的 A / B / C / D 四类缺口。

每条用例的断言口径（《阶段3-T04剩余任务执行单》第 7 行）
------------------------------------------------------
断言三件事，**不**只断言替身自己：

1. **业务返回码**：`report.status` + `report.error_code` + 关键 `diagnostics`；
2. **DB 最后提交态**：认领行的 `status`（必要时含 `claim_token`）；
3. **外部写调用数 / 目标行数**：`probe.write_call_count()` / `probe.row_count()`。

并配**正向控制**：同一夹具去掉注入后必须走到正常写路径，证明上面的"阻断"
不是因为夹具把状态弄坏了 —— 否则"恒阻断"的实现也能全绿。

注入怎么做（诚实边界，逐条写清）
--------------------------------
* DB 故障一律用**真实** `OperationalError`（SQLAlchemy 自己的形态）；
* 结构性缺列（`claim_kind`）用**真实 DDL** `ALTER TABLE … DROP COLUMN` 造成，
  让 `sync_log._missing_claim_kind` 自己去识别，**不**抛一个假的结构异常；
* 平台侧业务错误用 `errors.py` 里**真实**的异常类；
* 时序类（租约在两次 CAS 之间过期）用**真实时钟推进**制造，不直接改返回值。

**未**闭合、或业务上不可达的分支见文末「§五」，**不硬凑**。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from src.adapters.wps.claim import (
    CasOutcome,
    CasResult,
    ClaimHandle,
    ClaimKind,
    ClaimRequest,
    ClaimResult,
)
from src.adapters.wps.errors import ErrorCode, TransportCode, WpsSyncError, WpsTransportError
from src.adapters.wps.idempotency import (
    OperationKeyInputs,
    build_operation_key,
    build_payload_digest,
    build_payload_snapshot,
)
from src.adapters.wps.mock_adapter import MockFault, MockSheetAdapter, MockTargetConfig
from src.adapters.wps.ports import Cell, SyncStatus, WriteReceipt
from src.adapters.wps.retry import BackoffPolicy, RetryingSheetAdapter
from src.adapters.wps.sync_log import (
    WpsSyncOperation,
    WpsSyncOperationRepository,
    create_wps_sync_tables,
)
from src.application.wps_sync_service import (
    CLAIM_KIND_UNVERIFIABLE,
    CandidateSpec,
    RunPointer,
    Stage2Code,
    SyncRequest,
    TargetProbe,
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

#: 租约在两次 CAS 之间过期的推进步长：一次仍在租约内，两次就过期。
TIME_STEP = 20
#: 直接把时钟推到租约之外。
EXPIRED_AFTER = 3600


# ===========================================================================
# 一、夹具
# ===========================================================================


class _Clock:
    """可控时钟。`step_seconds > 0` ⇒ 每次读取**在租约内推进一步**。

    用它而不是直接改 CAS 返回值：`mark_sent` / `transition` 的 WHERE 写的就是
    `claim_expires_at > now`，只有让**真实时间**越过去才算"租约真的过期了"。
    """

    def __init__(self, now: datetime, *, step_seconds: int = 0) -> None:
        self.now = now
        self.step_seconds = step_seconds
        self.calls = 0

    def __call__(self) -> datetime:
        if self.calls:
            self.now += timedelta(seconds=self.step_seconds)
        self.calls += 1
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


def _run(run_id: str = RUN_ID) -> RunPointer:
    return RunPointer(
        judgment_run_id=run_id,
        input_digest="digest-1",
        status="active",
        record_count=1,
        is_current=True,
    )


class _SingleRunPointer:
    """恒定返回一条 current 运行。"""

    def __init__(self, runs: tuple[RunPointer, ...] | None = None) -> None:
        self._runs = (_run(),) if runs is None else runs

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        return self._runs


class _AmbiguousAfterSendPointer:
    """第 `ambiguous_at` 次查询起返回**两条** current（制造"当前指针歧义"）。

    §10.2：发送后歧义**只**加诊断，**不得**把状态改成 `NOT_SENT`。
    """

    def __init__(self, second: tuple[RunPointer, ...], ambiguous_at: int) -> None:
        self._second = second
        self._ambiguous_at = ambiguous_at
        self.calls = 0

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        self.calls += 1
        return self._second if self.calls >= self._ambiguous_at else (_run(),)


@dataclass
class _Env:
    session: Session
    adapter: MockSheetAdapter
    service: WpsSyncService
    clock: _Clock


def _config() -> MockTargetConfig:
    return MockTargetConfig(
        platform="kdocs",
        sheet_kind="ksheet_v1",
        file_id=FILE_ID,
        sheet_id=SHEET_ID,
        columns=tuple(sorted(VALUES)),
        mapping_version=MAP_VERSION,
    )


def _build(
    tmp_path: Path,
    *,
    db: str,
    state: str,
    clock: _Clock | None = None,
    repository_factory: Callable[[Session], WpsSyncOperationRepository] | None = None,
    adapter: object | None = None,
    probe: TargetProbe | None = None,
    run_pointer: object | None = None,
) -> _Env:
    """`db` 与 `state` **必须成对**换：共用一份 `target.json` 会让后一个 env
    看到前一个写进去的行，被 L2 候选门禁拦掉，测到的就不是目标形态。"""
    engine = create_engine(f"sqlite:///{tmp_path / db}")
    create_wps_sync_tables(engine)
    session = Session(engine)
    real_adapter = MockSheetAdapter(_config(), tmp_path / state) if adapter is None else adapter
    resolved_clock = _Clock(T0) if clock is None else clock
    repository = None if repository_factory is None else repository_factory(session)
    service = WpsSyncService(
        session=session,
        adapter=real_adapter,  # type: ignore[arg-type]
        run_pointer=_SingleRunPointer() if run_pointer is None else run_pointer,  # type: ignore[arg-type]
        probe=probe if probe is not None else real_adapter,  # type: ignore[arg-type]
        clock=resolved_clock,
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-A",
        reconcile_key_column=RECONCILE_KEY_COLUMN,
        repository=repository,
    )
    return _Env(session=session, adapter=real_adapter, service=service, clock=resolved_clock)  # type: ignore[arg-type]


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


def _claim_only(session: Session) -> str:
    """插一条已认领、租约未过期的行（`claim_kind` 由唯一建行入口写成 `original`）。"""
    snapshot = build_payload_snapshot(VALUES)
    operation_key = _operation_key()
    WpsSyncOperationRepository(session).claim(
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


def _row_of(session: Session) -> WpsSyncOperation:
    row = session.scalar(
        select(WpsSyncOperation).where(WpsSyncOperation.operation_key == _operation_key())
    )
    assert row is not None
    return row


def _maybe_row(session: Session) -> WpsSyncOperation | None:
    return session.scalar(
        select(WpsSyncOperation).where(WpsSyncOperation.operation_key == _operation_key())
    )


def _status_of(session: Session) -> str:
    """**只**读 `status` 列：缺列场景下 ORM 全列查询会失败（见 §四那条用例）。"""
    found = session.execute(
        text("SELECT status FROM wps_sync_operation WHERE operation_key = :key"),
        {"key": _operation_key()},
    ).first()
    assert found is not None
    return str(found[0])


def _set_claim_kind(session: Session, claim_kind: str | None) -> None:
    session.execute(
        update(WpsSyncOperation)
        .where(WpsSyncOperation.operation_key == _operation_key())
        .values(claim_kind=claim_kind)
    )
    session.commit()


# ===========================================================================
# 二、注入替身（**只**替换 seam，不改动任何生产源码）
# ===========================================================================


class _RaiseOnWriteAdapter(MockSheetAdapter):
    """外部写调用**先计数**再抛出真实异常。

    计数必须在抛之前：真正的平台侧拒绝也是"请求已经发出去才被拒"，
    记成 0 会把"可能已写入"粉饰成"根本没发"。
    """

    def __init__(
        self,
        config: MockTargetConfig,
        state_path: Path,
        exc: Exception,
        clock: _Clock | None = None,
    ) -> None:
        super().__init__(config, state_path)
        self._exc = exc
        self._clock = clock

    def append_rows(
        self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        state = self._load()
        state["write_calls"] = int(state.get("write_calls", 0)) + 1
        self._flush(state)
        if self._clock is not None:
            # 外部调用耗时 ⇒ 租约被耗尽（真实时序，不是改返回值）
            self._clock.advance(EXPIRED_AFTER)
        raise self._exc


class _AppendThenExpireAdapter(MockSheetAdapter):
    """写**成功**了，但外部调用耗时把租约耗尽 ⇒ 结果保存的 CAS 自然落空。"""

    def __init__(self, config: MockTargetConfig, state_path: Path, clock: _Clock) -> None:
        super().__init__(config, state_path)
        self._clock = clock

    def append_rows(
        self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        receipt = super().append_rows(file_id, sheet_id, rows)
        self._clock.advance(EXPIRED_AFTER)
        return receipt


class _ReadFailsAdapter(MockSheetAdapter):
    """读表失败：平台侧拒绝读。`after_write=True` ⇒ 只在写之后（回读）失败。"""

    def __init__(self, config: MockTargetConfig, state_path: Path, *, after_write: bool) -> None:
        super().__init__(config, state_path)
        self._after_write = after_write

    def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple[Cell, ...]:
        if not self._after_write or self.write_call_count() >= 1:
            raise WpsSyncError(ErrorCode.PERMISSION_DENIED, "目标在读测阶段拒绝读取")
        return super().find_rows(file_id, sheet_id, locator)


class _TakeoverFailsRepository(WpsSyncOperationRepository):
    """接管这一步 DB 完全不可写（真实 `OperationalError`：连接断开 / 磁盘 I/O）。"""

    def takeover(
        self,
        *,
        operation_key: str,
        new_claim_token: str,
        now: datetime,
        lease_seconds: int,
    ) -> CasResult:
        raise OperationalError("UPDATE wps_sync_operation", {}, Exception("connection lost"))


class _TakeoverLosesRaceRepository(WpsSyncOperationRepository):
    """另一进程刚刚续过租约 ⇒ 本行**不再**具备接管资格（CAS 自然落空）。"""

    def takeover(
        self,
        *,
        operation_key: str,
        new_claim_token: str,
        now: datetime,
        lease_seconds: int,
    ) -> CasResult:
        self._session.execute(
            update(WpsSyncOperation)
            .where(WpsSyncOperation.operation_key == operation_key)
            .values(claim_expires_at=now + timedelta(seconds=lease_seconds))
        )
        self._session.commit()
        return super().takeover(
            operation_key=operation_key,
            new_claim_token=new_claim_token,
            now=now,
            lease_seconds=lease_seconds,
        )


class _TakeoverThenExpireRepository(WpsSyncOperationRepository):
    """接管成功之后租约被耗尽 ⇒ 接管者的恢复结论**落不了库**。"""

    def __init__(self, session: Session, clock: _Clock) -> None:
        super().__init__(session)
        self._clock = clock

    def takeover(
        self,
        *,
        operation_key: str,
        new_claim_token: str,
        now: datetime,
        lease_seconds: int,
    ) -> CasResult:
        result = super().takeover(
            operation_key=operation_key,
            new_claim_token=new_claim_token,
            now=now,
            lease_seconds=lease_seconds,
        )
        self._clock.advance(EXPIRED_AFTER)
        return result


class _MarkSentFailsRepository(WpsSyncOperationRepository):
    """发送许可这一步 DB 不可写（真实 `OperationalError`）。"""

    def mark_sent(self, handle: ClaimHandle, *, now: datetime) -> CasOutcome:
        raise OperationalError("UPDATE wps_sync_operation", {}, Exception("disk I/O error"))


class _LegacySchemaRepository(WpsSyncOperationRepository):
    """认领成功后把表改成**没有 `claim_kind` 列**的旧 schema（**真实 DDL**）。

    不用假异常冒充：缺列是**结构**问题，真实形态是 SQLAlchemy 抛
    `OperationalError: no such column: claim_kind`，再由
    `sync_log._missing_claim_kind` 收口成
    `WpsSyncError(UNRESOLVED, CLAIM_KIND_COLUMN_MISSING)`。
    这里改的是**临时库副本**，与 `sync_log` docstring 第 ④ 条一致。
    """

    dropped = False

    def claim(
        self,
        request: ClaimRequest,
        *,
        operation_key: str,
        claim_token: str,
        now: datetime,
        lease_seconds: int,
    ) -> ClaimResult:
        result = super().claim(
            request,
            operation_key=operation_key,
            claim_token=claim_token,
            now=now,
            lease_seconds=lease_seconds,
        )
        self._session.execute(text("ALTER TABLE wps_sync_operation DROP COLUMN claim_kind"))
        self._session.commit()
        _LegacySchemaRepository.dropped = True
        return result


class _LateClaimRepository(WpsSyncOperationRepository):
    """模拟**并发认领**：P0 的 existing 查询没看到行，P1 认领时别进程已抢先落行。"""

    def __init__(self, session: Session, competitor: Session) -> None:
        super().__init__(session)
        self._competitor = competitor
        self.claims = 0

    def claim(
        self,
        request: ClaimRequest,
        *,
        operation_key: str,
        claim_token: str,
        now: datetime,
        lease_seconds: int,
    ) -> ClaimResult:
        self.claims += 1
        if self.claims == 1:
            WpsSyncOperationRepository(self._competitor).claim(
                request,
                operation_key=operation_key,
                claim_token="tok-other",
                now=now,
                lease_seconds=lease_seconds,
            )
        return super().claim(
            request,
            operation_key=operation_key,
            claim_token=claim_token,
            now=now,
            lease_seconds=lease_seconds,
        )


class _RowVanishesAfterFirstRead(WpsSyncService):
    """行在**首次读取之后**被归档清理 ⇒ 回执所在的二次读取找不到行。

    为什么只能这样注入：`_receipt_from_row()` 内部直接调 `_load_row()`，
    没有别的 seam 可插；这里替换的正是"这一行还在不在"这个事实来源。
    """

    load_calls = 0

    def _load_row(self, operation_key: str) -> WpsSyncOperation | None:
        _RowVanishesAfterFirstRead.load_calls += 1
        if _RowVanishesAfterFirstRead.load_calls >= 2:
            return None
        return super()._load_row(operation_key)


# ===========================================================================
# 三、优先项（执行单点名的几类）
# ===========================================================================


def test_gap_unverifiable_claim_kind_denies_the_send(tmp_path: Path) -> None:
    """来源不可核实 ⇒ **禁止发送**（`SEND_PERMISSION_DENIED:HOLDER_NOT_PROVEN`）。

    覆盖缺口（`replay` L595）。
    """
    env = _build(tmp_path, db="u1.sqlite", state="u1.json")
    operation_key = _claim_only(env.session)
    _set_claim_kind(env.session, None)
    token_before = str(_row_of(env.session).claim_token)

    report = env.service.replay(operation_key, claim_token=token_before)

    assert report.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert (
        report.error_code
        == f"{Stage2Code.SEND_PERMISSION_DENIED.value}:{Stage2Code.HOLDER_NOT_PROVEN.value}"
    )
    assert CLAIM_KIND_UNVERIFIABLE in report.diagnostics
    # 外部写调用一次都没有：拿不出来源 ⇒ 一个字节都不许发出去。
    assert report.write_calls == 0
    assert report.target_rows == 0
    # DB 保持最后一次成功提交的 CLAIMED，token 没被改写。
    row = _row_of(env.session)
    assert row.status == SyncStatus.CLAIMED.value
    assert row.claim_token == token_before


def test_gap_unverifiable_claim_kind_control_may_send(tmp_path: Path) -> None:
    """**正向控制**：除来源外完全相同，来源可核实 ⇒ **必须**能到达外部写。"""
    env = _build(tmp_path, db="u2.sqlite", state="u2.json")
    operation_key = _claim_only(env.session)
    _set_claim_kind(env.session, ClaimKind.ORIGINAL.value)

    report = env.service.replay(operation_key, claim_token=str(_row_of(env.session).claim_token))

    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert report.write_calls == 1
    assert report.target_rows == 1
    assert _row_of(env.session).status == SyncStatus.CONFIRMED_WRITTEN.value


def test_gap_takeover_db_failure_is_reported_structurally(tmp_path: Path) -> None:
    """接管这一步 DB 不可写 ⇒ 结构化报告，**不逃逸**（`replay` L619-622）。"""
    env = _build(
        tmp_path,
        db="t1.sqlite",
        state="t1.json",
        repository_factory=_TakeoverFailsRepository,
    )
    operation_key = _claim_only(env.session)
    token_before = str(_row_of(env.session).claim_token)
    env.clock.advance(EXPIRED_AFTER)  # 租约过期才会走接管分支（`replay` L611）

    report = env.service.replay(operation_key, claim_token=token_before)

    assert report.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert (
        report.error_code
        == f"{Stage2Code.SEND_PERMISSION_DENIED.value}:{Stage2Code.DB_PERSIST_FAILED.value}"
    )
    # 诊断必须能区分"连接断了"与"语句被拒"（P1-3 补它的理由）。
    assert "DB:OperationalError" in report.diagnostics
    assert report.db_state_unconfirmed is True
    assert report.write_calls == 0
    assert _row_of(env.session).status == SyncStatus.CLAIMED.value


def test_gap_takeover_cas_not_applied_is_conflicted(tmp_path: Path) -> None:
    """接管 CAS 落空（别进程已续租）⇒ `CONFLICTED_IN_FLIGHT`（`replay` L637）。"""
    env = _build(
        tmp_path,
        db="t2.sqlite",
        state="t2.json",
        repository_factory=_TakeoverLosesRaceRepository,
    )
    operation_key = _claim_only(env.session)
    token_before = str(_row_of(env.session).claim_token)
    env.clock.advance(EXPIRED_AFTER)

    report = env.service.replay(operation_key, claim_token=token_before)

    assert report.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert report.error_code.startswith(f"{Stage2Code.SEND_PERMISSION_DENIED.value}:")
    assert report.write_calls == 0
    assert report.target_rows == 0
    # 没接管成功 ⇒ token 没被换掉（别人的认领不许被篡夺）。
    assert _row_of(env.session).claim_token == token_before


def test_gap_resume_claim_db_failure_stays_claimed(tmp_path: Path) -> None:
    """重入发送时 `mark_sent` DB 不可写 ⇒ 如实报**未发送**（L1151-1153）。"""
    env = _build(
        tmp_path,
        db="t3.sqlite",
        state="t3.json",
        repository_factory=_MarkSentFailsRepository,
    )
    operation_key = _claim_only(env.session)

    report = env.service.replay(operation_key, claim_token=str(_row_of(env.session).claim_token))

    assert report.status is SyncStatus.CLAIMED
    assert (
        report.error_code
        == f"{Stage2Code.SEND_PERMISSION_DENIED.value}:{Stage2Code.DB_PERSIST_FAILED.value}"
    )
    assert "DB:OperationalError" in report.diagnostics
    assert report.db_state_unconfirmed is True
    assert report.write_calls == 0
    assert _row_of(env.session).status == SyncStatus.CLAIMED.value


def test_gap_resume_claim_lease_expires_between_check_and_cas(tmp_path: Path) -> None:
    """租约在"判定未过期"与"执行 CAS"之间过期 ⇒ 落空（L1167）。"""
    env = _build(
        tmp_path, db="t4.sqlite", state="t4.json", clock=_Clock(T0, step_seconds=TIME_STEP)
    )
    operation_key = _claim_only(env.session)

    report = env.service.replay(operation_key, claim_token=str(_row_of(env.session).claim_token))

    assert report.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert (
        report.error_code
        == f"{Stage2Code.SEND_PERMISSION_DENIED.value}:{CasOutcome.LEASE_EXPIRED.value}"
    )
    assert report.write_calls == 0
    assert _row_of(env.session).status == SyncStatus.CLAIMED.value


def test_gap_resume_claim_send_error_is_unknown(tmp_path: Path) -> None:
    """恢复路径上发送抛**非传输**的 `WpsSyncError` ⇒ 收口（L1195-1196）。"""
    adapter = _RaiseOnWriteAdapter(
        _config(),
        tmp_path / "t5.json",
        WpsSyncError(ErrorCode.PERMISSION_DENIED, "重入发送被平台拒绝"),
    )
    env = _build(tmp_path, db="t5.sqlite", state="t5.json", adapter=adapter, probe=adapter)
    operation_key = _claim_only(env.session)

    report = env.service.replay(operation_key, claim_token=str(_row_of(env.session).claim_token))

    assert report.status is SyncStatus.SENT_RESULT_UNKNOWN
    assert report.error_code == ErrorCode.PERMISSION_DENIED.value
    assert report.write_calls == 1
    assert report.target_rows == 0
    assert _row_of(env.session).status == SyncStatus.SENT_RESULT_UNKNOWN.value


# ===========================================================================
# 四、A / B / C / D 四类缺口
# ===========================================================================


def test_gap_after_send_failure_cas_not_applied_keeps_sent(tmp_path: Path) -> None:
    """发送失败后结果落不了库 ⇒ 保留最后一次成功提交的 `SENT`（L920）。"""
    clock = _Clock(T0)
    adapter = _RaiseOnWriteAdapter(
        _config(),
        tmp_path / "a1.json",
        WpsTransportError(
            TransportCode.TIMEOUT,
            possibly_delivered=True,
            evidence="请求已送达、响应阶段失败",
        ),
        clock,
    )
    env = _build(
        tmp_path, db="a1.sqlite", state="a1.json", clock=clock, adapter=adapter, probe=adapter
    )

    report = env.service.new_sync(_request())

    assert report.status is SyncStatus.SENT
    assert report.error_code == Stage2Code.POSSIBLY_DELIVERED.value
    assert Stage2Code.DB_PERSIST_FAILED.value in report.diagnostics
    assert report.db_state_unconfirmed is True
    assert report.write_calls == 1
    assert _row_of(env.session).status == SyncStatus.SENT.value


def test_gap_after_send_failure_control_within_lease_lands_unknown(tmp_path: Path) -> None:
    """**正向控制**：租约仍在 ⇒ 同一形态必须落成 `SENT_RESULT_UNKNOWN`。"""
    adapter = _RaiseOnWriteAdapter(
        _config(),
        tmp_path / "a2.json",
        WpsTransportError(
            TransportCode.TIMEOUT,
            possibly_delivered=True,
            evidence="请求已送达、响应阶段失败",
        ),
    )
    env = _build(tmp_path, db="a2.sqlite", state="a2.json", adapter=adapter, probe=adapter)

    report = env.service.new_sync(_request())

    assert report.status is SyncStatus.SENT_RESULT_UNKNOWN
    assert report.db_state_unconfirmed is False
    assert _row_of(env.session).status == SyncStatus.SENT_RESULT_UNKNOWN.value


def test_gap_persist_result_first_step_not_applied(tmp_path: Path) -> None:
    """`UNRESOLVED` 要两步迁移，**第一步**就落空 ⇒ 报 `SENT`（L988）。"""
    clock = _Clock(T0)
    adapter = _AppendThenExpireAdapter(_config(), tmp_path / "a3.json", clock)
    adapter.inject(MockFault(kind="row_moved"))  # 回读坐标失效 ⇒ UNRESOLVED
    env = _build(
        tmp_path, db="a3.sqlite", state="a3.json", clock=clock, adapter=adapter, probe=adapter
    )

    report = env.service.new_sync(_request())

    assert report.status is SyncStatus.SENT
    assert report.error_code == Stage2Code.DB_PERSIST_FAILED.value
    assert report.db_state_unconfirmed is True
    # 行确实写出去了（`target_rows == 1`）：不是"没写却报 UNRESOLVED"的假象。
    assert report.write_calls == 1
    assert report.target_rows == 1
    assert _row_of(env.session).status == SyncStatus.SENT.value


def test_gap_takeover_recovery_not_applied(tmp_path: Path) -> None:
    """接管者的恢复结论落不了库 ⇒ 报 `CLAIMED` + `db_state_unconfirmed`（L1093）。"""
    clock = _Clock(T0)
    env = _build(
        tmp_path,
        db="a4.sqlite",
        state="a4.json",
        clock=clock,
        repository_factory=lambda session: _TakeoverThenExpireRepository(session, clock),
    )
    operation_key = _claim_only(env.session)
    clock.advance(EXPIRED_AFTER)

    report = env.service.replay(operation_key)

    assert report.status is SyncStatus.CLAIMED
    assert report.error_code == Stage2Code.DB_PERSIST_FAILED.value
    assert report.db_state_unconfirmed is True
    assert Stage2Code.TAKEOVER_RECONCILE_ONLY.value in report.diagnostics
    # 接管者本就不得发送 ⇒ 真实计数 0/0。
    assert report.write_calls == 0
    assert report.target_rows == 0
    assert _row_of(env.session).status == SyncStatus.CLAIMED.value


def test_gap_send_plain_sync_error_is_recorded_as_unknown(tmp_path: Path) -> None:
    """发送阶段抛**非传输**的 `WpsSyncError` ⇒ 按其错误码收口（L501-502）。"""
    adapter = _RaiseOnWriteAdapter(
        _config(),
        tmp_path / "b1.json",
        WpsSyncError(ErrorCode.PERMISSION_DENIED, "平台拒绝写入"),
    )
    env = _build(tmp_path, db="b1.sqlite", state="b1.json", adapter=adapter, probe=adapter)

    report = env.service.new_sync(_request())

    assert report.status is SyncStatus.SENT_RESULT_UNKNOWN
    assert report.error_code == ErrorCode.PERMISSION_DENIED.value
    assert ErrorCode.PERMISSION_DENIED.value in report.diagnostics
    assert report.write_calls == 1
    assert report.target_rows == 0
    assert _row_of(env.session).status == SyncStatus.SENT_RESULT_UNKNOWN.value


def test_gap_candidate_read_failure_blocks_before_claim(tmp_path: Path) -> None:
    """候选检查读表失败 ⇒ **阻断**，且**没有**认领（L757-758）。"""
    adapter = _ReadFailsAdapter(_config(), tmp_path / "b2.json", after_write=False)
    env = _build(tmp_path, db="b2.sqlite", state="b2.json", adapter=adapter, probe=adapter)

    report = env.service.new_sync(_request())

    assert report.status is SyncStatus.BLOCKED_CANDIDATE_CHECK_UNAVAILABLE
    assert report.error_code == Stage2Code.CANDIDATE_CHECK_FAILED.value
    assert report.write_calls == 0
    assert report.target_rows == 0
    # 阻断发生在认领之前 ⇒ 库里根本不该有认领行。
    assert _maybe_row(env.session) is None


def test_gap_candidate_read_failure_control_readable_is_not_blocked(tmp_path: Path) -> None:
    """**正向控制**：目标可读 ⇒ 门禁放行，走到外部写。"""
    env = _build(tmp_path, db="b3.sqlite", state="b3.json")

    report = env.service.new_sync(_request())

    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert report.write_calls == 1
    assert report.target_rows == 1


def test_gap_read_back_failure_is_unresolved(tmp_path: Path) -> None:
    """写后回读抛错 ⇒ `UNRESOLVED`（**不**据"读不回"推断"没写"）（L826-827）。"""
    adapter = _ReadFailsAdapter(_config(), tmp_path / "b4.json", after_write=True)
    env = _build(tmp_path, db="b4.sqlite", state="b4.json", adapter=adapter, probe=adapter)

    report = env.service.new_sync(_request())

    assert report.status is SyncStatus.UNRESOLVED
    # 回执是**外部写调用**的真实产物，与本条"回读无法确定"是两件事：
    # 状态为 `UNRESOLVED` 时它仍带写时落点（`index:0`），这一点如实记录在此，
    # **不**断言它为 `None` —— 断言成 `None` 反而会掩盖真实行为。
    assert report.receipt is not None
    assert report.receipt.target_locator == "index:0"
    # 关键：行**确实**写出去了一条。若这里 rows 为 0，说明把"回读失败"
    # 错判成了"没写"，那才是真正的缺陷。
    assert report.write_calls == 1
    assert report.target_rows == 1
    assert _row_of(env.session).status == SyncStatus.UNRESOLVED.value


def test_gap_existing_row_broken_snapshot_is_payload_conflict(tmp_path: Path) -> None:
    """既有行快照**形状**坏掉 ⇒ `PAYLOAD_CONFLICT`，不是未捕获异常（L336-340）。"""
    env = _build(tmp_path, db="b5.sqlite", state="b5.json")
    _claim_only(env.session)
    row = _row_of(env.session)
    row.payload_snapshot = "{broken"
    env.session.commit()

    report = env.service.new_sync(_request())

    assert report.status is SyncStatus.PAYLOAD_CONFLICT
    assert report.error_code == ErrorCode.PAYLOAD_SNAPSHOT_INVALID.value
    assert ErrorCode.DIGEST_SNAPSHOT_MISMATCH.value in report.diagnostics
    assert report.write_calls == 0
    assert _row_of(env.session).status == SyncStatus.CLAIMED.value


def test_gap_claim_hit_by_concurrent_process(tmp_path: Path) -> None:
    """P0 没看到行、P1 认领时别进程已抢先 ⇒ 返回**它**的状态（L418）。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'c1.sqlite'}")
    create_wps_sync_tables(engine)
    main = Session(engine)
    competitor = Session(engine)
    adapter = MockSheetAdapter(_config(), tmp_path / "c1.json")
    service = WpsSyncService(
        session=main,
        adapter=adapter,
        run_pointer=_SingleRunPointer(),
        probe=adapter,
        clock=_Clock(T0),
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-A",
        reconcile_key_column=RECONCILE_KEY_COLUMN,
        repository=_LateClaimRepository(main, competitor),
    )

    report = service.new_sync(_request())

    assert report.status is SyncStatus.CONFLICTED_IN_FLIGHT
    assert report.write_calls == 0
    assert report.target_rows == 0
    # 没有篡夺别人的认领：行上的 token 仍是抢先那一方的。
    assert _row_of(main).claim_token == "tok-other"


def test_gap_claim_hit_control_no_competitor_reaches_write(tmp_path: Path) -> None:
    """**正向控制**：没有并发抢占 ⇒ 正常认领并写出。

    与上一条的夹具**只**差"没有竞争者"这一处：用**默认**仓储（不是把竞争者
    换成空 Session —— 那样控制组根本没有对照意义）。
    """
    engine = create_engine(f"sqlite:///{tmp_path / 'c2.sqlite'}")
    create_wps_sync_tables(engine)
    main = Session(engine)
    adapter = MockSheetAdapter(_config(), tmp_path / "c2.json")
    service = WpsSyncService(
        session=main,
        adapter=adapter,
        run_pointer=_SingleRunPointer(),
        probe=adapter,
        clock=_Clock(T0),
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-A",
        reconcile_key_column=RECONCILE_KEY_COLUMN,
    )

    report = service.new_sync(_request())

    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert report.write_calls == 1


def test_gap_missing_claim_kind_column_is_structural(tmp_path: Path) -> None:
    """旧 schema **缺列** ⇒ 结构化阻断，报 `UNRESOLVED`，不逃逸（L721 + `_failure_code_of`）。

    注意：缺列后 ORM 的全列查询会失败，故本条用裸列 SQL 读 `status`。
    """
    env = _build(
        tmp_path,
        db="c3.sqlite",
        state="c3.json",
        repository_factory=_LegacySchemaRepository,
    )

    report = env.service.new_sync(_request())

    assert _LegacySchemaRepository.dropped is True
    assert report.status is SyncStatus.CLAIMED
    assert (
        report.error_code
        == f"{Stage2Code.SEND_PERMISSION_DENIED.value}:{Stage2Code.DB_PERSIST_FAILED.value}"
    )
    # `UNRESOLVED` 来自 `sync_log` 的收口，不是"笼统的 DB 故障"。
    assert ErrorCode.UNRESOLVED.value in report.diagnostics
    assert report.db_state_unconfirmed is True
    assert report.write_calls == 0
    assert _status_of(env.session) == SyncStatus.CLAIMED.value


def test_gap_run_pointer_ambiguous_after_send_only_diagnoses(tmp_path: Path) -> None:
    """发送后 current 变成**多条** ⇒ 只加诊断，**不得**报 `NOT_SENT`（L1222）。"""
    pointer = _AmbiguousAfterSendPointer((_run(), _run("run-2")), ambiguous_at=3)
    env = _build(tmp_path, db="c4.sqlite", state="c4.json", run_pointer=pointer)

    report = env.service.new_sync(_request())

    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert Stage2Code.RUN_POINTER_CHANGED.value in report.diagnostics
    assert report.write_calls == 1
    assert report.target_rows == 1


def test_gap_receipt_row_vanished_gives_no_receipt(tmp_path: Path) -> None:
    """行在首次读取后被归档 ⇒ 回执为 `None`，但**状态仍如实**（L1232）。"""
    env = _build(tmp_path, db="c5.sqlite", state="c5.json")
    assert env.service.new_sync(_request()).status is SyncStatus.CONFIRMED_WRITTEN

    _RowVanishesAfterFirstRead.load_calls = 0
    vanishing = _RowVanishesAfterFirstRead(
        session=env.session,
        adapter=env.adapter,
        run_pointer=_SingleRunPointer(),
        probe=env.adapter,
        clock=env.clock,
        lease_seconds=LEASE_SECONDS,
        token_factory=lambda: "tok-A",
        reconcile_key_column=RECONCILE_KEY_COLUMN,
    )
    report = vanishing.replay(_operation_key())

    assert report.status is SyncStatus.CONFIRMED_WRITTEN
    assert report.receipt is None
    assert _RowVanishesAfterFirstRead.load_calls == 2
    # 报告不夸大：真实计数仍是首次同步那一次写。
    assert report.write_calls == 1
    assert report.target_rows == 1


def test_gap_default_token_factory_is_unique(tmp_path: Path) -> None:
    """D 类：默认令牌工厂**每次都不同**（L232）。

    两条 business 断言：① 唯一（否则第二次认领会撞上别人的 token ⇒ fencing 失效）；
    ② 形态合法（32 位十六进制）。
    """
    env = _build(tmp_path, db="d1.sqlite", state="d1.json")
    engine = create_engine(f"sqlite:///{tmp_path / 'd2.sqlite'}")
    create_wps_sync_tables(engine)
    other = WpsSyncService(
        session=Session(engine),
        adapter=env.adapter,
        run_pointer=_SingleRunPointer(),
        probe=env.adapter,
        clock=_Clock(T0),
        lease_seconds=LEASE_SECONDS,
        reconcile_key_column=RECONCILE_KEY_COLUMN,
    )

    first = other._token()
    second = other._token()
    assert first != second
    assert len(first) == 32
    assert int(first, 16) >= 0


# ===========================================================================
# 五、C3-13：注入 `policy` 之后仍成立
# ===========================================================================


def test_c3_13_still_holds_after_the_retry_policy_is_injected(tmp_path: Path) -> None:
    """C3-13 在**真实重试装饰器 + `BackoffPolicy`** 装配后仍成立。

    5xx（`possibly_delivered=True`）⇒ `MUST_RECONCILE` ⇒ 装饰器**不得**重试。
    本条断言"没第二次发送"**且**"根本没进退避等待"。
    """
    sleeps: list[float] = []
    inner = MockSheetAdapter(_config(), tmp_path / "e1.json")
    inner.inject(MockFault(kind="server_error"))
    retrying = RetryingSheetAdapter(
        inner, sleeper=sleeps.append, policy=BackoffPolicy(max_attempts=3)
    )
    env = _build(tmp_path, db="e1.sqlite", state="e1.json", adapter=retrying, probe=inner)

    report = env.service.new_sync(_request())

    assert inner.write_call_count() == 1
    assert sleeps == []
    assert report.status is SyncStatus.SENT_RESULT_UNKNOWN
    assert report.error_code == Stage2Code.POSSIBLY_DELIVERED.value
    assert _row_of(env.session).status == SyncStatus.SENT_RESULT_UNKNOWN.value


def test_c3_13_control_policy_is_really_wired(tmp_path: Path) -> None:
    """**正向控制**：证明上一条的"不重试"不是因为装饰器根本没接上。

    有证据未送达（`possibly_delivered=False` + `evidence`）⇒ 按 `policy` 真重试：
    3 次尝试、2 次退避等待，随后仍按 §5.4 收口。
    """
    sleeps: list[float] = []
    inner = _RaiseOnWriteAdapter(
        _config(),
        tmp_path / "e2.json",
        WpsTransportError(
            TransportCode.CONNECTION_REFUSED,
            possibly_delivered=False,
            evidence="连接在建立阶段被拒，请求体未发出",
        ),
    )
    retrying = RetryingSheetAdapter(
        inner,
        sleeper=sleeps.append,
        policy=BackoffPolicy(max_attempts=3, base_seconds=0.1),
    )
    env = _build(tmp_path, db="e2.sqlite", state="e2.json", adapter=retrying, probe=inner)

    report = env.service.new_sync(_request())

    assert inner.write_call_count() == 3
    assert len(sleeps) == 2
    assert report.status is SyncStatus.SENT_RESULT_UNKNOWN
    assert report.error_code == Stage2Code.NOT_DELIVERED_EVIDENCE.value
    assert _row_of(env.session).status == SyncStatus.SENT_RESULT_UNKNOWN.value


# ===========================================================================
# 六、缺口 → 用例映射，以及**未闭合项**的如实声明
# ===========================================================================
#
# 映射表（左侧行号取自 `83_coverage_gap_notes.md` §2.1/§2.2 的**实测缺行**）
# -------------------------------------------------------------------------
# | 缺行        | 用例                                                        |
# |-------------|-------------------------------------------------------------|
# | 232         | test_gap_default_token_factory_is_unique                    |
# | 336-340     | test_gap_existing_row_broken_snapshot_is_payload_conflict   |
# | 418         | test_gap_claim_hit_by_concurrent_process（+control）         |
# | 501-502     | test_gap_send_plain_sync_error_is_recorded_as_unknown       |
# | 595         | test_gap_unverifiable_claim_kind_denies_the_send（+control） |
# | 619-622     | test_gap_takeover_db_failure_is_reported_structurally       |
# | 637         | test_gap_takeover_cas_not_applied_is_conflicted             |
# | 721         | test_gap_missing_claim_kind_column_is_structural            |
# | 757-758     | test_gap_candidate_read_failure_blocks_before_claim（+ctrl） |
# | 826-827     | test_gap_read_back_failure_is_unresolved                    |
# | 920         | test_gap_after_send_failure_cas_not_applied_keeps_sent(+ctl)|
# | 988         | test_gap_persist_result_first_step_not_applied              |
# | 1093        | test_gap_takeover_recovery_not_applied                      |
# | 1151-1153   | test_gap_resume_claim_db_failure_stays_claimed              |
# | 1167        | test_gap_resume_claim_lease_expires_between_check_and_cas   |
# | 1195-1196   | test_gap_resume_claim_send_error_is_unknown                 |
# | 1222        | test_gap_run_pointer_ambiguous_after_send_only_diagnoses    |
# | 1232        | test_gap_receipt_row_vanished_gives_no_receipt              |
# | C3-13       | test_c3_13_still_holds_after_the_retry_policy_is_injected   |
# |             | （+ test_c3_13_control_policy_is_really_wired）             |
#
# **上表是"设计意图"，不是"已覆盖证明"**：某行是否被真正执行，以
# `outputs/m5a-stage3-verify/21-T04验证输出/` 里的**实测覆盖率输出**为准，
# 本文件不替它下结论。
#
# 未闭合 / 不在本文件职责（如实列出，不硬凑 100%）
# -----------------------------------------------
# 1. `token_store.py:110`、`token_store.py:195`、`ratelimit.py:217-218` 三处缺行
#    属**三个新模块**，不是 `wps_sync_service` 的 A/B/C/D 缺口 ⇒ 本文件不碰；
#    它们在 `83_coverage_gap_notes.md` §1 单列，达标判定是"≥95%"，不是"清零"。
# 2. **逐用例覆盖率归属**本文件不做（那要逐条 `--cov` 单跑）；
#    由 `21_t04_verify_driver.py` 的 T1 趟（只跑本文件）给出**整文件级**归属。
# 3. 全程**不接真实 WPS / 生产库**：外部写一律走 `MockSheetAdapter`
#    或本文件内定义的替身，替身只替换**接缝**（仓储/适配器/时钟/指针），
#    不改被测服务的分支判定逻辑。
