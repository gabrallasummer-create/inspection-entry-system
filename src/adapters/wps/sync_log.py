"""M5-a 同步记录：模型（**独立 MetaData**）+ 仓储（认领唯一约束 / CAS）（范围 §8、§11.4、§11.6）。

两件必须写清楚的事
------------------

**① 为什么是独立 MetaData**（§11.6 / D-16）
本范围**采用**独立 MetaData 做元数据隔离，使 `wps_sync_operation` **不**出现在
共享迁移元数据 `Base.metadata.tables` 里。
**不宣称**这是唯一可行形态；也**不宣称**它天然防止误建生产表 ——
"不自动建生产表"由 G2（临时库路径）/ G3（`create_all` 只建本表）/ G5（无默认 DSN、
显式注入）三项守卫共同保证，不是独立 MetaData 的副产品。

**② CAS 条件逐条分开写**（§5.7 第 4 条；用户本轮点名）
每种迁移各有自己的 WHERE，**不是**一套通用条件：

* `mark_sent` **发送许可**（唯一授权点）
  `operation_key` + `claim_token` + `status='CLAIMED'` + `claim_expires_at > now`
  + `claim_kind == ClaimKind.ORIGINAL.value`（P1-1 返修：**来源**并列进同一条 SQL）
* `transition` **持有者状态迁移**
  `operation_key` + `claim_token` + `status=:expected` + `claim_expires_at > now`
  —— 并在这三个条件**之前**先过 §5.2 法定迁移表与可写列白名单（P1-1 返修）
* `takeover` **超时接管**
  `operation_key` + `status ∈ {CLAIMED, SENT, SENT_RESULT_UNKNOWN}`
  + `claim_expires_at <= now`
* `record_takeover_recovery` **接管者的恢复结论**（R2 返修新增）
  `operation_key` + `claim_token` + `status='CLAIMED'` + `claim_expires_at > now`
  + `claim_kind == ClaimKind.TAKEOVER.value`（P1-1 返修：恢复入口同样看来源）
  —— 并在这五个条件**之前**先过：句柄必须是 `TAKEOVER`、边必须是恢复表里那一条、
  可写列必须落在白名单。详见该方法的 docstring（为什么不直接放开 `CLAIMED` 的出边）。

`mark_sent` 与 `record_takeover_recovery` 的**进程内**句柄 `kind` 检查**保留**（快速失败、
可诊断），但它**不再是唯一依据**（`kind` 是调用方声明）⇒ 真正的硬依据是上面 SQL 里的
`claim_kind` 正向等值条件。两处 SQL 判定一律**正向等值**，禁止 `!=` / `NOT IN` / `IS NOT` /
`IS DISTINCT FROM`：取反写法会把集合外的非 NULL 脏值（如大写误写）解读成"非 takeover
即可放行"，而 `IS NOT` 对 NULL 反而为 TRUE。一律调用枚举 `.value`，不写来源字符串字面值。
（`mark_sent` 只认 `ORIGINAL`：接管者不得发送，X1 —— 现在由 SQL 里的来源列保证。）

认领入口（P1-2 返修）还要先按权威编码复算 `payload_digest`，
确认它与 `payload_snapshot` + `mapping_version` 自洽，才允许谈认领与复用。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import (
    Boolean,
    CursorResult,
    DateTime,
    Engine,
    Integer,
    String,
    Text,
    UniqueConstraint,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from src.adapters.wps.claim import (
    RESULT_UPDATABLE_FIELDS,
    TAKEOVER_ELIGIBLE_STATUSES,
    CasOutcome,
    CasResult,
    ClaimHandle,
    ClaimKind,
    ClaimRequest,
    ClaimResult,
    classify_hit,
    takeover_recovery_is_allowed,
    transition_is_allowed,
)
from src.adapters.wps.errors import ErrorCode, WpsSyncError
from src.adapters.wps.idempotency import (
    OperationKeyInputs,
    assert_payload_digest_matches,
    build_operation_key,
)
from src.adapters.wps.ports import SyncStatus


class WpsSyncBase(DeclarativeBase):
    """**独立** DeclarativeBase：不得继承自 `src.infrastructure.db.base.Base`。"""


class WpsSyncOperation(WpsSyncBase):
    """认领行（§11.4 表结构方案）。**本单元不实施迁移**，建表只在测试临时库。"""

    __tablename__ = "wps_sync_operation"
    __table_args__ = (UniqueConstraint("operation_key", name="uq_wps_sync_operation_key"),)

    # 行 id 直接取 operation_key：本表以操作身份为主键语义，
    # 不再引入第二个不可复算的随机 id。
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    operation_key: Mapped[str] = mapped_column(String(64))

    # 认领与 fencing（§5.7 CAS 的三个条件之一）
    claim_token: Mapped[str] = mapped_column(String(64))
    claim_expires_at: Mapped[datetime] = mapped_column(DateTime)

    # P1-1 返修（限定解冻，执行裁定 2026-10-09）：**认领来源**持久化。
    # 判定"谁能发送"的权威是**库里这一列**，不是调用方传进来的 `ClaimHandle.kind`
    # —— 后者是声明，伪造者可以随手写成 ORIGINAL。
    #
    # nullable=True 且**不设** default / server_default：设默认值等于替"来源未知"的行
    # **编造**一个来源，那正是本次要修的危险方向（原先默认按 ORIGINAL 放行）。
    # 取值只写 `ClaimKind.ORIGINAL.value` / `ClaimKind.TAKEOVER.value`
    # （实测为小写 `original` / `takeover`）；其余一切值（含 NULL、大写误写、脏数据）
    # 一律按**未知**处理 ⇒ 正向等值不命中 ⇒ 拒发（fail-closed）。
    claim_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)

    # target_identity（§4.3）
    platform: Mapped[str] = mapped_column(String(16))
    principal_id: Mapped[str] = mapped_column(String(64))
    file_id: Mapped[str | None] = mapped_column(String(128))
    file_token: Mapped[str | None] = mapped_column(String(128))
    sheet_id: Mapped[str] = mapped_column(String(64))

    # 判定侧绑定（§10）
    judgment_run_id: Mapped[str] = mapped_column(String(64))
    record_key: Mapped[str] = mapped_column(String(128))
    op_kind: Mapped[str] = mapped_column(String(32))
    operation_discriminator: Mapped[str] = mapped_column(String(64))

    # 载荷与摘要（§8.2、§8.4）
    payload_snapshot: Mapped[str] = mapped_column(Text)
    mapping_version: Mapped[str] = mapped_column(String(64))
    payload_digest: Mapped[str] = mapped_column(String(64))

    # 人工确认（B1 / §6.4 第 4 条：确认凭证必须落进认领行）
    human_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    confirmation_ref: Mapped[str | None] = mapped_column(Text)

    # 落点记录（§4.4：**非定位依据**）
    target_locator: Mapped[str | None] = mapped_column(Text)
    row_key: Mapped[str | None] = mapped_column(String(128))
    via: Mapped[str | None] = mapped_column(String(32))

    # 状态与错误（§5.2、§5.4）
    status: Mapped[str] = mapped_column(String(32))
    attempt_count: Mapped[int] = mapped_column(Integer, default=1)
    last_error_stage: Mapped[str | None] = mapped_column(String(32))
    last_error_code: Mapped[str | None] = mapped_column(String(64))

    # 请求/响应摘要（§8.1：不存响应原文）
    request_hash: Mapped[str | None] = mapped_column(String(64))
    response_digest: Mapped[str | None] = mapped_column(String(64))

    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


# ===========================================================================
# P1-1 返修（限定解冻，执行裁定 2026-10-09）—— 缺列 / 来源不可核实的处置
#
# 「旧库**缺列**」与「新 schema 下旧行为 NULL」是**两件不同的事**，不得混为一谈：
#   * NULL / 集合外值 ⇒ **数据**问题，SQL 可执行 ⇒ 走正向等值不命中 ⇒ 拒发；
#   * 缺列         ⇒ **结构**问题，SQL 根本执行不了 ⇒ 走本节：结构化阻断。
#
# 缺列时四条硬要求：①**不逃逸** `OperationalError`（收口成 `WpsSyncError`）；
# ②**不自动** `ALTER TABLE`；③**不默认** `original`（那正是本次要修的漏洞形态）；
# ④ 兼容演练只许在临时库副本上做，本单元**不做**。
# ===========================================================================
CLAIM_KIND_COLUMN_MISSING = "CLAIM_KIND_COLUMN_MISSING"

# 按异常文本识别缺列：要求**列名与缺列特征同时出现**，把误吞面压到最小。
# 其余 `SQLAlchemyError` 一律 re-raise ⇒ **不得**一并吞掉真正的 DB 故障。
_MISSING_COLUMN_MARKERS: tuple[str, ...] = (
    "no such column",  # SQLite 及多数方言
    "unknown column",  # MySQL
    "does not exist",  # PostgreSQL
    "has no column",
)


def _missing_claim_kind(exc: SQLAlchemyError) -> bool:
    """是否"`claim_kind` 列缺失"。**只**识别缺列，其余一律 False（⇒ 走原路径）。"""
    text = str(exc).lower()
    return "claim_kind" in text and any(marker in text for marker in _MISSING_COLUMN_MARKERS)


def create_wps_sync_tables(engine: Engine) -> None:
    """**只建本表**（G3）。生产库建表与迁移不属于本单元（§11.6 / D5）。"""
    # 走 metadata.tables 取 Table 实例，保证 `tables=` 只含本表一张。
    WpsSyncBase.metadata.create_all(
        engine, tables=[WpsSyncBase.metadata.tables[WpsSyncOperation.__tablename__]]
    )


class WpsSyncOperationRepository:
    """认领行的仓储。engine/session **必须显式注入**（G5：生产路径无默认 DSN）。"""

    def __init__(self, session: Session) -> None:
        self._session = session

    # ------------------------------------------------------------------ 认领

    def claim(
        self,
        request: ClaimRequest,
        *,
        operation_key: str,
        claim_token: str,
        now: datetime,
        lease_seconds: int,
    ) -> ClaimResult:
        """本地事务内唯一认领（§5.2 ①）。撞唯一约束 ⇒ 按 §5.3 分类，**不写**。

        P1-2 返修：**先核验调用方给的摘要**，再谈认领。
        原先只复算 `operation_key` 就信任 `request.payload_digest`，
        于是"改快照 + 沿用旧摘要"能通过 ⇒ 实际载荷已然不同却返回旧成功。
        这里用权威编码从 `payload_snapshot` + `mapping_version` 复算，
        不自洽 ⇒ 直接拒绝（不落库、不返回旧成功、不给发送许可）。
        """
        self._assert_operation_key_matches(request, operation_key)
        assert_payload_digest_matches(
            payload_snapshot=request.payload_snapshot,
            mapping_version=request.mapping_version,
            payload_digest=request.payload_digest,
        )

        existing = self._get(operation_key)
        if existing is not None:
            return self._existing_hit(existing, operation_key, request.payload_digest)

        expires_at = now + timedelta(seconds=lease_seconds)
        row = WpsSyncOperation(
            id=operation_key,
            operation_key=operation_key,
            claim_token=claim_token,
            claim_expires_at=expires_at,
            claim_kind=ClaimKind.ORIGINAL.value,
            platform=request.platform,
            principal_id=request.principal_id,
            file_id=request.file_id,
            file_token=request.file_token,
            sheet_id=request.sheet_id,
            judgment_run_id=request.judgment_run_id,
            record_key=request.record_key,
            op_kind=request.op_kind,
            operation_discriminator=request.operation_discriminator,
            payload_snapshot=request.payload_snapshot,
            mapping_version=request.mapping_version,
            payload_digest=request.payload_digest,
            human_confirmed=request.human_confirmed,
            confirmation_ref=request.confirmation_ref or None,
            status=SyncStatus.CLAIMED.value,
            attempt_count=1,
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        try:
            self._session.commit()
        except IntegrityError:
            self._session.rollback()
            raced = self._get(operation_key)
            if raced is None:  # pragma: no cover — 唯一约束冲突后必有行
                raise
            return self._existing_hit(raced, operation_key, request.payload_digest)
        return ClaimResult(
            status=SyncStatus.CLAIMED,
            operation_key=operation_key,
            claim_token=claim_token,
            existing_status=None,
            handle=ClaimHandle(
                operation_key=operation_key,
                claim_token=claim_token,
                kind=ClaimKind.ORIGINAL,
                claim_expires_at=expires_at,
            ),
        )

    # ------------------------------------------------------ 发送许可（唯一授权点）

    def mark_sent(self, handle: ClaimHandle, *, now: datetime) -> CasOutcome:
        """`CLAIMED → SENT` 的**原子** CAS（§5.7 第 2 条）。

        租约、`claim_token`、期望状态三个条件在**同一条 UPDATE** 的 WHERE 里判定，
        不是"先 SELECT 看没过期 → 再 UPDATE"（后者是 TOCTOU，前者才是 fencing）。
        `SENT` 提交成功后编排才允许发出外部调用。

        P1-1 返修（本次核心）：WHERE 里**并列**新增来源条件
        `claim_kind == ClaimKind.ORIGINAL.value`。原先只信进程内的
        `handle.kind`（调用方声明）⇒ 伪造一个 `kind=ORIGINAL` 的句柄就能绕过 X1。
        现在即便伪造成功，库里那一行的 `claim_kind` 仍是 `takeover` ⇒ WHERE 不命中
        ⇒ 拿不到发送许可。**进程内检查保留**（快速失败、可诊断），但不再是唯一依据。
        """
        if handle.kind is not ClaimKind.ORIGINAL:
            return CasOutcome.SEND_DENIED_TAKEOVER
        statement = (
            update(WpsSyncOperation)
            .where(WpsSyncOperation.operation_key == handle.operation_key)
            .where(WpsSyncOperation.claim_token == handle.claim_token)
            .where(WpsSyncOperation.status == SyncStatus.CLAIMED.value)
            .where(WpsSyncOperation.claim_expires_at > now)
            # **正向等值**：NULL 恒不命中（拒发），集合外的非 NULL 脏值也一律不命中。
            .where(WpsSyncOperation.claim_kind == ClaimKind.ORIGINAL.value)
            .values(status=SyncStatus.SENT.value, updated_at=now)
        )
        try:
            executed = cast("CursorResult[Any]", self._session.execute(statement))
        except SQLAlchemyError as exc:
            # 缺列是**结构**问题：不得逃逸 OperationalError、不得自动 ALTER、
            # 不得默认 original ⇒ 收口成结构化错误，由编排纳管为"来源不可核实"。
            if _missing_claim_kind(exc):
                raise WpsSyncError(ErrorCode.UNRESOLVED, CLAIM_KIND_COLUMN_MISSING) from exc
            raise
        self._session.commit()
        if executed.rowcount == 1:
            return CasOutcome.APPLIED
        return self._classify_send_failure(handle.operation_key, handle.claim_token, now)

    # ------------------------------------------------------------ 持有者状态迁移

    def transition(
        self,
        *,
        operation_key: str,
        claim_token: str,
        expected_status: SyncStatus,
        new_status: SyncStatus,
        now: datetime,
        **fields: Any,
    ) -> CasOutcome:
        """持有者的**法定**状态迁移（`SENT → CONFIRMED_WRITTEN` 等）。

        CAS：`operation_key` + `claim_token` + `status = :expected` +
        `claim_expires_at > now`。租约过期后**原持有者也不得**改写行（§5.3 末行）。

        P1-1 返修在这三个 CAS 条件**之前**再加两道 SQL 前的拦截：

        1. **边必须合法**：`expected_status → new_status` 必须出现在
           `ALLOWED_TRANSITIONS` 里。原先缺这一条，`SENT → CLAIMED` 的回退会真的执行，
           于是同一有效句柄能第二次拿到发送许可。
           注意 `CLAIMED → SENT` 故意**不在**表里：发送许可只能来自 `mark_sent()`。
        2. **可写列必须白名单**：`**fields` 只能落在 `RESULT_UPDATABLE_FIELDS` 里，
           不得借"更新结果"改写操作身份、载荷、摘要或认领凭证。
        """
        if not transition_is_allowed(expected_status, new_status):
            return CasOutcome.ILLEGAL_TRANSITION
        not_updatable = sorted(set(fields) - RESULT_UPDATABLE_FIELDS)
        if not_updatable:
            return CasOutcome.FIELD_NOT_UPDATABLE
        statement = (
            update(WpsSyncOperation)
            .where(WpsSyncOperation.operation_key == operation_key)
            .where(WpsSyncOperation.claim_token == claim_token)
            .where(WpsSyncOperation.status == expected_status.value)
            .where(WpsSyncOperation.claim_expires_at > now)
            .values(status=new_status.value, updated_at=now, **fields)
        )
        executed = cast("CursorResult[Any]", self._session.execute(statement))
        self._session.commit()
        if executed.rowcount == 1:
            return CasOutcome.APPLIED
        return self._classify_failure(operation_key, claim_token, now)

    # ------------------------------------------------------------------ 接管

    def takeover(
        self,
        *,
        operation_key: str,
        new_claim_token: str,
        now: datetime,
        lease_seconds: int,
    ) -> CasResult:
        """超时接管：换 `claim_token` 与租约，**不改状态**。

        CAS：`operation_key` + `status ∈ {CLAIMED, SENT, SENT_RESULT_UNKNOWN}` +
        `claim_expires_at <= now`。接管者取得的新句柄 `kind` 是 `TAKEOVER`，
        因此**拿不到发送许可**（X1：接管者只对账、不自动重发）。
        """
        row = self._get(operation_key)
        if row is None:
            return CasResult(CasOutcome.NOT_FOUND)
        eligible_values = [status.value for status in TAKEOVER_ELIGIBLE_STATUSES]
        expires_at = now + timedelta(seconds=lease_seconds)
        statement = (
            update(WpsSyncOperation)
            .where(WpsSyncOperation.operation_key == operation_key)
            .where(WpsSyncOperation.status.in_(eligible_values))
            .where(WpsSyncOperation.claim_expires_at <= now)
            # P1-1：来源与 token / 租约在**同一条 SQL、同一批 values** 里写
            # ⇒ 不可能出现"换了 token 却还是 ORIGINAL 来源"的中间态。
            .values(
                claim_token=new_claim_token,
                claim_expires_at=expires_at,
                claim_kind=ClaimKind.TAKEOVER.value,
                updated_at=now,
            )
        )
        executed = cast("CursorResult[Any]", self._session.execute(statement))
        self._session.commit()
        if executed.rowcount != 1:
            return CasResult(CasOutcome.NOT_TAKEOVER_ELIGIBLE)
        return CasResult(
            CasOutcome.APPLIED,
            ClaimHandle(
                operation_key=operation_key,
                claim_token=new_claim_token,
                kind=ClaimKind.TAKEOVER,
                claim_expires_at=expires_at,
            ),
        )

    # ------------------------------------------- 接管者的恢复结论（R2 返修新增）

    def record_takeover_recovery(
        self,
        handle: ClaimHandle,
        *,
        expected_status: SyncStatus,
        new_status: SyncStatus,
        now: datetime,
        **fields: Any,
    ) -> CasOutcome:
        """**接管者**把"对账无结论"落成 `UNRESOLVED` 的**唯一**入口（§5.9 W2）。

        为什么必须存在这个入口
        ----------------------
        §5.7 第 3 条与 §5.9 W2：接管者取得过期 `CLAIMED` 行后只对账，
        无法确定 ⇒ `UNRESOLVED`。可 P1-1 返修把 `ALLOWED_TRANSITIONS[CLAIMED]`
        封成空元组（对：通用迁移不得旁路 `mark_sent()`），于是**没有任何入口**
        能落地这条范围内已批准的恢复路径 —— 接管成功、结论无法落盘，
        操作永远停在 `CLAIMED`。复核方已原样复现，故补此入口。

        三重收紧（顺序与 SQL 的先后都被常驻用例钉住）
        --------------------------------------------
        1. **接管身份**：`handle.kind` 必须是 `TAKEOVER`，在**发 SQL 之前**判定。
           原持有者（`ORIGINAL`）一律 `RECOVERY_DENIED_ORIGINAL`
           ⇒ 它无法借这条路径生出发送许可。
        2. **法定边**：只有恢复表里的那一条边允许通过，同样在**发 SQL 之前**判定。
           `CLAIMED → SENT` **永不**在表里（表见 `claim.TAKEOVER_RECOVERY_TRANSITIONS`），
           所以"把恢复入口改成可发送"这条旁路是**被堵死的**，不是靠调用方自觉。
        3. **CAS 四条并列**：`operation_key` + `claim_token` + `status = expected`
           + `claim_expires_at > now`。前两道检查是**收紧**，不替代 CAS。

        另外 `**fields` 与 `transition()` 一样受 `RESULT_UPDATABLE_FIELDS` 限制
        （该白名单**不含** `claim_kind` ⇒ 本入口无法改写来源列，纵深防御）。

        P1-1 返修：WHERE 里**并列**新增来源条件
        `claim_kind == ClaimKind.TAKEOVER.value` —— 既有三重收紧
        （句柄身份 / 法定边 / CAS 四条）**全部保留**，这是**第四道**，不替代任何一道。
        于是"原持有者伪造 TAKEOVER 句柄走恢复入口"会被拦在 **SQL 层**，
        而它能通过进程内的 `handle.kind is TAKEOVER` 检查。
        """
        if handle.kind is not ClaimKind.TAKEOVER:
            return CasOutcome.RECOVERY_DENIED_ORIGINAL
        if not takeover_recovery_is_allowed(expected_status, new_status):
            return CasOutcome.RECOVERY_ILLEGAL_TRANSITION
        not_updatable = sorted(set(fields) - RESULT_UPDATABLE_FIELDS)
        if not_updatable:
            return CasOutcome.FIELD_NOT_UPDATABLE
        statement = (
            update(WpsSyncOperation)
            .where(WpsSyncOperation.operation_key == handle.operation_key)
            .where(WpsSyncOperation.claim_token == handle.claim_token)
            .where(WpsSyncOperation.status == expected_status.value)
            .where(WpsSyncOperation.claim_expires_at > now)
            # 第四道：**正向等值**的来源条件（P1-1）。正向等值的理由见 `mark_sent`。
            .where(WpsSyncOperation.claim_kind == ClaimKind.TAKEOVER.value)
            .values(status=new_status.value, updated_at=now, **fields)
        )
        try:
            executed = cast("CursorResult[Any]", self._session.execute(statement))
        except SQLAlchemyError as exc:
            if _missing_claim_kind(exc):
                raise WpsSyncError(ErrorCode.UNRESOLVED, CLAIM_KIND_COLUMN_MISSING) from exc
            raise
        self._session.commit()
        if executed.rowcount == 1:
            return CasOutcome.APPLIED
        return self._classify_failure(handle.operation_key, handle.claim_token, now)

    # ------------------------------------------------------------------ 内部

    def _get(self, operation_key: str) -> WpsSyncOperation | None:
        statement = select(WpsSyncOperation).where(WpsSyncOperation.operation_key == operation_key)
        return self._session.scalar(statement)

    def _existing_hit(
        self, row: WpsSyncOperation, operation_key: str, payload_digest: str
    ) -> ClaimResult:
        """命中既有行时的处置（§5.3）。

        P1-2 返修：**先核验既有行自己的载荷不变量**，再决定是不是能"成功复用"。
        只比较两个摘要字符串是不够的 —— 行可能被存储层损坏或越权改写过，
        那时它自己就不自洽了，拿它去回答"这次已完成"会把坏数据当成功。
        """
        assert_payload_digest_matches(
            payload_snapshot=row.payload_snapshot,
            mapping_version=row.mapping_version,
            payload_digest=row.payload_digest,
        )
        existing_status = SyncStatus(row.status)
        return ClaimResult(
            status=classify_hit(existing_status, row.payload_digest == payload_digest),
            operation_key=operation_key,
            claim_token=None,
            existing_status=existing_status,
            handle=None,
        )

    def _classify_failure(self, operation_key: str, claim_token: str, now: datetime) -> CasOutcome:
        """CAS 未命中时给出**可定位**的原因（分类发生在更新之后，不影响判定）。"""
        row = self._get(operation_key)
        if row is None:
            return CasOutcome.NOT_FOUND
        if row.claim_token != claim_token:
            return CasOutcome.STALE_TOKEN
        if row.claim_expires_at <= now:
            return CasOutcome.LEASE_EXPIRED
        return CasOutcome.WRONG_STATUS

    def _classify_send_failure(
        self, operation_key: str, claim_token: str, now: datetime
    ) -> CasOutcome:
        """`mark_sent` 专用的失败定位（P1-1 返修新增）。

        为什么**另开一个**而不改 `_classify_failure()`：后者被 `transition()` 与
        `record_takeover_recovery()` 共用，在里面加来源判断会连带改变那两处的
        分类语义（例如"原持有者伪造 TAKEOVER 走恢复入口"会被误报成发送拒绝）。
        单独给发送许可一个分类更干净，**且不新增任何 `CasOutcome` 成员**。

        **硬依据仍是 SQL 的 WHERE**，本方法只服务于**可诊断性**（§7.2：非 APPLIED
        且拒绝原因可定位即可）—— 顺序与 `_classify_failure` 一致，只在"状态确实是
        CLAIMED"时才额外看来源：

        * 来源不是 `ORIGINAL`（接管者 / NULL / 集合外脏值）⇒ `SEND_DENIED_TAKEOVER`
          （**复用既有成员**，`claim.py` 一个字节未动）；
        * 其余 ⇒ 仍是 `WRONG_STATUS`，与改前**完全一致** ⇒ 既有断言不会被挪动。
        """
        row = self._get(operation_key)
        if row is None:
            return CasOutcome.NOT_FOUND
        if row.claim_token != claim_token:
            return CasOutcome.STALE_TOKEN
        if row.claim_expires_at <= now:
            return CasOutcome.LEASE_EXPIRED
        if row.status != SyncStatus.CLAIMED.value:
            return CasOutcome.WRONG_STATUS
        if row.claim_kind != ClaimKind.ORIGINAL.value:
            return CasOutcome.SEND_DENIED_TAKEOVER
        return CasOutcome.WRONG_STATUS

    def _assert_operation_key_matches(self, request: ClaimRequest, operation_key: str) -> None:
        """认领行落库的身份字段必须与 `operation_key` 的构成一致（防"键与内容不一致"）。"""
        expected = build_operation_key(
            OperationKeyInputs(
                platform=request.platform,
                principal_id=request.principal_id,
                file_ref=str(request.file_id or request.file_token or ""),
                sheet_id=request.sheet_id,
                judgment_run_id=request.judgment_run_id,
                record_key=request.record_key,
                op_kind=request.op_kind,
                operation_discriminator=request.operation_discriminator,
            )
        )
        if expected != operation_key:
            raise WpsSyncError(
                ErrorCode.OPERATION_KEY_MISMATCH,
                f"operation_key 与请求字段不一致：期望 {expected[:16]}… 实得 {operation_key[:16]}…",
            )
