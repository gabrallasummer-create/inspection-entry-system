"""M5-a 操作认领：状态机规则、fencing 令牌与 CAS 结果（范围 §5.2、§5.3、§5.7）。

**本模块只定规则与数据结构，不碰 SQL**（SQL 在 `sync_log.py` 的仓储里）。

三条必须记住的边界
------------------

1. **唯一可发送者 = 原持有者**（X1 / D-13）：允许发出外部写调用必须同时满足
   ①租约未过期 ②持有**当前行上的** `claim_token` ③`CLAIMED → SENT` 的 CAS
   命中 1 行并已提交。**接管者只对账、任何情况下不得发送**。
2. **`claim_token` 拦不住已发出的外部请求**（§5.8）：本地令牌只能拒绝旧持有者的
   **本地状态更新**。所以范围文档、ADR、代码注释里**不得**出现
   "认领唯一约束保证并发安全"字样。
3. **租约过期后原持有者的一切状态迁移都被拒**（§5.3 末行）：CAS 条件里
   `claim_expires_at > now` 与 `claim_token` 是**并列**条件，不是二选一。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from src.adapters.wps.ports import SyncStatus


class ClaimKind(StrEnum):
    """认领句柄的来路。发送许可**只认** `ORIGINAL`。"""

    ORIGINAL = "original"
    TAKEOVER = "takeover"


class CasOutcome(StrEnum):
    """CAS 类操作的统一结果。

    每个取值都对应 `sync_log.py` 里**某一个具体** CAS 的 WHERE 条件，
    不是笼统的"失败"：

    * `NOT_FOUND`              —— `operation_key` 未命中；
    * `STALE_TOKEN`            —— `claim_token` 与当前行不一致（含已被接管替换）；
    * `LEASE_EXPIRED`          —— `claim_expires_at <= now`；
    * `WRONG_STATUS`           —— 期望状态与当前状态不符；
    * `NOT_TAKEOVER_ELIGIBLE`  —— 接管的 CAS 未命中（状态不在接管集合内，或租约未过期）；
    * `SEND_DENIED_TAKEOVER`   —— 接管者请求发送许可（§5.7 第 3 条，本段在发 SQL 之前就拒）；
    * `RECOVERY_DENIED_ORIGINAL` —— 原持有者调用**接管恢复入口**（R2 返修，详见下方说明）；
    * `RECOVERY_ILLEGAL_TRANSITION` —— 恢复入口被要求走它不是它该走的边（含 `CLAIMED → SENT`）。
    """

    APPLIED = "applied"
    NOT_FOUND = "not_found"
    STALE_TOKEN = "stale_token"
    LEASE_EXPIRED = "lease_expired"
    WRONG_STATUS = "wrong_status"
    NOT_TAKEOVER_ELIGIBLE = "not_takeover_eligible"
    SEND_DENIED_TAKEOVER = "send_denied_takeover"
    # 返修新增（P1-1）：下列两个在**发 SQL 之前**就拒，不是执行后分类出来的。
    ILLEGAL_TRANSITION = "illegal_transition"
    FIELD_NOT_UPDATABLE = "field_not_updatable"
    # 返修新增（R2）：受约束接管恢复入口专用的两种拒绝理由，同样在发 SQL 之前判定。
    RECOVERY_DENIED_ORIGINAL = "recovery_denied_original"
    RECOVERY_ILLEGAL_TRANSITION = "recovery_illegal_transition"


@dataclass(frozen=True)
class ClaimHandle:
    """持有者手里的凭证。`kind` 决定它**有没有**发送资格。"""

    operation_key: str
    claim_token: str
    kind: ClaimKind
    claim_expires_at: datetime


@dataclass(frozen=True)
class ClaimRequest:
    """一次认领要落库的字段（§8.1 的 ✅ 项）。"""

    platform: str
    principal_id: str
    file_id: str | None
    file_token: str | None
    sheet_id: str
    judgment_run_id: str
    record_key: str
    op_kind: str
    operation_discriminator: str
    payload_snapshot: str
    mapping_version: str
    payload_digest: str
    human_confirmed: bool = False
    confirmation_ref: str = ""


@dataclass(frozen=True)
class ClaimResult:
    """认领结果。`handle is None` 等价于"本次没有拿到发送资格"。"""

    status: SyncStatus
    operation_key: str
    claim_token: str | None
    existing_status: SyncStatus | None
    handle: ClaimHandle | None


@dataclass(frozen=True)
class CasResult:
    outcome: CasOutcome
    handle: ClaimHandle | None = None


# §5.7 第 1 条：只有这三个状态允许接管，且必须租约已过。
TAKEOVER_ELIGIBLE_STATUSES: tuple[SyncStatus, ...] = (
    SyncStatus.CLAIMED,
    SyncStatus.SENT,
    SyncStatus.SENT_RESULT_UNKNOWN,
)


def takeover_is_eligible(status: SyncStatus, claim_expires_at: datetime, now: datetime) -> bool:
    """`CLAIMED` 且租约未过期 ⇒ 不得接管（可能只是慢，不是死）。"""
    return status in TAKEOVER_ELIGIBLE_STATUSES and claim_expires_at <= now


# ---------------------------------------------------------------------------
# P1-1 返修：**法定状态迁移表**（§5.2 状态图原文）
#
# 为什么必须有这张表：原先 `transition()` 只校验 token / 期望状态 / 租约，
# 却不校验"这条边是否允许存在"，于是 `SENT → CLAIMED` 的回退能跑到 UPDATE，
# 进而让同一个有效句柄**第二次**拿到发送许可（`CLAIMED → SENT → CLAIMED → SENT`）。
# 独立复核已复现，故补此表。
#
# 两条硬规则：
# 1. `CLAIMED → SENT` **不在**这张表里 —— 它只能由 `mark_sent()` 完成，
#    因为发送许可是唯一的授权点，不能被通用迁移旁路（§5.7 第 2 条）。
# 2. `CONFIRMED_WRITTEN` / `VERIFY_FAILED` / `UNRESOLVED` / `PAYLOAD_CONFLICT`
#    **没有出边** —— 终态不得重新打开（§5.2 表）。
# ---------------------------------------------------------------------------
ALLOWED_TRANSITIONS: dict[SyncStatus, tuple[SyncStatus, ...]] = {
    SyncStatus.CLAIMED: (),  # 发送前标记只能经 mark_sent（规则 1）
    SyncStatus.SENT: (
        SyncStatus.CONFIRMED_WRITTEN,  # 回读一致
        SyncStatus.VERIFY_FAILED,  # 回读不一致，转人工
        SyncStatus.SENT_RESULT_UNKNOWN,  # 无法确定，先记未知
    ),
    SyncStatus.SENT_RESULT_UNKNOWN: (
        SyncStatus.CONFIRMED_WRITTEN,  # 对账找到且一致
        SyncStatus.UNRESOLVED,  # 对账无法确定，阻断自动重写
    ),
    # 以下全是终态 ⇒ 无出边（规则 2）
    SyncStatus.CONFIRMED_WRITTEN: (),
    SyncStatus.VERIFY_FAILED: (),
    SyncStatus.UNRESOLVED: (),
    SyncStatus.PAYLOAD_CONFLICT: (),
    SyncStatus.CONFLICTED_IN_FLIGHT: (),
    SyncStatus.STALE_CLAIM_TOKEN: (),
    SyncStatus.REPLAY_REFUSED: (),
    SyncStatus.BLOCKED_DUPLICATE_CANDIDATE: (),
    SyncStatus.BLOCKED_CANDIDATE_CHECK_UNAVAILABLE: (),
    SyncStatus.BLOCKED_NOT_CONFIRMED: (),
    SyncStatus.NOT_SENT: (),
}


def transition_is_allowed(expected_status: SyncStatus, new_status: SyncStatus) -> bool:
    """该条状态边是否在 §5.2 的法定表里。非法边**不得**落到 SQL。"""
    return new_status in ALLOWED_TRANSITIONS.get(expected_status, ())


# ---------------------------------------------------------------------------
# R2 返修：**受约束的接管恢复结果入口** —— 为什么"另开一个入口"而不是"放开出边"
#
# §5.7 第 3 条与 §5.9 W2 规定：接管者拿到过期的 `CLAIMED` 行后只对账，
# 对账无结论 ⇒ `UNRESOLVED` 转人工。可 P1-1 返修把 `ALLOWED_TRANSITIONS[CLAIMED]`
# 整个封成了空元组 —— 那**本身是对的**（通用迁移不得旁路 `mark_sent()` 这个
# 唯一发送授权点），但它连带把"接管者把对账结论落盘"这条**范围内已批准的恢复路径**
# 也封死了：接管已成功、恢复结论无法落盘，操作永远停在 `CLAIMED`（复核方已复现）。
#
# 处理方式不是把 `CLAIMED` 的出边放开，而是另开一个**三重收紧**的入口：
#
#   1. **只认接管句柄**：句柄必须来自 `takeover()`（`kind is ClaimKind.TAKEOVER`）。
#      原持有者（`ORIGINAL`）走这个入口一律拒绝 ⇒ 它不可能借这条路径生出发送许可。
#   2. **只有一条法定边**：`(CLAIMED, UNRESOLVED)`，见下面这张表。
#      `CLAIMED → SENT` **永不**在其中；发送仍只能由 `mark_sent()` 完成，
#      而 `mark_sent()` 只认 `ORIGINAL` ⇒ X1（接管者不发送）**没有**被削弱。
#   3. **CAS 一样不缺**：即便前两项通过，落库条件仍是
#      `operation_key` + `claim_token` + `status = CLAIMED` + `claim_expires_at > now`
#      四条并列 —— SQL 之前的身份与边检查是**收紧**，不是替代。
#      终态（`UNRESOLVED` 等）不在表里 ⇒ 不可能被这个入口重新打开。
#
# **诚实边界（不得写成"已证明"）**：`kind` 是**调用方声明**的句柄属性，
# 本仓储没有对它的第二次证据。因此它只用于**收紧**（拒绝 `ORIGINAL`），
# **不能**作为唯一防线；真正拦住越权的是后面 token / 状态 / 租约的 CAS。
# 有常驻用例专门守这一边界（伪造 `TAKEOVER` 句柄 + 旧 token ⇒ 更新 0 行）。
#
# **本轮刻意没做、留给复核方裁定**：§5.7 第 3 条的另一半"对账成功 ⇒
# `CONFIRMED_WRITTEN`"在接管到的 `CLAIMED` 上仍然没有入口（按 §5.9 W2，
# 磁盘为 `CLAIMED` 意味着外部调用尚未发出，照理不会出现"对账发现已写入"）。
# 本轮按最小返修要求只补 `UNRESOLVED` 这一条边，未自行扩大。
# ---------------------------------------------------------------------------
TAKEOVER_RECOVERY_TRANSITIONS: dict[SyncStatus, tuple[SyncStatus, ...]] = {
    SyncStatus.CLAIMED: (SyncStatus.UNRESOLVED,),  # §5.9 W2：接管后对账无结论
}


def takeover_recovery_is_allowed(expected_status: SyncStatus, new_status: SyncStatus) -> bool:
    """恢复入口**唯一**允许的边。`CLAIMED → SENT` 永远不在这张表里。"""
    return new_status in TAKEOVER_RECOVERY_TRANSITIONS.get(expected_status, ())


# 结果字段白名单：`transition(**fields)` **只能**改这些列。
# 不得借结果更新改写操作身份、载荷、摘要或认领凭证 —— 那些是行的一生一次的输入。
RESULT_UPDATABLE_FIELDS: frozenset[str] = frozenset(
    {
        "target_locator",
        "row_key",
        "via",
        "attempt_count",
        "last_error_stage",
        "last_error_code",
        "request_hash",
        "response_digest",
    }
)


def classify_hit(existing_status: SyncStatus, same_payload: bool) -> SyncStatus:
    """命中既有行时的处置（§5.3 幂等身份与载荷冲突表）。

    * 载荷不同 ⇒ `PAYLOAD_CONFLICT`（**不返回旧成功**）；
    * 同载荷且已终态 ⇒ 返回原回执（`CONFIRMED_WRITTEN`），**不写**；
    * 其余 ⇒ `CONFLICTED_IN_FLIGHT`：既不判成功也不再发送。
    """
    if not same_payload:
        return SyncStatus.PAYLOAD_CONFLICT
    if existing_status is SyncStatus.CONFIRMED_WRITTEN:
        return SyncStatus.CONFIRMED_WRITTEN
    return SyncStatus.CONFLICTED_IN_FLIGHT
