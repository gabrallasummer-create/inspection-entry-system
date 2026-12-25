"""M4-a2 judgment access tables (scope ``§10``, four tables, column by column).

Four tables only (``spec_version`` / ``spec_item`` / ``judgment_record`` /
``judgment_item``). Column style follows M2 / M3 (``String(64)`` uuid4 hex primary keys,
``created_at`` / ``updated_at`` written by the application layer as naive UTC). History is
preserved: a re-run with a different ``spec_version`` / ``policy_version`` writes a **new**
row next to the old one and never overwrites it (scope ``§15.3``).

**首轮返修新增第五张表** ``judgment_run``（判定运行 / 审计）。复核方判「不通过」的第一条
理由：阻断只在 HTTP 层返回一个错误码、结果只存 digest ⇒ **从库里重建不出当时的输入与
策略**。因此每一次判定运行 —— 成功**和**阻断 —— 都留一枚独立的运行行：

* ``status`` / ``blocked_code`` / ``blocked_detail`` 记「这次运行到底发生了什么」；
* ``input_digest`` 记「当时喂进去的是什么」（``judgment_record.input_digest`` 是同一份
  快照，它同时是幂等键的第五列）；
* ``is_current`` 是**明确的当前运行指针** —— 复核方要求「当前结果若需要默认选择，必须有
  明确的指向，不能通过任意排序选一条」，所以它是一个布尔指针，不是「取最新一条」。

Two rules that are easy to get wrong and are asserted by contract tests:

* every Decimal is stored as ``Text`` (decimal text, never ``Float``) —
  ``judgment_item.measured`` included;
* ``spec_item.spec_version`` is a **logical** foreign key to ``spec_version.spec_version``,
  not a physical one, so retired versions can keep their items indefinitely. The two
  physical foreign keys are ``judgment_record.batch_id`` → ``scan_batch.id`` and
  ``judgment_item.record_id`` → ``judgment_record.id``.

Enum literal values below mirror ``src/domain/judgment/types.py`` and are restated here on
purpose: the frozen kernel is never imported by this layer (M4-a2 does not touch domain).
"""

from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.db.base import Base

# ``judgment_record.quality_status`` / ``judgment_item.status`` (scope §10.3 / §10.4).
# The item-level status is the rule-layer verdict and therefore also carries
# ``indeterminate``; the record-level ``quality_status`` is the rolled-up fact and does not.
JUDGMENT_STATUS_PASS = "pass"
JUDGMENT_STATUS_FAIL = "fail"
JUDGMENT_STATUS_INDETERMINATE = "indeterminate"
JUDGMENT_STATUS_NOT_JUDGED = "not_judged"

# ``judgment_record.workflow_status`` — the disposition layer, never derived from
# ``quality_status`` (FAIL + PENDING_REVIEW is a legal combination).
WORKFLOW_PASS = "pass"
WORKFLOW_PENDING_REVIEW = "pending_review"
WORKFLOW_NOT_JUDGED = "not_judged"

# ``spec_version.status`` (mirrors ``versioning.SpecVersionStatus``).
SPEC_STATUS_DRAFT = "draft"
SPEC_STATUS_EFFECTIVE = "effective"
SPEC_STATUS_RETIRED = "retired"

# ``spec_item.standard_kind`` / ``judgment_item.standard_kind``.
STANDARD_KIND_CUSTOMER = "customer"
STANDARD_KIND_INTERNAL = "internal"

# ``spec_item.compare_target`` / ``judgment_item.compare_target``.
COMPARE_TARGET_MEASURED = "measured"
COMPARE_TARGET_REPORTED = "reported"

# ``judgment_item.severity``.
SEVERITY_INFO = "info"
SEVERITY_MINOR = "minor"
SEVERITY_MAJOR = "major"
SEVERITY_CRITICAL = "critical"

# ``judgment_run.status`` —— 一次判定运行的结局，只有两种（阻断也是一种结局，
# **必须**留痕；不留痕就无法从库里重建「当时为什么没出结论」）。
RUN_STATUS_OK = "ok"
RUN_STATUS_BLOCKED = "blocked"


class SpecVersion(Base):
    """One published standard version (scope §10.1); the version-selection input."""

    __tablename__ = "spec_version"
    __table_args__ = (
        UniqueConstraint("spec_version", name="uq_spec_version_business_key"),
        Index("ix_spec_version_model", "model_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Business key: the same value as ``versioning.SpecVersion.spec_version``.
    spec_version: Mapped[str] = mapped_column(String(64), nullable=False)
    model_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # Display-only version number; never used for selection (selection is by date window).
    version_no: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=SPEC_STATUS_DRAFT)
    # Half-open window ``[effective_from, effective_to)``; ``effective_to`` NULL = open.
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    published_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class SpecItem(Base):
    """One standard item (scope §10.2); the criterion is stored as canonical JSON text."""

    __tablename__ = "spec_item"
    __table_args__ = (
        UniqueConstraint(
            "spec_version", "item_code", "standard_kind", name="uq_spec_item_version_code"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Same value as ``types.SpecItem.spec_item_id``.
    spec_item_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # Logical foreign key to ``spec_version.spec_version``; deliberately NOT a physical FK
    # so that a retired version keeps its items.
    spec_version: Mapped[str] = mapped_column(String(64), nullable=False)
    standard_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default=STANDARD_KIND_CUSTOMER
    )
    item_code: Mapped[str] = mapped_column(String(128), nullable=False)
    item_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Conversion target unit; NULL means "no conversion is performed".
    unit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_ctq: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    compare_target: Mapped[str] = mapped_column(
        String(16), nullable=False, default=COMPARE_TARGET_MEASURED
    )
    # Type tag of the criterion dataclass; ``criterion_payload`` is its canonical JSON.
    criterion_type: Mapped[str] = mapped_column(String(32), nullable=False)
    criterion_payload: Mapped[str] = mapped_column(Text, nullable=False)
    # SHA-256 of the canonical JSON: a drift guard and a reproducibility handle (§11).
    criterion_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class JudgmentRun(Base):
    """One judgment run (首轮返修新增): the audit record of *one* invocation.

    Why this table exists
    ---------------------
    Without it a blocked run leaves nothing behind: the HTTP layer answers a code and the
    database stays empty, so "what was fed in and which policy was applied" cannot be
    reconstructed later. And without an explicit current pointer the read side has to
    *choose* one run by sorting, which is exactly what the review refuses: 「当前结果若需要
    默认选择，必须有明确的当前运行指向，不能通过任意排序选一条」.

    Invariants (asserted by contract tests)
    ---------------------------------------
    * ``id`` is the server-generated ``run_id`` — callers never supply it;
    * a **blocked** run is recorded too: ``status="blocked"``, ``spec_version`` may be
      ``None`` (the block can happen *before* version selection), ``record_count == 0``,
      and ``judgment_record`` / ``judgment_item`` stay empty for that run;
    * **exactly one** row per batch carries ``is_current=True``. That is a pointer, not a
      ranking: the read side never orders by ``finished_at`` to pick "the latest";
    * ``input_snapshot`` is the **canonical input text itself**, and ``input_digest`` is
      its SHA-256, so ``sha256(input_snapshot) == input_digest`` always holds — including
      on a blocked run. A digest on its own can only *compare* two inputs; it can never
      reconstruct one (第二轮返修).
    * ``context_snapshot`` is the **full policy + standard-content snapshot**: the canonical
      JSON text of ``{"policy", "spec_version", "spec_digest", "spec_items"}`` (第四轮返修).
      ``policy_version`` / ``spec_digest`` are one-way digests — they can tell two runs
      apart but cannot give the parameters and criteria back, and ``spec_version`` is an
      *identity*, not content: the criteria under one version string may be edited. Without
      this column a historical run cannot be rebuilt, only compared.
    """

    __tablename__ = "judgment_run"
    __table_args__ = (
        # The current-result lookup: "the one row of this batch that is current".
        Index("ix_judgment_run_batch_current", "batch_id", "is_current"),
        # The history list: runs of a batch in the order they finished.
        Index("ix_judgment_run_batch_finished", "batch_id", "finished_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(64), ForeignKey("scan_batch.id"), nullable=False)
    # The version that was in force for this run. NULL when the run was blocked before a
    # version could be selected — "no version" is a fact, not an empty string.
    spec_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    policy_version: Mapped[str] = mapped_column(String(64), nullable=False)
    # Digest of the input snapshot that produced this run; the same value lands on every
    # ``judgment_record`` row of the run (it is the fifth idempotency column).
    input_digest: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # 第二轮返修新增：**输入快照本身**（喂给上面那枚摘要的规范化文本）。
    #
    # 为什么非加不可：``input_digest`` 是 sha256 —— **单向**的。它只能回答「这两次运行
    # 的输入是不是同一份」，回答不了「当时的输入到底是什么」。而复核方要的「从库里重建
    # 当时的输入与策略」，靠一枚只能校验、不能恢复的哈希是做不到的：本表原先 12 列，
    # 没有一列承载输入内容 ⇒ 一次判定过后，输入只活在调用方的记忆里。
    #
    # 不变式（由契约用例钉住）：``sha256(input_snapshot) == input_digest``。快照可回算
    # ⇒ 不可伪造：改了快照而摘要不变是不可能的。阻断的运行**也要**留快照 —— 它恰恰是
    # 最需要复查的那一次。标准项还没读出来就阻断的分支，快照里标准侧**如实留空**，
    # **不得**拿 ``spec_version`` 冒充标准内容（「身份当内容」的老病）。
    input_snapshot: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # 第四轮返修新增：**策略与标准内容的完整快照**。
    #
    # 为什么非加不可：``input_snapshot`` 只把「输入」这一半救回来了，另外两半还在单向
    # 哈希里 —— ``policy_version`` 是 ``policy_digest(policy)``、``spec_digest`` 是标准项
    # 本体的 sha256。两枚都是**单向**的：能校验两次运行是否同策略、同标准，恢复不出
    # 当时的策略参数与判据本体。所以复核方那条「保存完整策略与标准内容快照或不可变
    # 引用，补历史运行重建用例」在只加 ``input_snapshot`` 之后**仍然没修完**：你能证明
    # 「两次输入不同」，却拿不回当年那版判据。
    #
    # 这恰恰撞上本项目自己的老病 —— ``spec_version`` 是**身份**、不是**内容**，同一版
    # 本字符串下判据可以被改掉。只存身份 ⇒ 历史运行重建不出来。
    #
    # 因此本列承载 ``{"policy": …, "spec_version": …, "spec_digest": …,
    # "spec_items": […]}`` 的**规范化 JSON 文本**（``json.dumps(..., ensure_ascii=False,
    # sort_keys=True)``）。本仓禁 JSON 列，故以 ``Text`` 存：它要能容纳完整策略参数与
    # 完整标准项，长度不定，且必须可被 ``json.loads`` 原样读回。
    #
    # 不变式（由契约用例钉住）：成功与阻断**两个写侧调用点都写**它；标准项还没读出来
    # 就阻断的分支，``spec_items`` 如实留 ``[]``，**不得**拿 ``spec_version`` 冒充标准
    # 内容。与 ``input_snapshot`` 一样是非空列，缺省 ``""``（空串 = 「没有快照」，是一
    # 个可判定的事实，不是 NULL）。
    context_snapshot: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=RUN_STATUS_BLOCKED)
    blocked_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    blocked_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Number of record rows this run produced; ``0`` for a blocked run (and it stays 0
    # even if a later run writes rows — a run's own fact never changes).
    record_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # The explicit current pointer. Exactly one row per batch is True; the write side
    # flips the previous one to False in the same transaction.
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # naive UTC, written by the application layer — no ``server_default`` (M2/M3 style).
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class JudgmentRecord(Base):
    """Record-level verdict (scope §10.3): the two columns live here, side by side."""

    __tablename__ = "judgment_record"
    __table_args__ = (
        # The idempotency key (§15.3). 首轮返修把它从四列扩到**五列**：原来的四列不含
        # 输入，改了读数重跑仍然命中同一个键 ⇒ 服务端会「复用」一个其实已经过期的结论。
        # 加上 ``input_digest`` 之后，「同样的输入 + 同样的版本 + 同样的策略」才是同一次
        # 判定；输入变了就写新行，与历史行并存。
        UniqueConstraint(
            "batch_id",
            "record_key",
            "spec_version",
            "policy_version",
            "input_digest",
            name="uq_judgment_record_identity",
        ),
        Index("ix_judgment_record_batch", "batch_id"),
        # Current-result lookup: every record row of the current run, by ``run_id``.
        Index("ix_judgment_record_run", "run_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(64), ForeignKey("scan_batch.id"), nullable=False)
    # Record grouping key (§12); a2-defined, not read back out of the extraction tables.
    record_key: Mapped[str] = mapped_column(String(128), nullable=False)
    # Server-generated run token (``uuid4().hex``); callers must never supply it.
    # It is the link to ``judgment_run.id``: the rows of one run share one token.
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # The version that was in force for this run, and the policy digest applied with it.
    spec_version: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(64), nullable=False)
    # Digest of the input snapshot behind this verdict (same value as
    # ``judgment_run.input_digest``); the fifth idempotency column.
    input_digest: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # The two columns: objective fact / disposition. Neither implies the other.
    quality_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=JUDGMENT_STATUS_NOT_JUDGED
    )
    workflow_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=WORKFLOW_NOT_JUDGED
    )
    duplicate: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ctq_veto: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class JudgmentItem(Base):
    """Item-level verdict (scope §10.4): one row per ``Judgment``, audit columns included."""

    __tablename__ = "judgment_item"
    __table_args__ = (Index("ix_judgment_item_record", "record_id"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    record_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("judgment_record.id"), nullable=False
    )
    spec_item_id: Mapped[str] = mapped_column(String(64), nullable=False)
    spec_version: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(64), nullable=False)
    standard_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default=STANDARD_KIND_CUSTOMER
    )
    compare_target: Mapped[str] = mapped_column(
        String(16), nullable=False, default=COMPARE_TARGET_MEASURED
    )
    judgment_type: Mapped[str] = mapped_column(String(32), nullable=False)
    is_ctq: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Rule-layer verdict (four values: pass / fail / indeterminate / not_judged).
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=JUDGMENT_STATUS_NOT_JUDGED
    )
    # -- measured side: ``str(Decimal)`` text, never Float ------------------------------
    measured: Mapped[str | None] = mapped_column(Text, nullable=True)
    measured_low: Mapped[str | None] = mapped_column(Text, nullable=True)
    measured_high: Mapped[str | None] = mapped_column(Text, nullable=True)
    measured_low_closed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    measured_high_closed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # -- allowed side: the standard band, kept for audit --------------------------------
    allowed_low: Mapped[str | None] = mapped_column(Text, nullable=True)
    allowed_high: Mapped[str | None] = mapped_column(Text, nullable=True)
    allowed_low_closed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    allowed_high_closed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # -- audit four ----------------------------------------------------------------------
    nominal: Mapped[str | None] = mapped_column(Text, nullable=True)
    deviation: Mapped[str | None] = mapped_column(Text, nullable=True)
    usl: Mapped[str | None] = mapped_column(Text, nullable=True)
    lsl: Mapped[str | None] = mapped_column(Text, nullable=True)
    exception_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default=SEVERITY_INFO)
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
