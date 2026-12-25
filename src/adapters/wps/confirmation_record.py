"""M5-c 人工确认记录：模型（**独立 MetaData**）+ 仓储（**只有 append 与只读查询**）。

本单元是什么、不是什么（《记录单元修正合同-v1》第 2、3 节）
------------------------------------------------------------
**是**：一张持久化的确认事件表，记下「谁、在什么时候、对哪个完整绑定、以 CONFIRM 还是
REVOKE 表态」，并让校验层能把字段读回来复算。

**不是**：发送门禁。本模块不接 `WpsSyncService`、不改 `wps_sync_operation`、不产生任何
`human_confirmed=True`。写回出口那一侧「任意非空 `confirmation_ref` 即过门禁」的旧行为
**仍未强化**（合同第 3 节第 3 条）。

三条必须写在文首的边界
----------------------
① **独立 MetaData**：`WpsConfirmationBase` 既不继承 `src.infrastructure.db.base.Base`，
也不挂到 `WpsSyncBase` 上。挂到旧 Base 会直接打破 G3（`create_all` 只建一张表）与
`tests/unit/test_wps_db_isolation.py` 的三条精确表集合断言。
② **「没有 update/delete API」≠「库不可篡改」**：仓储确实不给改写入口，但数据库底层仍可
被整体改写。`record_digest` 是**自洽校验**，不是签名 / HMAC，不带密钥，也不证明行动者
真实（合同第 2 节第 5 条）。能改整库的人可以连摘要一起重算 —— 这条边界只在文档与测试里
如实写明，不做无法兑现的承诺。
③ **Session 是借来的**：读取走 `no_autoflush`；写入只 `add` / `flush`；本模块**绝不**调用
`commit` / `rollback` / `close` / `expire`。生命周期与提交由调用方拥有（合同第 2 节末条）。

列设计口径
----------
凡参与摘要复算的业务字段都必须**逐列落库**（含风险清单原文与候选绑定四项），否则校验时
无从重算，「摘要与内容自洽」会退化成「摘要与摘要自洽」。可空列用 **NULL 表示"该类事件
不适用"**，不用空串：`None` ≠ `""` ≠ 缺键；这一区分以 `*_null` 标志位参与 `record_digest`
编码（见 `src/application/wps_confirmation_record.py`）。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Engine,
    Index,
    String,
    Text,
    select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

CONFIRMATION_TABLE_NAME = "wps_confirmation_record"

#: 事件类型取值：与小写枚举值同形；判定一律正向等值（NULL 与集合外脏值恒不命中）。
EVENT_KIND_CONFIRM = "confirm"
EVENT_KIND_REVOKE = "revoke"

#: 确认域取值：风险类与候选类**互斥**，一条事件不能替另一类解锁（合同第 1 节第 2 条）。
CONFIRMATION_KIND_MODEL_RISK = "model_risk"
CONFIRMATION_KIND_DUPLICATE_CANDIDATE = "duplicate_candidate"


class WpsConfirmationBase(DeclarativeBase):
    """**独立** DeclarativeBase：不得继承 `db.base.Base`，也不得复用 `WpsSyncBase`。"""


class WpsConfirmationRecord(WpsConfirmationBase):
    """一条确认 / 撤销事件。`subject`（12 段身份）**不唯一**：允许多条确认与多条撤销。"""

    __tablename__ = CONFIRMATION_TABLE_NAME
    __table_args__ = (
        CheckConstraint(
            f"event_kind IN ('{EVENT_KIND_CONFIRM}', '{EVENT_KIND_REVOKE}')",
            name="ck_wps_confirmation_event_kind",
        ),
        CheckConstraint(
            f"confirmation_kind IN ('{CONFIRMATION_KIND_MODEL_RISK}',"
            f" '{CONFIRMATION_KIND_DUPLICATE_CANDIDATE}')",
            name="ck_wps_confirmation_domain",
        ),
        # 关联形状：CONFIRM 不得带撤销指向，REVOKE 必须带 —— 应用层同样先判一次（双验）。
        CheckConstraint(
            f"(event_kind = '{EVENT_KIND_CONFIRM}' AND revokes_record_id IS NULL)"
            f" OR (event_kind = '{EVENT_KIND_REVOKE}' AND revokes_record_id IS NOT NULL)",
            name="ck_wps_confirmation_revoke_link",
        ),
        # 域与载荷形状互斥：风险类必有风险清单、必无候选绑定；候选类反之。
        CheckConstraint(
            f"(confirmation_kind = '{CONFIRMATION_KIND_MODEL_RISK}'"
            " AND risk_reasons_json IS NOT NULL AND risk_reasons_digest IS NOT NULL"
            " AND candidate_key_digest IS NULL AND candidate_batch_value IS NULL"
            " AND candidate_package_value IS NULL AND candidate_column_config IS NULL"
            " AND candidate_policy_version IS NULL)"
            f" OR (confirmation_kind = '{CONFIRMATION_KIND_DUPLICATE_CANDIDATE}'"
            " AND candidate_key_digest IS NOT NULL AND candidate_batch_value IS NOT NULL"
            " AND candidate_package_value IS NOT NULL AND candidate_column_config IS NOT NULL"
            " AND candidate_policy_version IS NOT NULL"
            " AND risk_reasons_json IS NULL AND risk_reasons_digest IS NULL)",
            name="ck_wps_confirmation_domain_shape",
        ),
        # NULL 与空串不得混同：五个候选输入要么全有要么全无。
        CheckConstraint(
            "(candidate_batch_value IS NULL AND candidate_package_value IS NULL"
            " AND candidate_column_config IS NULL AND candidate_policy_version IS NULL)"
            " OR (candidate_batch_value IS NOT NULL AND candidate_package_value IS NOT NULL"
            " AND candidate_column_config IS NOT NULL"
            " AND candidate_policy_version IS NOT NULL)",
            name="ck_wps_confirmation_candidate_all_or_none",
        ),
        Index(
            "ix_wps_confirmation_subject_lookup",
            "subject_digest",
            "event_kind",
            "confirmation_kind",
            "recorded_at",
        ),
        Index("ix_wps_confirmation_revokes", "revokes_record_id"),
    )

    #: 事件行身份：由调用方给出的不透明 id，**不是**内容摘要 —— 内容完全相同的两次
    #: 确认必须能各自成行（合同允许重复确认），内容派生主键会把第二次的 INSERT 撞掉。
    record_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_kind: Mapped[str] = mapped_column(String(8))
    confirmation_kind: Mapped[str] = mapped_column(String(32))

    # ---- 12 段身份：与 `ConfirmationSubject` 逐段同名同长度口径（复用，不另发明） ----
    platform: Mapped[str] = mapped_column(String(16))
    principal_id: Mapped[str] = mapped_column(String(64))
    batch_id: Mapped[str] = mapped_column(String(64))
    file_ref: Mapped[str] = mapped_column(String(128))
    sheet_id: Mapped[str] = mapped_column(String(64))
    judgment_run_id: Mapped[str] = mapped_column(String(64))
    input_digest: Mapped[str] = mapped_column(String(64))
    record_key: Mapped[str] = mapped_column(String(128))
    op_kind: Mapped[str] = mapped_column(String(32))
    operation_discriminator: Mapped[str] = mapped_column(String(64))
    mapping_version: Mapped[str] = mapped_column(String(64))
    payload_digest: Mapped[str] = mapped_column(String(64))

    #: 12 段身份摘要：由既有 `confirmation_subject_digest()` 产出，本单元不另算一套。
    subject_digest: Mapped[str] = mapped_column(String(64))

    # ---- subject 之外的四项绑定 ----
    #: `frozenset[str]` 的确定性编码：排序后的 JSON 数组（`canonical_json`）。
    scope_json: Mapped[str] = mapped_column(Text)
    #: **确认**策略版本：与判定侧 `ConfirmationPolicy.version` 不是同一个东西，不得混同。
    confirmation_policy_version: Mapped[str] = mapped_column(String(64))
    risk_reasons_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    risk_reasons_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    candidate_key_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    candidate_batch_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    candidate_package_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    candidate_column_config: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: 候选列**解析**策略版本：既非判定策略，也非确认策略，第三套口径，单列单名。
    candidate_policy_version: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # ---- 行动者三元：只能来自被显式注入的 provider（本表不写"来源未知的actor"） ----
    actor_id: Mapped[str] = mapped_column(String(64))
    actor_source: Mapped[str] = mapped_column(String(32))
    authenticated_at: Mapped[datetime] = mapped_column(DateTime)

    recorded_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime)

    #: CONFIRM 恒为 NULL；REVOKE 指向被撤销那条 CONFIRM 的 `record_id`。
    revokes_record_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    #: 自洽摘要（非签名）：覆盖类型 / tag / 绑定 / actor / 时间 / 关联 id。
    record_digest: Mapped[str] = mapped_column(String(64))


def create_wps_confirmation_tables(engine: Engine) -> None:
    """**只建本表**（与 G3 同口径）：生产库建表与迁移不属于本单元。"""
    WpsConfirmationBase.metadata.create_all(
        engine,
        tables=[WpsConfirmationBase.metadata.tables[CONFIRMATION_TABLE_NAME]],
    )


class ConfirmationRecordStore:
    """确认事件仓储：**只有** append 与只读查询，没有 update / delete（合同第 2 节末条）。

    `session` **必须显式注入**（与 `WpsSyncOperationRepository` 同口径，生产路径无默认 DSN）。
    与那一个仓储的**关键区别**：这里绝不 `commit()` —— 提交属调用方。
    查询按显式列读取，返回不加入 Session 的瞬时行快照，不复用或刷新调用方缓存实体。
    这保证使用本次 SQL 的读数，不承诺跨查询原子性或超出数据库隔离级别的新鲜性。
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    # ------------------------------------------------------------------ 写入

    def append(self, row: WpsConfirmationRecord) -> None:
        """新增一行：`add` + `flush`，**不提交**。

        `flush` 失败 ⇒ 异常原样传播（调用方负责回滚），本模块不重试、不改写异常、
        不吞成"业务不满足"。未提交的行因此对**另一个** Session 不可见 —— 这正是
        「未提交记录不能被另一 Session 验证成持久授权」的实现依据。
        """
        self._session.add(row)
        self._session.flush()

    # ---------------------------------------------------------------- 只读查询

    def by_record_id(self, record_id: str) -> WpsConfirmationRecord | None:
        # 显式列读取并构造未加入 Session 的瞬时快照：不复用或刷新借入 identity map。
        statement = select(WpsConfirmationRecord.__table__).where(
            WpsConfirmationRecord.record_id == record_id
        )
        with self._session.no_autoflush:
            row = self._session.execute(statement).mappings().one_or_none()
        return None if row is None else WpsConfirmationRecord(**row)

    def confirms(
        self, subject_digest: str, confirmation_kind: str
    ) -> Sequence[WpsConfirmationRecord]:
        statement = (
            select(WpsConfirmationRecord.__table__)
            .where(WpsConfirmationRecord.subject_digest == subject_digest)
            .where(WpsConfirmationRecord.event_kind == EVENT_KIND_CONFIRM)
            .where(WpsConfirmationRecord.confirmation_kind == confirmation_kind)
        )
        with self._session.no_autoflush:
            rows = self._session.execute(statement).mappings().all()
        return tuple(WpsConfirmationRecord(**row) for row in rows)

    def revokes_for(self, confirm_record_id: str) -> Sequence[WpsConfirmationRecord]:
        statement = (
            select(WpsConfirmationRecord.__table__)
            .where(WpsConfirmationRecord.event_kind == EVENT_KIND_REVOKE)
            .where(WpsConfirmationRecord.revokes_record_id == confirm_record_id)
        )
        with self._session.no_autoflush:
            rows = self._session.execute(statement).mappings().all()
        return tuple(WpsConfirmationRecord(**row) for row in rows)
