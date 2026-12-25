"""M5-a 阶段 2：发送 / 失败 / 恢复**编排**与两个入口（范围 §11.1 #11）。

**冻结件的改动情况（必须写准，不能含糊）**：阶段 1 冻结六件中，`ports` /
`identity` / `idempotency` / `claim` **四件一个字节都没动**；
`errors.py` 按《M5-a 阶段2-接口缺口与限定解冻请求》**方案 B** 做了**限定解冻**：
只在文件**尾部追加**了 `TransportCode` / `WpsTransportError` 两个新类，
`ErrorCode` 与既有异常类的成员、签名、字节**均未改动**。
`sync_log.py` 按《M5-a 阶段2-R1 返修》做了**第二次限定解冻**：只新增 `claim_kind`
列及其来源判定的 SQL `WHERE`；`ClaimKind` 枚举本身定义在**冻结件** `claim.py` 里，
R1 **未**给它新增任何成员（发送被拒复用既有 `CasOutcome.SEND_DENIED_TAKEOVER`）。
（在此之前本文件 import 的是 `mock_adapter.MockTransportError` —— 生产模块依赖
mock 模块的分层倒挂；方案 B 获批后改指 `errors.py`，那处倒挂已消除。）

本段的**新错误码**仍另立 `Stage2Code` 枚举：传输层异常搬去 `errors.py` 只解决
"`possibly_delivered` 判据无家可归"，编排自己的处置码不属于错误分类，不并进去。

编排顺序（§5.2 状态图，顺序本身是契约）
--------------------------------------
```
P0 前置校验：映射 / 目标身份 / 运行选择 / L1 操作键层 / 确认门禁 / 候选门禁（§6.4 L2）
   └ 失败 ⇒ NOT_SENT 或 BLOCKED_*（**未认领、未发送**，可安全重试）
P1 认领（本地事务内唯一约束，§5.2 ①）
P1.5 发送前再查 current（§10.2 发送前 ⇒ 阻断）
P2 发送许可 mark_sent（**唯一授权点**，§5.7 第 2 条）
P2.5 外部写调用（**只在 SENT 已提交之后**）
P3 回读校验 / 对账（§6.3）
P4 结果持久化（CAS；失败 ⇒ **不返回成功** + db_state_unconfirmed）
```

五条写死的边界
--------------
1. **接管者只落 `UNRESOLVED`**：接管到的 `CLAIMED` 即使对账"找到内容相同的行"，
   也**不得**落 `CONFIRMED_WRITTEN`（复核方 R3 轮裁定：目标里存在相同内容
   **不足以证明**它是本操作写入的）。真正已写入的恢复形态从 `SENT` /
   `SENT_RESULT_UNKNOWN` 起步。**本段不开放 `CLAIMED → CONFIRMED_WRITTEN`**。
2. **重放不新建操作**：`replay()` 未命中 ⇒ `REPLAY_REFUSED`，**没有**"顺手认领"分支，
   也不发任何外部请求（§8.2 硬约束 1）。
3. **结果持久化失败 ⇒ 不返回成功**：报告 `db_state_unconfirmed=True`，
   状态取**最后一次成功提交**的态（`CLAIMED` / `SENT`），**不声称** `UNKNOWN`（§5.9 B3）。
4. **`RUN_POINTER_CHANGED` 是附加诊断**：发送后 current 变了**不得**报成 `NOT_SENT`
   （§10.2）；发送前变了则阻断且未发送。
5. **不接阶段 3**：本文件**不做** token 生命周期、限流、退避重试。
   发送阶段的"可重试"形态只给到 `SENT_RESULT_UNKNOWN` + 诊断码，**不自动重试**。
6. **重入发送必须出示当前 `claim_token`，且持有者必须是原持有者**
   （`replay()` 的 `claim_token` 参数 + 库里 `claim_kind` 列）：
   改前认领行里**没有**"当前持有者是原持有者还是接管者"这一列（`sync_log.py` 当时
   是阶段 1 冻结件），所以单看一行**无法**判定调用方有没有发送资格。
   本段实测过只按"租约是否有效"判发送的情形：A 认领 → 租约过期 → B 接管 →
   **任何**调用方随后 `replay()` 都能拿行里 B 的 token 走 `CLAIMED → SENT`
   并真的发出外部写调用 —— "接管者不得发送"就是这样被绕过的。
   故凭证显式化：拿不出当前 token 的重入一律**不发送**。
   R1 返修进一步把**来源落到库里**：`claim()` 写 `original`、`takeover()` 写
   `takeover`，`mark_sent` 的 CAS `WHERE` 加**正向等值** `claim_kind == 'original'`
   ⇒ 进程内伪造一个 `ClaimHandle` 也绕不过（硬依据是 SQL，不是进程内对象）；
   `claim_kind` 为 `NULL` / 集合外脏值一律**不给发送许可**（fail-closed，
   绝不"默认按原持有者"放行）。进程内的 `handle.kind` 检查**保留但不再是唯一依据**。
   （本模块**不宣称**、也**不能保证**外部并发安全；本地 CAS 只拦本地状态更新，
   拦不住已发出的外部请求，§5.8。）

`write_calls` / `target_rows` 的来源
------------------------------------
报告里的这两个计数取自注入的 `TargetProbe`（测试中就是那个**状态落盘**的 mock）。
阶段 1 只能给"发送许可未授予"的等价形态；**本段起它们是真实的调用计数**。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.adapters.wps.claim import (
    CasOutcome,
    ClaimHandle,
    ClaimKind,
    ClaimRequest,
    transition_is_allowed,
)
from src.adapters.wps.errors import (
    ErrorCode,
    WpsCapabilityUnverified,
    WpsSyncError,
    WpsTransportError,
)
from src.adapters.wps.idempotency import (
    OperationKeyInputs,
    assert_payload_digest_matches,
    build_duplicate_candidate_key,
    build_operation_key,
    build_payload_digest,
    build_payload_snapshot,
    restore_written_values,
)
from src.adapters.wps.ports import SheetAdapter, WriteReceipt
from src.adapters.wps.ports import SyncStatus as _SyncStatus  # 语义别名，见文件末尾
from src.adapters.wps.sync_log import WpsSyncOperation, WpsSyncOperationRepository
from src.application.wps_confirmation_context import ConfirmationSubject
from src.application.wps_confirmation_gate import (
    ConfirmationGate,
    DeniedConfirmationGate,
    GateQuery,
)
from src.application.wps_confirmation_record import (
    CandidateBinding,
    ConfirmationDomain,
    VerificationResult,
)

SyncStatus = _SyncStatus


class Stage2Code(StrEnum):
    """本段新增的错误码。

    **为什么不写进 `errors.py`**：那是阶段 1 冻结的十二件之一，本段不得改动。
    """

    RUN_NO_CURRENT = "RUN_NO_CURRENT"
    RUN_MULTIPLE_CURRENT = "RUN_MULTIPLE_CURRENT"
    RUN_BLOCKED = "RUN_BLOCKED"
    RUN_EMPTY = "RUN_EMPTY"
    RUN_POINTER_CHANGED = "RUN_POINTER_CHANGED"
    CLAIM_WRITE_FAILED = "CLAIM_WRITE_FAILED"
    SEND_PERMISSION_DENIED = "SEND_PERMISSION_DENIED"
    CANDIDATE_FIELDS_MISSING = "CANDIDATE_FIELDS_MISSING"
    CANDIDATE_CHECK_FAILED = "CANDIDATE_CHECK_FAILED"
    DB_PERSIST_FAILED = "DB_PERSIST_FAILED"
    HOLDER_NOT_PROVEN = "HOLDER_NOT_PROVEN"
    NOT_DELIVERED_EVIDENCE = "NOT_DELIVERED_EVIDENCE"
    POSSIBLY_DELIVERED = "POSSIBLY_DELIVERED"
    TAKEOVER_RECONCILE_ONLY = "TAKEOVER_RECONCILE_ONLY"
    NO_STABLE_ROW_KEY = "NO_STABLE_ROW_KEY"


# P1-1 返修：**来源不可核实**时的诊断标记。
#
# 为什么是**字符串常量**而不是枚举成员：`Stage2Code` 在本文件（可以加成员），但
# 加成员会改变对外可见的取值集合；而本标记只在 `diagnostics`（自由文本元组）里出现，
# 用常量即可定位，不必动枚举。`ErrorCode` 更不能动（阶段 1 冻结件）。
CLAIM_KIND_UNVERIFIABLE = "CLAIM_KIND_UNVERIFIABLE"

# 终态（§5.2 表）：命中这些态的恢复一律"不重试、转人工"。
TERMINAL_STATUSES: frozenset[SyncStatus] = frozenset(
    {
        SyncStatus.CONFIRMED_WRITTEN,
        SyncStatus.VERIFY_FAILED,
        SyncStatus.UNRESOLVED,
        SyncStatus.PAYLOAD_CONFLICT,
    }
)


@dataclass(frozen=True)
class RunPointer:
    """判定运行指针（§10）。

    **M5-a 不复制判定逻辑、不重新做版本选择**（§10 第 4 条）：这里只消费
    "哪些运行被标了 current" 这一事实，由**注入**的 `RunPointerSource` 提供，
    本模块不 import 任何判定/版本选择符号（`C8-7` / `C8-10` 静态断言）。
    """

    judgment_run_id: str
    input_digest: str
    status: str
    record_count: int
    is_current: bool


class RunPointerSource(Protocol):
    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        """返回该批次**全部**被标 current 的运行（0 条 / 多条都要如实返回）。"""


class TargetProbe(Protocol):
    """外部写调用计数与目标行数的取数口。

    阶段 1 没有编排与 mock，"外部写调用 0"只能是**等价形态**；本段起它们是**真实计数**。
    """

    def write_call_count(self) -> int:
        """已发出的**外部写调用**次数（含失败的尝试）。"""

    def row_count(self) -> int:
        """目标表当前的行数。"""


@dataclass(frozen=True)
class CandidateSpec:
    """业务重复候选检测需要的两个列（**显式注入**，§13 D8：不内置业务列名）。"""

    batch_column: str
    package_column: str


@dataclass(frozen=True)
class SyncRequest:
    """入口 A（新同步）的请求体。"""

    batch_id: str
    platform: str
    principal_id: str
    file_id: str | None
    file_token: str | None
    sheet_id: str
    record_key: str
    op_kind: str
    operation_discriminator: str
    values: Mapping[str, str]
    mapping_version: str
    candidate: CandidateSpec
    human_confirmed: bool = False
    confirmation_ref: str = ""
    requires_human_confirmation: bool = False


@dataclass(frozen=True)
class SyncReport:
    """失败报告体（§9）。

    **硬约束**：只返回"成功/失败"布尔值视为不合格 ⇒ 这里给的是**状态 + 错误码 +
    `operation_key` + `db_state_unconfirmed` + 计数**，且**不含**任何"可重试"标记
    （`C7-5`：该标记会诱导调用方在"可能已生效"的形态上盲目重试）。
    """

    status: SyncStatus
    operation_key: str
    error_code: str
    db_state_unconfirmed: bool
    write_calls: int
    target_rows: int
    judgment_run_id: str
    receipt: WriteReceipt | None
    diagnostics: tuple[str, ...]


def _default_token() -> str:
    return uuid.uuid4().hex


class WpsSyncService:
    """编排：认领 → 发送 → 回读/对账 → 持久化 → 报告。"""

    def __init__(
        self,
        *,
        session: Session,
        adapter: SheetAdapter,
        run_pointer: RunPointerSource,
        probe: TargetProbe,
        clock: Callable[[], datetime],
        lease_seconds: int = 30,
        token_factory: Callable[[], str] = _default_token,
        repository: WpsSyncOperationRepository | None = None,
        reconcile_key_column: str | None = None,
        confirmation_gate: ConfirmationGate | None = None,
    ) -> None:
        self._session = session
        self._adapter = adapter
        self._run_pointer = run_pointer
        self._probe = probe
        self._clock = clock
        self._confirmation_gate = (
            confirmation_gate if confirmation_gate is not None else DeniedConfirmationGate()
        )
        self._lease_seconds = lease_seconds
        self._token = token_factory
        self._repo = repository or WpsSyncOperationRepository(session)
        # §4.4 第 2 条：**模拟键列**由夹具显式注入，用来验证对账算法本身；
        # 真实目标表是否具备可核实的稳定定位能力属 §13 D8 / D1，**不在本段内置**。
        # 注入 `None` ⇒ 该后端没有可核实的稳定定位键 ⇒ 对账一律 `UNRESOLVED`（§6.3）。
        self._reconcile_key_column = reconcile_key_column

    # ------------------------------------------------------------ 入口 A

    def new_sync(self, request: SyncRequest) -> SyncReport:
        request = replace(request, values=dict(request.values))
        now = self._clock()
        if not request.values:
            return self._report(
                SyncStatus.NOT_SENT, "", ErrorCode.MAPPING_MISSING.value, now, run_id=""
            )
        file_ref = request.file_id or request.file_token
        if not file_ref or not request.sheet_id or not request.principal_id:
            return self._report(
                SyncStatus.NOT_SENT,
                "",
                ErrorCode.TARGET_IDENTITY_INCOMPLETE.value,
                now,
                run_id="",
            )

        # ---- P0 运行选择（§10 第 1 条：四种拒绝情形，不取"最新/第一条"兜底）
        current = [
            run for run in self._run_pointer.current_runs(request.batch_id) if run.is_current
        ]
        if not current:
            return self._report(
                SyncStatus.NOT_SENT, "", Stage2Code.RUN_NO_CURRENT.value, now, run_id=""
            )
        if len(current) > 1:
            return self._report(
                SyncStatus.NOT_SENT, "", Stage2Code.RUN_MULTIPLE_CURRENT.value, now, run_id=""
            )
        run = current[0]
        if run.status == "blocked":
            return self._report(
                SyncStatus.NOT_SENT,
                "",
                Stage2Code.RUN_BLOCKED.value,
                now,
                run_id=run.judgment_run_id,
            )
        if run.record_count == 0:
            return self._report(
                SyncStatus.NOT_SENT, "", Stage2Code.RUN_EMPTY.value, now, run_id=run.judgment_run_id
            )

        # ---- 载荷与操作身份（§5.1：摘要由权威编码复算，不信任调用方）
        snapshot = build_payload_snapshot(dict(request.values))
        digest = build_payload_digest(snapshot.encode("utf-8"), request.mapping_version)
        operation_key = build_operation_key(
            OperationKeyInputs(
                platform=request.platform,
                principal_id=request.principal_id,
                file_ref=str(file_ref),
                sheet_id=request.sheet_id,
                judgment_run_id=run.judgment_run_id,
                record_key=request.record_key,
                op_kind=request.op_kind,
                operation_discriminator=request.operation_discriminator,
            )
        )

        # ---- §6.4 **两层判断的顺序**：L1 操作键层**先于** L2 业务候选层
        # 真值表第一行"同键同载荷 ⇒ 返回原回执（不写）"必须优先于候选门禁，
        # 否则"同一操作重复提交"会被 L2 误判成"疑似重复 ⇒ 转人工"，
        # 而它**恰恰**是已完成的操作（`C3-1`）。
        existing = self._load_row(operation_key)
        if existing is not None:
            try:
                assert_payload_digest_matches(
                    payload_snapshot=str(existing.payload_snapshot),
                    mapping_version=str(existing.mapping_version),
                    payload_digest=str(existing.payload_digest),
                )
            except WpsSyncError as exc:
                # 既有行自己不自洽：可能是存储层损坏，也可能是被越权改写过。
                # 快照**形状**坏掉时抛的是 `WpsPayloadInvalid`（不是 `WpsPayloadConflict`），
                # 只 catch 后者会让"损坏的既有行"变成未捕获异常（`C6-5` 的运行时形态）。
                return self._report(
                    SyncStatus.PAYLOAD_CONFLICT,
                    operation_key,
                    exc.code.value,
                    now,
                    run_id=run.judgment_run_id,
                    diagnostics=(ErrorCode.DIGEST_SNAPSHOT_MISMATCH.value,),
                )
            if str(existing.payload_digest) == digest:
                # L1 命中：终态返回原回执（**不写**）；非终态 ⇒ 既不判成功也不再发送。
                status = SyncStatus(existing.status)
                terminal = status in TERMINAL_STATUSES
                return self._report(
                    status if terminal else SyncStatus.CONFLICTED_IN_FLIGHT,
                    operation_key,
                    status.value,
                    now,
                    run_id=run.judgment_run_id,
                    # 非终态**没有**回执可给：那一行的外部写还没被确认（`C3-8`）。
                    receipt=self._receipt_from_row(operation_key) if terminal else None,
                )
            return self._report(
                SyncStatus.PAYLOAD_CONFLICT,
                operation_key,
                SyncStatus.PAYLOAD_CONFLICT.value,
                now,
                run_id=run.judgment_run_id,
            )

        # L1 precedes confirmation. Each domain owns its query and verified ref.
        confirmations: dict[ConfirmationDomain, tuple[GateQuery, str]] = {}
        subject = ConfirmationSubject(
            platform=request.platform,
            principal_id=request.principal_id,
            batch_id=request.batch_id,
            file_ref=str(file_ref),
            sheet_id=request.sheet_id,
            judgment_run_id=run.judgment_run_id,
            input_digest=run.input_digest,
            record_key=request.record_key,
            op_kind=request.op_kind,
            operation_discriminator=request.operation_discriminator,
            mapping_version=request.mapping_version,
            payload_digest=digest,
        )
        if request.requires_human_confirmation:
            query = GateQuery(subject, ConfirmationDomain.MODEL_RISK, None, run.input_digest)
            result = self._check_confirmation(query, self._clock())
            if not result.satisfied:
                return self._report(
                    SyncStatus.BLOCKED_NOT_CONFIRMED,
                    operation_key,
                    SyncStatus.BLOCKED_NOT_CONFIRMED.value,
                    now,
                    run_id=run.judgment_run_id,
                    diagnostics=("CONFIRMATION_REQUIRED", self._confirmation_reason(result)),
                )
            confirmations[query.domain] = (query, result.confirmation_ref)

        # L2 reads candidates; a model-risk confirmation cannot authorize a duplicate.
        blocked = self._candidate_gate(request, str(file_ref), subject, confirmations)
        if blocked is not None:
            return self._report(
                blocked[0], operation_key, blocked[1], now, run_id=run.judgment_run_id
            )
        # One legacy log column is not a complete audit of both domains.
        logged_ref = next((ref for _, ref in confirmations.values()), "")

        # ---- P1 认领
        claim_request = ClaimRequest(
            platform=request.platform,
            principal_id=request.principal_id,
            file_id=request.file_id,
            file_token=request.file_token,
            sheet_id=request.sheet_id,
            judgment_run_id=run.judgment_run_id,
            record_key=request.record_key,
            op_kind=request.op_kind,
            operation_discriminator=request.operation_discriminator,
            payload_snapshot=snapshot,
            mapping_version=request.mapping_version,
            payload_digest=digest,
            human_confirmed=bool(confirmations),
            confirmation_ref=logged_ref,
        )
        try:
            claimed = self._repo.claim(
                claim_request,
                operation_key=operation_key,
                claim_token=self._token(),
                now=now,
                lease_seconds=self._lease_seconds,
            )
        except (WpsSyncError, SQLAlchemyError):
            # §5.4 P1：认领写入失败 ⇒ **未认领**，可安全重试。
            # `SQLAlchemyError` 是"DB 完全不可写"的真实形态（磁盘 I/O / 连接断开），
            # 只 catch `WpsSyncError` 会让 `C3-22` 的注入形态失真。
            # P1-3 #7：`rollback()` 与其余六处收口同一口径 —— 真实 `execute` 失败后
            # 不显式结束事务，后续 SELECT 会抛 `PendingRollbackError`。
            self._session.rollback()
            return self._report(
                SyncStatus.NOT_SENT,
                operation_key,
                Stage2Code.CLAIM_WRITE_FAILED.value,
                now,
                run_id=run.judgment_run_id,
                db_unconfirmed=True,
            )
        if claimed.status is not SyncStatus.CLAIMED or claimed.handle is None:
            # 命中既有行（§5.3）：终态返回原回执；其余 CONFLICTED_IN_FLIGHT / 冲突。
            return self._report(
                claimed.status,
                operation_key,
                claimed.status.value,
                now,
                run_id=run.judgment_run_id,
                receipt=self._receipt_from_row(operation_key),
            )

        # ---- P1.5 发送前再查 current（§10.2：阻断，未发送）
        pointer_failure = None
        try:
            if self._run_pointer_changed(request.batch_id, run.judgment_run_id):
                pointer_failure = Stage2Code.RUN_POINTER_CHANGED.value
        except Exception:
            self._session.rollback()
            pointer_failure = "RUN_POINTER_CHECK_FAILED"
        if pointer_failure is not None:
            return self._report(
                SyncStatus.NOT_SENT,
                operation_key,
                pointer_failure,
                now,
                run_id=run.judgment_run_id,
                diagnostics=(pointer_failure, "CLAIM_LEFT_CLAIMED"),
            )

        confirmation_failure = self._recheck_confirmations(confirmations)
        if confirmation_failure is not None:
            return self._report(
                SyncStatus.NOT_SENT,
                operation_key,
                SyncStatus.BLOCKED_NOT_CONFIRMED.value,
                now,
                run_id=run.judgment_run_id,
                diagnostics=("CONFIRMATION_REQUIRED", "CLAIM_LEFT_CLAIMED", confirmation_failure),
            )

        # ---- P2 发送许可（唯一授权点）
        handle = claimed.handle
        try:
            # P1-2：发送许可**不得**用入口时刻 —— 前置查询（P0/P1.5）可能已经把真实
            # 时间推过了租约。租约敏感 CAS 一律在**执行点**重新取时间。
            outcome = self._repo.mark_sent(handle, now=self._clock())
        except (WpsSyncError, SQLAlchemyError) as exc:
            # 与 P1 同一口径：`SQLAlchemyError` 是"DB 完全不可写"的真实形态。
            # 磁盘保留的是**最后一次成功提交**的 `CLAIMED`，**不声称** `SENT_RESULT_UNKNOWN`
            # （§5.9 B3 / `C3-22`）；也**没有**发出任何外部调用。
            self._session.rollback()
            return self._report(
                SyncStatus.CLAIMED,
                operation_key,
                f"{Stage2Code.SEND_PERMISSION_DENIED.value}:{Stage2Code.DB_PERSIST_FAILED.value}",
                now,
                run_id=run.judgment_run_id,
                db_unconfirmed=True,
                diagnostics=(
                    Stage2Code.SEND_PERMISSION_DENIED.value,
                    Stage2Code.DB_PERSIST_FAILED.value,
                    self._failure_code_of(exc),
                ),
            )
        if outcome is not CasOutcome.APPLIED:
            return self._report(
                SyncStatus.CONFLICTED_IN_FLIGHT,
                operation_key,
                f"{Stage2Code.SEND_PERMISSION_DENIED.value}:{outcome.value}",
                now,
                run_id=run.judgment_run_id,
                diagnostics=(Stage2Code.SEND_PERMISSION_DENIED.value, outcome.value),
            )

        # ---- P2.5 外部写调用（**SENT 已提交之后**才允许）
        row_values = [request.values[column] for column in sorted(request.values)]
        try:
            receipt = self._adapter.append_rows(str(file_ref), request.sheet_id, [row_values])
        except WpsTransportError as exc:
            code = (
                Stage2Code.POSSIBLY_DELIVERED.value
                if exc.possibly_delivered
                else Stage2Code.NOT_DELIVERED_EVIDENCE.value
            )
            # P1-2: failure persistence uses the execution-time clock.
            return self._after_send_failure(
                operation_key=operation_key,
                token=handle.claim_token,
                run_id=run.judgment_run_id,
                error_code=code,
                # 细分传输码在 `transport_code` 上（基类 `code` 一律是 `SERVER_ERROR`）。
                diagnostics=(exc.transport_code.value, exc.evidence),
            )
        except WpsCapabilityUnverified as exc:
            # 能力未核实 ⇒ 什么都没写成；按 §3.2 第 3 条与 §4.4 给 UNRESOLVED。
            return self._after_send_failure(
                operation_key=operation_key,
                token=handle.claim_token,
                run_id=run.judgment_run_id,
                error_code=exc.code.value,
                diagnostics=(exc.code.value, exc.detail),
                forced_status=SyncStatus.UNRESOLVED,
            )
        except WpsSyncError as exc:
            return self._after_send_failure(
                operation_key=operation_key,
                token=handle.claim_token,
                run_id=run.judgment_run_id,
                error_code=exc.code.value,
                diagnostics=(exc.code.value, exc.detail),
            )

        # ---- P3 回读校验（§6 第 3 条 read-after-write）
        verified = self._verify(
            file_ref=str(file_ref),
            sheet_id=request.sheet_id,
            columns=tuple(sorted(request.values)),
            locator=receipt.target_locator or "index:0",
            expected=request.values,
        )

        # ---- P3.5 发送后再查 current（§10.2：只加诊断，**不得**报 NOT_SENT）
        diagnostics: list[str] = []
        try:
            if self._run_pointer_changed(request.batch_id, run.judgment_run_id):
                diagnostics.append(Stage2Code.RUN_POINTER_CHANGED.value)
        except Exception:
            # SENT was committed before the adapter call. Clear the failed read transaction.
            self._session.rollback()
            diagnostics.append("RUN_POINTER_CHECK_FAILED_AFTER_SEND")

        # External write already happened: preserve verified state and receipt.
        try:
            confirmation_failure = self._recheck_confirmations(confirmations)
            if confirmation_failure is not None:
                diagnostics.extend(("CONFIRMATION_CHANGED_AFTER_SEND", confirmation_failure))
        except Exception:
            diagnostics.append("CONFIRMATION_CHECK_FAILED_AFTER_SEND")

        # P1-2：`now` **不**往下传 —— 结果保存是租约敏感 CAS，内部在执行点取时间。
        return self._persist_result(
            operation_key=operation_key,
            token=handle.claim_token,
            run_id=run.judgment_run_id,
            target_status=verified,
            receipt=receipt,
            diagnostics=tuple(diagnostics),
        )

    # ------------------------------------------------------------ 入口 B

    def replay(self, operation_key: str, claim_token: str | None = None) -> SyncReport:
        """重放 / 历史恢复（§8.2 入口 B）。

        **未命中 ⇒ `REPLAY_REFUSED`**，不新建操作、不发外部请求（硬约束 1）。
        **不重新选择 current**（§8.3 / `C8-9`）：只用已绑定的 run 与原载荷对账。

        `claim_token`：调用方**持有的**当前认领凭证。重入发送（W2 第 ① 路）
        **必须**出示它，理由见模块 docstring 边界第 6 条 ——
        拿不出凭证的重入一律**不发送**：租约过期走接管（只落 `UNRESOLVED`），
        租约仍在别人手里则报 `CONFLICTED_IN_FLIGHT`。
        """
        now = self._clock()
        row = self._load_row(operation_key)
        if row is None:
            return self._report(
                SyncStatus.REPLAY_REFUSED,
                operation_key,
                SyncStatus.REPLAY_REFUSED.value,
                now,
                run_id="",
            )
        try:
            assert_payload_digest_matches(
                payload_snapshot=row.payload_snapshot,
                mapping_version=row.mapping_version,
                payload_digest=row.payload_digest,
            )
        except WpsSyncError as exc:
            # 快照损坏 / 摘要不自洽 ⇒ **拒绝重放**，不猜、不抛（§8.2 硬约束 2）。
            return self._report(
                SyncStatus.REPLAY_REFUSED,
                operation_key,
                SyncStatus.REPLAY_REFUSED.value,
                now,
                run_id=str(row.judgment_run_id),
                diagnostics=(exc.code.value,),
            )

        status = SyncStatus(row.status)
        if status in TERMINAL_STATUSES:
            return self._report(
                status,
                operation_key,
                status.value,
                now,
                run_id=str(row.judgment_run_id),
                receipt=self._receipt_from_row(operation_key),
            )

        # ---- 非终态 ⇒ **先对账**（§5.7 第 3 条、§6.3）
        token = str(row.claim_token)
        holder_proven = claim_token is not None and claim_token == token
        # P1-1 返修：来源**从库行读**，不再硬编码 `ClaimKind.ORIGINAL`。
        # 硬编码会让"接管者 B 携自己合法取得的 token 重入"被重新识别成原持有者，
        # 从而绕过 `mark_sent` 的 X1（`sync_log.py` 里进程内那条检查也就形同虚设）。
        handle_kind = self._claim_kind_of(row)
        if handle_kind is None:
            # 来源不可核实（NULL / 集合外值）⇒ fail-closed：
            # **不给**发送许可，也**不擅自**落一个自己无权得出的结论。
            return self._report(
                SyncStatus.CONFLICTED_IN_FLIGHT,
                operation_key,
                f"{Stage2Code.SEND_PERMISSION_DENIED.value}:{Stage2Code.HOLDER_NOT_PROVEN.value}",
                now,
                run_id=str(row.judgment_run_id),
                diagnostics=(
                    Stage2Code.SEND_PERMISSION_DENIED.value,
                    Stage2Code.HOLDER_NOT_PROVEN.value,
                    CLAIM_KIND_UNVERIFIABLE,
                ),
            )
        # P1-2：`takeover` 的 CAS 条件是 `claim_expires_at <= now`，是**租约敏感**的
        # ⇒ 在**执行点**重新取时间，分支判定与 CAS 共用同一个新鲜值，
        # 避免"按旧时间决定接管、按新时间执行 CAS"的自相矛盾。
        now = self._clock()
        if row.claim_expires_at <= now:
            try:
                taken = self._repo.takeover(
                    operation_key=operation_key,
                    new_claim_token=self._token(),
                    now=now,
                    lease_seconds=self._lease_seconds,
                )
            except (WpsSyncError, SQLAlchemyError) as exc:
                # P1-3：接管这一步 DB 不可写 ⇒ 既发不了也对不了账，如实报告，不逃逸。
                self._session.rollback()
                return self._report(
                    SyncStatus.CONFLICTED_IN_FLIGHT,
                    operation_key,
                    f"{Stage2Code.SEND_PERMISSION_DENIED.value}:"
                    f"{Stage2Code.DB_PERSIST_FAILED.value}",
                    now,
                    run_id=str(row.judgment_run_id),
                    db_unconfirmed=True,
                    diagnostics=(
                        Stage2Code.SEND_PERMISSION_DENIED.value,
                        Stage2Code.DB_PERSIST_FAILED.value,
                        self._failure_code_of(exc),
                    ),
                )
            if taken.outcome is not CasOutcome.APPLIED or taken.handle is None:
                return self._report(
                    SyncStatus.CONFLICTED_IN_FLIGHT,
                    operation_key,
                    f"{Stage2Code.SEND_PERMISSION_DENIED.value}:{taken.outcome.value}",
                    now,
                    run_id=str(row.judgment_run_id),
                    diagnostics=(
                        Stage2Code.SEND_PERMISSION_DENIED.value,
                        taken.outcome.value,
                    ),
                )
            token = taken.handle.claim_token
            # 接管句柄的来源是 `takeover()` 自己刚写进库里的那一列，不是调用方声明。
            handle_kind = taken.handle.kind
        elif status is SyncStatus.CLAIMED and not holder_proven:
            # 租约仍在**别人**手里，调用方又拿不出凭证 ⇒ 既接不了管也发不了。
            # 这里如果放行，就是"任何人都能让这一行发出外部写调用"（`C3-29`）。
            return self._report(
                SyncStatus.CONFLICTED_IN_FLIGHT,
                operation_key,
                f"{Stage2Code.SEND_PERMISSION_DENIED.value}:{Stage2Code.HOLDER_NOT_PROVEN.value}",
                now,
                run_id=str(row.judgment_run_id),
                diagnostics=(
                    Stage2Code.SEND_PERMISSION_DENIED.value,
                    Stage2Code.HOLDER_NOT_PROVEN.value,
                ),
            )

        if handle_kind is ClaimKind.ORIGINAL and status is SyncStatus.CLAIMED:
            # §5.9 **W2**：磁盘仍是 `CLAIMED` ⇒ `SENT` 标记尚未提交 ⇒
            # 按已审协议，外部调用**尚未发出**。此时**原持有者**（租约未过期、
            # 持有当前 token）可经 `CLAIMED → SENT` 的 CAS 后继续发送；
            # 这是唯一被允许的重入发送路径，接管者没有这条路径（下一段）。
            # P1-2：`now` **不**往下传 —— 每个租约敏感 CAS 在自己执行点重新取时间。
            return self._resume_claim(row, token)

        reconciled = self._reconcile(row)

        if handle_kind is ClaimKind.TAKEOVER and status is SyncStatus.CLAIMED:
            # 边界 1：接管到的 `CLAIMED` **只**能落 `UNRESOLVED`。
            # 即便对账找到一条内容相同的行，也不足以证明它是**本操作**写入的
            # （复核方 R3 轮裁定）。本段**不开放** `CLAIMED → CONFIRMED_WRITTEN`。
            diagnostics = (
                Stage2Code.TAKEOVER_RECONCILE_ONLY.value,
                f"RECONCILE={reconciled.value}",
            )
            # P1-2：`now` **不**往下传 —— 恢复结论落盘是租约敏感 CAS，内部重新取时间。
            return self._persist_takeover_recovery(
                operation_key=operation_key,
                token=token,
                run_id=str(row.judgment_run_id),
                diagnostics=diagnostics,
            )

        return self._persist_result(
            operation_key=operation_key,
            token=token,
            run_id=str(row.judgment_run_id),
            target_status=reconciled,
            receipt=None,
            expected_status=status,
            diagnostics=(
                (Stage2Code.TAKEOVER_RECONCILE_ONLY.value,)
                if handle_kind is ClaimKind.TAKEOVER
                else ()
            ),
        )

    # -------------------------------------------------------------- 内部

    def _failure_code_of(self, exc: WpsSyncError | SQLAlchemyError) -> str:
        """把 `except` 捕获到的异常折成一个能写进 `diagnostics` 的定位串。

        - `WpsSyncError`（**含** `WpsTransportError`，它是其子类）⇒ `code.value`，
          与文件里既有的诊断取值同源，不另立一套命名；
        - `SQLAlchemyError` ⇒ `DB:<类名>`，**只取类名**：SQL 文本、参数、连接串
          里可能带 `operation_key` / 目标 locator / 凭据，一律不进报告（§7 脱敏）。

        **只用于诊断**，不参与任何状态判定 —— 判定一律由 CAS 的 `WHERE` 说了算。
        P1-3 补它，是因为"DB 不可写"如果只报一个笼统的 `DB_PERSIST_FAILED`，
        线上无从区分是连接断了还是语句被拒。
        """
        if isinstance(exc, WpsSyncError):
            return str(exc.code.value)
        return f"DB:{exc.__class__.__name__}"

    def _claim_kind_of(self, row: WpsSyncOperation) -> ClaimKind | None:
        """把库行里的 `claim_kind` 映射成 `ClaimKind`；**读不出 / 值不在集合内 ⇒ None**。

        P1-1 返修：跨进程重入时"当前持有者是原持有者还是接管者"**只能**由库里这一列回答
        —— 进程内 `ClaimHandle` 早已不存在（那正是旧实现硬编码 `ORIGINAL` 的原因）。
        `None` 一律按 **fail-closed** 处理：不给发送许可。绝不猜一个默认值放行 ——
        "默认按 ORIGINAL 放行"就是要修的漏洞本身。

        比较用**正向等值**：`NULL` 与集合外脏值（大写误写等）都落到 `None`。
        """
        raw = row.claim_kind
        if raw == ClaimKind.ORIGINAL.value:
            return ClaimKind.ORIGINAL
        if raw == ClaimKind.TAKEOVER.value:
            return ClaimKind.TAKEOVER
        return None

    def _check_confirmation(self, query: GateQuery, now: datetime) -> VerificationResult:
        result = self._confirmation_gate.verify(query=query, now=now)
        if not isinstance(result, VerificationResult):
            raise TypeError("confirmation gate must return VerificationResult")
        # Revalidate even objects whose fields were changed after construction.
        return VerificationResult(
            result.satisfied, result.confirmation_ref, result.code, result.detail
        )

    @staticmethod
    def _confirmation_reason(result: VerificationResult) -> str:
        if result.detail == "CONFIRMATION_LOOKUP_FAILED":
            return result.detail
        return str(result.code) if result.code is not None else "CONFIRMATION_REFERENCE_CHANGED"

    def _recheck_confirmations(
        self, confirmations: dict[ConfirmationDomain, tuple[GateQuery, str]]
    ) -> str | None:
        for query, reference in confirmations.values():
            result = self._check_confirmation(query, self._clock())
            if not result.satisfied:
                return self._confirmation_reason(result)
            if result.confirmation_ref != reference:
                return "CONFIRMATION_REFERENCE_CHANGED"
        return None

    def _candidate_gate(
        self,
        request: SyncRequest,
        file_ref: str,
        subject: ConfirmationSubject,
        confirmations: dict[ConfirmationDomain, tuple[GateQuery, str]],
    ) -> tuple[SyncStatus, str] | None:
        """§6.4 L2 业务候选层。返回 `None` ⇒ 放行；否则 `(状态, 错误码)`。

        三条硬规则：① 批号/包号抽不到 ⇒ **阻断**（不是"警告后继续写"）；
        ② 命中且无人工确认 ⇒ **转人工**；③ 确认必须带**凭证**（否则等于没确认）。
        """
        values = dict(request.values)
        batch = values.get(request.candidate.batch_column)
        package = values.get(request.candidate.package_column)
        if not batch or not package:
            return (
                SyncStatus.BLOCKED_CANDIDATE_CHECK_UNAVAILABLE,
                Stage2Code.CANDIDATE_FIELDS_MISSING.value,
            )
        try:
            rows = self._read_rows(request, file_ref, "all")
        except WpsSyncError:
            return (
                SyncStatus.BLOCKED_CANDIDATE_CHECK_UNAVAILABLE,
                Stage2Code.CANDIDATE_CHECK_FAILED.value,
            )
        # 候选比较走**权威编码**（§5.1 ②）：把"业务重复"落成 `duplicate_candidate_key`
        # 再比，不自己拼字符串。三类标识各司其职 —— 候选键只用于转人工，
        # **不得**据此得出"本次已完成"（那是 `operation_key` + `payload_digest` 的事）。
        wanted = build_duplicate_candidate_key(
            file_ref=file_ref,
            sheet_id=request.sheet_id,
            batch_value=batch,
            package_value=package,
        )
        hit = any(
            build_duplicate_candidate_key(
                file_ref=file_ref,
                sheet_id=request.sheet_id,
                batch_value=str(row.get(request.candidate.batch_column, "")),
                package_value=str(row.get(request.candidate.package_column, "")),
            )
            == wanted
            for row in rows
        )
        if not hit:
            return None
        query = GateQuery(
            subject,
            ConfirmationDomain.DUPLICATE_CANDIDATE,
            CandidateBinding(
                batch_value=batch,
                package_value=package,
                column_config=build_payload_snapshot(
                    {
                        "batch_column": request.candidate.batch_column,
                        "package_column": request.candidate.package_column,
                    }
                ),
                candidate_policy_version="wps-candidate-columns-v1",
            ),
            subject.input_digest,
        )
        result = self._check_confirmation(query, self._clock())
        if result.satisfied:
            confirmations[query.domain] = (query, result.confirmation_ref)
            return None
        return (
            SyncStatus.BLOCKED_DUPLICATE_CANDIDATE,
            ErrorCode.BLOCKED_DUPLICATE_CANDIDATE.value,
        )

    def _read_rows(
        self, request: SyncRequest, file_ref: str, locator: str
    ) -> tuple[dict[str, str], ...]:
        return self._read_rows_generic(
            file_ref=file_ref,
            sheet_id=request.sheet_id,
            columns=tuple(sorted(request.values)),
            locator=locator,
        )

    def _read_rows_generic(
        self, *, file_ref: str, sheet_id: str, columns: tuple[str, ...], locator: str
    ) -> tuple[dict[str, str], ...]:
        cells = self._adapter.find_rows(file_ref, sheet_id, locator)
        grouped: dict[int, dict[str, str]] = {}
        for cell in cells:
            if (
                type(cell.row) is not int
                or cell.row < 0
                or type(cell.col) is not int
                or not 0 <= cell.col < len(columns)
            ):
                raise WpsSyncError(ErrorCode.SERVER_ERROR, "invalid readback coordinate")
            row = grouped.setdefault(cell.row, {})
            column = columns[cell.col]
            if column in row:
                raise WpsSyncError(ErrorCode.SERVER_ERROR, "duplicate readback coordinate")
            row[column] = cell.value
        return tuple(grouped[index] for index in sorted(grouped))

    def _verify(
        self,
        *,
        file_ref: str,
        sheet_id: str,
        columns: tuple[str, ...],
        locator: str,
        expected: Mapping[str, str],
    ) -> SyncStatus:
        """写后读回比对（§6 第 3 条）。

        读不回来 ⇒ `UNRESOLVED`（**不**据"未找到"推断"没写成功"，§6.3）。
        """
        try:
            rows = self._read_rows_generic(
                file_ref=file_ref, sheet_id=sheet_id, columns=columns, locator=locator
            )
        except WpsSyncError:
            return SyncStatus.UNRESOLVED
        if len(rows) != 1:
            return SyncStatus.UNRESOLVED
        wanted = {key: str(value) for key, value in expected.items()}
        return SyncStatus.CONFIRMED_WRITTEN if rows[0] == wanted else SyncStatus.VERIFY_FAILED

    def _reconcile(self, row: WpsSyncOperation) -> SyncStatus:
        """对账（§6.3）：**只**按该后端可核实的稳定定位键定位。

        `row_key` 为空 ⇒ 该后端没有稳定定位能力（`et` / `airsheet`）⇒
        直接 `UNRESOLVED`，**不做任何推断**（§4.4、§6.3 第 1 条）。
        命中 0 行 / 多于 1 行 ⇒ `UNRESOLVED`；命中 1 行且一致 ⇒ `CONFIRMED_WRITTEN`；
        命中 1 行但不一致 ⇒ `VERIFY_FAILED`。
        """
        values = restore_written_values(str(row.payload_snapshot))
        columns = tuple(sorted(values))
        file_ref = str(row.file_id or row.file_token or "")
        locator = self._reconcile_locator(row, values)
        if locator is None:
            # 该后端没有可核实的稳定定位键 ⇒ **不做任何推断**（§4.4 / §6.3 第 1 条）。
            return SyncStatus.UNRESOLVED
        try:
            rows = self._read_rows_generic(
                file_ref=file_ref, sheet_id=str(row.sheet_id), columns=columns, locator=locator
            )
        except WpsSyncError:
            return SyncStatus.UNRESOLVED
        if len(rows) != 1:
            # 0 命中 ⇒ 可能是没写、也可能是定位键失效；>1 ⇒ 冲突。**都不自动择一**。
            return SyncStatus.UNRESOLVED
        return SyncStatus.CONFIRMED_WRITTEN if rows[0] == values else SyncStatus.VERIFY_FAILED

    def _reconcile_locator(self, row: WpsSyncOperation, values: Mapping[str, str]) -> str | None:
        """对账用的定位器：**原生稳定行键**优先，其次**显式注入的模拟键列**。

        两者都拿不到 ⇒ `None` ⇒ 调用方必须给 `UNRESOLVED`。
        """
        if row.row_key:
            return f"rowkey:{row.row_key}"
        column = self._reconcile_key_column
        if column and column in values:
            return f"key:{column}:{values[column]}"
        return None

    def _after_send_failure(
        self,
        *,
        operation_key: str,
        token: str,
        run_id: str,
        error_code: str,
        diagnostics: tuple[str, ...],
        forced_status: SyncStatus | None = None,
    ) -> SyncReport:
        """发送阶段失败（§5.4）：落 `SENT_RESULT_UNKNOWN`，**不重发**。

        **为什么不在这里就地做对账**：响应已经丢了，回执里的 `row_key` 也就没了；
        §6.3 要求按"该后端可核实的稳定定位键"定位，缺了它就地比对就是**猜**。
        所以本段只落未知、把对账交给入口 B（`replay`）在拿到模拟键列后再做 ——
        这条分工同时保证 `C7-7` 的四态各自可达（"≥1 次调用且未确认"是独立的形态）。

        落不了库 ⇒ **不返回成功**：磁盘保留 `SENT`，报告 `db_state_unconfirmed=True`，
        **不声称** `SENT_RESULT_UNKNOWN`（§5.9 B3 / `C3-22`）。

        P1-2：`now` 在**本方法内**取（执行点），不再沿用入口时刻。
        P1-3：`transition` 的 `SQLAlchemyError` **必须**收口 —— 外部调用已经发出，
        DB 异常逃逸会让调用方拿不到 `SyncReport`，也就无从得知"可能已发送"。
        """
        now = self._clock()
        try:
            unknown = self._repo.transition(
                operation_key=operation_key,
                claim_token=token,
                expected_status=SyncStatus.SENT,
                new_status=SyncStatus.SENT_RESULT_UNKNOWN,
                now=now,
                last_error_stage="P2",
                last_error_code=error_code,
            )
        except (WpsSyncError, SQLAlchemyError) as exc:
            # 外部**已可能写入** ⇒ 报"已可能发送"，**绝不**反报未发送。
            self._session.rollback()
            return self._report(
                SyncStatus.SENT,
                operation_key,
                error_code,
                now,
                run_id=run_id,
                db_unconfirmed=True,
                diagnostics=(
                    *diagnostics,
                    Stage2Code.DB_PERSIST_FAILED.value,
                    self._failure_code_of(exc),
                ),
            )
        if unknown is not CasOutcome.APPLIED:
            return self._report(
                SyncStatus.SENT,
                operation_key,
                error_code,
                now,
                run_id=run_id,
                db_unconfirmed=True,
                diagnostics=(*diagnostics, Stage2Code.DB_PERSIST_FAILED.value),
            )
        if forced_status is None:
            return self._report(
                SyncStatus.SENT_RESULT_UNKNOWN,
                operation_key,
                error_code,
                now,
                run_id=run_id,
                diagnostics=diagnostics,
            )
        return self._persist_result(
            operation_key=operation_key,
            token=token,
            run_id=run_id,
            target_status=forced_status,
            receipt=None,
            expected_status=SyncStatus.SENT_RESULT_UNKNOWN,
            diagnostics=diagnostics,
        )

    def _persist_result(
        self,
        *,
        operation_key: str,
        token: str,
        run_id: str,
        target_status: SyncStatus,
        receipt: WriteReceipt | None,
        expected_status: SyncStatus = SyncStatus.SENT,
        diagnostics: tuple[str, ...] = (),
    ) -> SyncReport:
        """结果持久化（P4）。`UNRESOLVED` 从 `SENT` 出发要**两步**（法定边如此）。

        P1-2：`now` 在**本方法内**取（执行点）—— 外部写调用可能耗时越过租约，
        不得用入口时刻把结果落为成功。
        P1-3：两步 `transition` **都**要有 `SQLAlchemyError` 收口（改前只有第二步有，
        第一步是漏网的）⇒ 外部已写入时绝不让 DB 异常逃逸。
        """
        now = self._clock()
        if expected_status is SyncStatus.SENT and target_status is SyncStatus.UNRESOLVED:
            try:
                first = self._repo.transition(
                    operation_key=operation_key,
                    claim_token=token,
                    expected_status=SyncStatus.SENT,
                    new_status=SyncStatus.SENT_RESULT_UNKNOWN,
                    now=now,
                )
            except (WpsSyncError, SQLAlchemyError) as exc:
                self._session.rollback()
                return self._report(
                    SyncStatus.SENT,
                    operation_key,
                    Stage2Code.DB_PERSIST_FAILED.value,
                    now,
                    run_id=run_id,
                    db_unconfirmed=True,
                    diagnostics=(*diagnostics, self._failure_code_of(exc)),
                )
            if first is not CasOutcome.APPLIED:
                return self._report(
                    SyncStatus.SENT,
                    operation_key,
                    Stage2Code.DB_PERSIST_FAILED.value,
                    now,
                    run_id=run_id,
                    db_unconfirmed=True,
                    diagnostics=diagnostics,
                )
            expected_status = SyncStatus.SENT_RESULT_UNKNOWN
        fields: dict[str, object] = {}
        if receipt is not None:
            fields = {
                "target_locator": receipt.target_locator,
                "row_key": receipt.row_key,
                "via": receipt.via,
                "request_hash": "",
                "response_digest": receipt.payload_digest,
            }
        try:
            outcome = self._repo.transition(
                operation_key=operation_key,
                claim_token=token,
                expected_status=expected_status,
                new_status=target_status,
                now=now,
                **fields,
            )
        except (WpsSyncError, SQLAlchemyError) as exc:
            # P1-3：已收口（改前就有），补两件事 —— ① `session.rollback()`：真实
            # `execute` 失败后不显式结束事务，后续 SELECT 会抛 `PendingRollbackError`
            # （**注意**：这是**丢弃未提交的事务**，不是撤销已提交的写入 ——
            # 已写出去的外部请求本就撤销不掉，这里也不承诺任何补偿写）；
            # ② 把可定位的失败码带进 diagnostics，别把"缺列"和"磁盘 I/O"
            # 都糊成一个 `NOT_FOUND`。
            self._session.rollback()
            return self._report(
                expected_status,
                operation_key,
                Stage2Code.DB_PERSIST_FAILED.value,
                now,
                run_id=run_id,
                db_unconfirmed=True,
                diagnostics=(*diagnostics, self._failure_code_of(exc)),
            )
        if outcome is not CasOutcome.APPLIED:
            return self._report(
                expected_status,
                operation_key,
                Stage2Code.DB_PERSIST_FAILED.value,
                now,
                run_id=run_id,
                db_unconfirmed=True,
                diagnostics=diagnostics,
            )
        return self._report(
            target_status,
            operation_key,
            target_status.value,
            now,
            run_id=run_id,
            receipt=receipt if receipt is not None else self._receipt_from_row(operation_key),
            diagnostics=diagnostics,
        )

    def _persist_takeover_recovery(
        self,
        *,
        operation_key: str,
        token: str,
        run_id: str,
        diagnostics: tuple[str, ...],
    ) -> SyncReport:
        """接管者的恢复结论：只有 `CLAIMED → UNRESOLVED` 这一条边（R2 返修定稿）。

        P1-2：`now` 在**本方法内**取（执行点）。
        P1-3：`record_takeover_recovery` 的 `SQLAlchemyError` **必须**收口 ——
        接管者本就不得发送，真实计数是 0/0，报告取 `CLAIMED` + `db_state_unconfirmed=True`。
        """
        now = self._clock()
        handle = ClaimHandle(
            operation_key=operation_key,
            claim_token=token,
            kind=ClaimKind.TAKEOVER,
            claim_expires_at=now,
        )
        try:
            outcome = self._repo.record_takeover_recovery(
                handle,
                expected_status=SyncStatus.CLAIMED,
                new_status=SyncStatus.UNRESOLVED,
                now=now,
            )
        except (WpsSyncError, SQLAlchemyError) as exc:
            self._session.rollback()
            return self._report(
                SyncStatus.CLAIMED,
                operation_key,
                Stage2Code.DB_PERSIST_FAILED.value,
                now,
                run_id=run_id,
                db_unconfirmed=True,
                diagnostics=(*diagnostics, self._failure_code_of(exc)),
            )
        if outcome is not CasOutcome.APPLIED:
            return self._report(
                SyncStatus.CLAIMED,
                operation_key,
                Stage2Code.DB_PERSIST_FAILED.value,
                now,
                run_id=run_id,
                db_unconfirmed=True,
                diagnostics=diagnostics,
            )
        return self._report(
            SyncStatus.UNRESOLVED,
            operation_key,
            SyncStatus.UNRESOLVED.value,
            now,
            run_id=run_id,
            diagnostics=diagnostics,
        )

    def _resume_claim(self, row: WpsSyncOperation, token: str) -> SyncReport:
        """W2 重入发送（**仅**已出示当前 `claim_token` 的持有者，§5.9 W2 / §5.7 第 2 条）。

        顺序与 `new_sync` 的 P2 之后完全一致：`mark_sent` 的 CAS 成功 ⇒ 才发外部调用。
        CAS 失败 ⇒ **不发**（`C3-29` 的发送前门禁）。

        进入本方法的前置条件（`replay()` 已判定）：调用方出示的 `claim_token`
        与行上当前的 token **逐字节相同**且租约未过期。接管句柄到不了这里 ——
        它没有原持有者的凭证，而 `mark_sent` 也只认 `ORIGINAL`（X1）。

        P1-1 返修：本方法**再**按库里的来源兜一道 —— 即便上层判定被改错，
        只要库里不是 `ORIGINAL` 就**不发**（纵深防御第四层；硬依据仍在 SQL）。
        P1-2：`now` 在**本方法内**取（执行点），不再沿用入口时刻。
        P1-3：`mark_sent` 的异常收口 —— 这一步在外部调用**之前**，
        所以可以如实报"未发送"（`CLAIMED`）。
        """
        run_id = str(row.judgment_run_id)
        if self._claim_kind_of(row) is not ClaimKind.ORIGINAL:
            return self._report(
                SyncStatus.CONFLICTED_IN_FLIGHT,
                str(row.operation_key),
                f"{Stage2Code.SEND_PERMISSION_DENIED.value}:"
                f"{Stage2Code.TAKEOVER_RECONCILE_ONLY.value}",
                self._clock(),
                run_id=run_id,
                diagnostics=(
                    Stage2Code.SEND_PERMISSION_DENIED.value,
                    Stage2Code.TAKEOVER_RECONCILE_ONLY.value,
                    CLAIM_KIND_UNVERIFIABLE,
                ),
            )
        handle = ClaimHandle(
            operation_key=str(row.operation_key),
            claim_token=token,
            kind=ClaimKind.ORIGINAL,
            claim_expires_at=row.claim_expires_at,
        )
        now = self._clock()
        try:
            outcome = self._repo.mark_sent(handle, now=now)
        except (WpsSyncError, SQLAlchemyError) as exc:
            self._session.rollback()
            return self._report(
                SyncStatus.CLAIMED,
                str(row.operation_key),
                f"{Stage2Code.SEND_PERMISSION_DENIED.value}:{Stage2Code.DB_PERSIST_FAILED.value}",
                now,
                run_id=run_id,
                db_unconfirmed=True,
                diagnostics=(
                    Stage2Code.SEND_PERMISSION_DENIED.value,
                    Stage2Code.DB_PERSIST_FAILED.value,
                    self._failure_code_of(exc),
                ),
            )
        if outcome is not CasOutcome.APPLIED:
            return self._report(
                SyncStatus.CONFLICTED_IN_FLIGHT,
                str(row.operation_key),
                f"{Stage2Code.SEND_PERMISSION_DENIED.value}:{outcome.value}",
                now,
                run_id=run_id,
                diagnostics=(Stage2Code.SEND_PERMISSION_DENIED.value, outcome.value),
            )
        values = restore_written_values(str(row.payload_snapshot))
        columns = tuple(sorted(values))
        file_ref = str(row.file_id or row.file_token or "")
        try:
            receipt = self._adapter.append_rows(
                file_ref, str(row.sheet_id), [[values[column] for column in columns]]
            )
        except WpsTransportError as exc:
            code = (
                Stage2Code.POSSIBLY_DELIVERED.value
                if exc.possibly_delivered
                else Stage2Code.NOT_DELIVERED_EVIDENCE.value
            )
            return self._after_send_failure(
                operation_key=str(row.operation_key),
                token=token,
                run_id=run_id,
                error_code=code,
                diagnostics=(exc.transport_code.value, exc.evidence),
            )
        except WpsSyncError as exc:
            return self._after_send_failure(
                operation_key=str(row.operation_key),
                token=token,
                run_id=run_id,
                error_code=exc.code.value,
                diagnostics=(exc.code.value, exc.detail),
            )
        verified = self._verify(
            file_ref=file_ref,
            sheet_id=str(row.sheet_id),
            columns=columns,
            locator=receipt.target_locator or "index:0",
            expected=values,
        )
        return self._persist_result(
            operation_key=str(row.operation_key),
            token=token,
            run_id=run_id,
            target_status=verified,
            receipt=receipt,
        )

    def _run_pointer_changed(self, batch_id: str, bound_run_id: str) -> bool:
        """已绑定的 run 是否不再唯一 current，或已变为业务不可写态。

        P1.5 命中时阻断发送并保留 CLAIMED；P3.5 命中时只增加诊断，
        不得把已发送结果改报为 NOT_SENT。这里只复核本次读取，不构成原子围栏。
        """
        current = [run for run in self._run_pointer.current_runs(batch_id) if run.is_current]
        if len(current) != 1:
            return True
        selected = current[0]
        return (
            selected.judgment_run_id != bound_run_id
            or selected.status == "blocked"
            or selected.record_count == 0
        )

    def _load_row(self, operation_key: str) -> WpsSyncOperation | None:
        statement = select(WpsSyncOperation).where(WpsSyncOperation.operation_key == operation_key)
        return self._session.scalar(statement)

    def _receipt_from_row(self, operation_key: str) -> WriteReceipt | None:
        row = self._load_row(operation_key)
        if row is None:
            return None
        values = restore_written_values(str(row.payload_snapshot))
        return WriteReceipt(
            via=str(row.via or ""),
            sheet_id=str(row.sheet_id),
            target_locator=str(row.target_locator or ""),
            written_values=tuple(values[key] for key in sorted(values)),
            payload_digest=str(row.payload_digest),
            row_key=row.row_key,
        )

    def _report(
        self,
        status: SyncStatus,
        operation_key: str,
        error_code: str,
        now: datetime,
        *,
        run_id: str,
        db_unconfirmed: bool = False,
        receipt: WriteReceipt | None = None,
        diagnostics: tuple[str, ...] = (),
    ) -> SyncReport:
        del now  # 时钟只用于 CAS；报告体不重复携带时间戳，避免与 DB 里的不一致。
        return SyncReport(
            status=status,
            operation_key=operation_key,
            error_code=error_code,
            db_state_unconfirmed=db_unconfirmed,
            write_calls=self._probe.write_call_count(),
            target_rows=self._probe.row_count(),
            judgment_run_id=run_id,
            receipt=receipt,
            diagnostics=diagnostics,
        )


__all__ = [
    "CandidateSpec",
    "RunPointer",
    "RunPointerSource",
    "Stage2Code",
    "SyncReport",
    "SyncRequest",
    "SyncStatus",
    "TargetProbe",
    "TERMINAL_STATUSES",
    "WpsSyncService",
    "transition_is_allowed",
]
