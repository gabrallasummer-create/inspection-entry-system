"""M5-c 人工确认记录的应用层：记录 / 撤销 / 校验，**默认拒绝身份**。

这一层只解决三件事（《记录单元修正合同-v1》第 1、2 节）
------------------------------------------------------
1. **绑定**：一条确认事件必须钉死「12 段身份 + scope + 确认策略版本 + 风险摘要或候选绑定」。
   12 段直接复用 `wps_confirmation_context.ConfirmationSubject` 及其既有 NFC / opaque 编码与
   `confirmation_subject_digest()`，本模块**不另发明**第二段口径；新增的 tag 与有序字段清单
   固定在本模块内，**不改** `idempotency.DOMAIN_FIELD_SPECS`、不动旧 key / digest / 快照格式。
2. **身份**：`actor_id` / `actor_source` / `authenticated_at` **只能**由显式注入的 provider 给出。
   入口函数不接受任何"调用方自己声明的 actor 字符串"，因此不存在"给个 actor_id 就算权限"的
   路径。内置 `UnverifiedActorProvider` **恒拒绝**：不读环境变量、不读命令行、不取本机用户名、
   不做任何兜底合成。provider 拒绝 / 抛错 / 返回形状或作用域不覆盖 ⇒ **零 INSERT、返回不满足**。
3. **校验出口**：`verify_confirmation()` 返回**独立的** `VerificationResult`。本模块**不 import、
   不构造** `SyncRequestConfirmationFields`，不碰传入的任何请求对象，也不给服务侧赋
   `human_confirmed=True`。发送门禁（`wps_sync_service.py:373` / `:799`）的旧行为本单元**不强化**。

三条诚实边界（写在前面，免得被读成能力承诺）
--------------------------------------------
* `record_digest` 是**自洽校验**：它能抓住"改了某一列但没同步改摘要"，抓不住"连摘要一起
  重算的整库改写"。它不是签名，也不是 HMAC，本模块不加密钥、不加外部认证能力。
* 本模块不证明 provider 的**部署真实性**与鉴权策略：它只规定「拿不到可信身份就一律不满足」。
* 校验与发送之间**没有**原子围栏：本单元只保证"读到的那一行自洽且未被有效撤销"，
  不保证"从校验到发送这段时间没人撤销过"（合同第 2 节末条明示为非目标）。

时间口径
--------
入参时间必须是 **aware** `datetime`（naive 与 aware 混用一律拒），统一换算到 UTC 后比较；
`authenticated_at <= recorded_at <= now < expires_at`（该式**蕴含** `recorded_at < expires_at`，
故不另写一条永真分支）。库里按**naive-UTC** 存（与 `wps_sync_operation` 同一列型口径），
读回时按该约定补 `tzinfo`；若某方言返回了 aware 值，说明列型被改过 ⇒ 判为不自洽（fail-closed）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

from sqlalchemy.orm import Session

from src.adapters.wps.confirmation_record import (
    CONFIRMATION_KIND_DUPLICATE_CANDIDATE,
    CONFIRMATION_KIND_MODEL_RISK,
    EVENT_KIND_CONFIRM,
    EVENT_KIND_REVOKE,
    ConfirmationRecordStore,
    WpsConfirmationRecord,
)
from src.adapters.wps.errors import WpsDigestFieldNone
from src.adapters.wps.idempotency import (
    build_duplicate_candidate_key,
    canonical,
    canonical_json,
    digest_hex,
    normalize_identity_bytes,
    opaque_id_bytes,
)
from src.application.wps_confirmation_context import (
    ConfirmationSubject,
    ContextInvariantViolation,
    ContextUnavailable,
    build_confirmation_subject,
    confirmation_subject_digest,
)

#: 新模块自带的三个 domain tag：字段清单变更必须 bump 尾号，不得原地改序。
RECORD_DOMAIN_TAG = b"wps-confirm-record-v1"
RISK_LIST_DOMAIN_TAG = b"wps-confirm-risk-reasons-v1"
CANDIDATE_WRAP_DOMAIN_TAG = b"wps-confirm-candidate-binding-v1"

#: `record_digest` 的**有序**字段清单（版本的一部分）。NULL 与空串靠 `*_null` 标志位区分。
RECORD_FIELD_ORDER: tuple[str, ...] = (
    "event_kind",
    "record_id",
    "confirmation_kind",
    "subject_digest",
    "scope_json",
    "confirmation_policy_version",
    "risk_list_null",
    "risk_reasons_digest",
    "candidate_null",
    "candidate_key_digest",
    "actor_id",
    "actor_source",
    "authenticated_at",
    "recorded_at",
    "expires_at",
    "revokes_null",
    "revokes_record_id",
)

_HEX64_LEN = 64
_MAX_ACTOR_ID = 64
_MAX_ACTOR_SOURCE = 32
_MAX_POLICY_VERSION = 64
_MAX_COLUMN_CONFIG = 128
_MAX_RECORD_ID = 64

#: 12 段身份的**段名序**：与 `wps_confirmation_context.SUBJECT_SEGMENTS` 同源同序。
#: 本模块只做逐段取值与逐段报错定位，摘要口径仍由既有 `confirmation_subject_digest()` 持有。
SUBJECT_SEGMENT_NAMES: tuple[str, ...] = (
    "platform",
    "principal_id",
    "batch_id",
    "file_ref",
    "sheet_id",
    "judgment_run_id",
    "input_digest",
    "record_key",
    "op_kind",
    "operation_discriminator",
    "mapping_version",
    "payload_digest",
)


class ConfirmationRecordError(Exception):
    """本模块内部不变式被违反：不捕获、不降级、不返回哨兵值。"""


class SessionOwnershipViolation(ConfirmationRecordError):
    """借来的 Session 处于调用方的 new / dirty / deleted 状态：本模块拒绝在其上动 SQL。"""


class ConfirmationRecordInvariantViolation(ConfirmationRecordError):
    """值对象被手工构造成互相矛盾的形态（`__post_init__` 的拒收口径）。"""


class ConfirmationEventKind(StrEnum):
    CONFIRM = EVENT_KIND_CONFIRM
    REVOKE = EVENT_KIND_REVOKE


class ConfirmationDomain(StrEnum):
    """确认事件的**域**：风险类与候选类互斥，一条事件不能替另一类解锁。"""

    MODEL_RISK = CONFIRMATION_KIND_MODEL_RISK
    DUPLICATE_CANDIDATE = CONFIRMATION_KIND_DUPLICATE_CANDIDATE


class ConfirmationAction(StrEnum):
    RECORD_CONFIRM = "record_confirm"
    REVOKE_CONFIRM = "revoke_confirm"
    VERIFY_CONFIRM = "verify_confirm"


class PresentedRole(StrEnum):
    """`verify` 时正在复核的**存量**身份来自哪一类事件。"""

    CONFIRMED_BY = "confirmed_by"
    REVOKED_BY = "revoked_by"


class DenialCode(StrEnum):
    """provider 侧结论：拿不到可信身份 / 授权不覆盖。"""

    PROVIDER_UNAVAILABLE = "provider_unavailable"
    PROVIDER_DENIED = "provider_denied"
    PROVIDER_RAISED = "provider_raised"
    PROVIDER_RETURN_TYPE_INVALID = "provider_return_type_invalid"
    GRANT_ACTOR_INVALID = "grant_actor_invalid"
    GRANT_ACTION_MISMATCH = "grant_action_mismatch"
    GRANT_SCOPE_INVALID = "grant_scope_invalid"
    GRANT_SCOPE_NOT_COVERING = "grant_scope_not_covering"
    QUERY_SHAPE_INVALID = "query_shape_invalid"


class FailureCode(StrEnum):
    """本模块侧结论：绑定、时间、形状、存量数据不成立。"""

    SESSION_STATE_UNDETERMINED = "session_state_undetermined"
    SUBJECT_SEGMENT_TYPE_INVALID = "subject_segment_type_invalid"
    SUBJECT_SEGMENT_INCOMPLETE = "subject_segment_incomplete"
    SUBJECT_SEGMENT_SHAPE_INVALID = "subject_segment_shape_invalid"
    SUBJECT_REBUILD_MISMATCH = "subject_rebuild_mismatch"
    DOMAIN_TYPE_INVALID = "domain_type_invalid"
    SCOPE_INVALID = "scope_invalid"
    CONFIRMATION_POLICY_VERSION_INVALID = "confirmation_policy_version_invalid"
    RISK_REASONS_INVALID = "risk_reasons_invalid"
    CANDIDATE_BINDING_INVALID = "candidate_binding_invalid"
    DOMAIN_SHAPE_MISMATCH = "domain_shape_mismatch"
    RECORD_ID_INVALID = "record_id_invalid"
    REVOKES_RECORD_ID_INVALID = "revokes_record_id_invalid"
    TIME_VALUE_INVALID = "time_value_invalid"
    TIME_ORDER_VIOLATION = "time_order_violation"
    ACTOR_TRUST_UNVERIFIED = "actor_trust_unverified"
    CONFIRM_NOT_FOUND = "confirm_not_found"
    CONFIRM_ROW_CORRUPT = "confirm_row_corrupt"
    CONFIRM_DIGEST_MISMATCH = "confirm_digest_mismatch"
    CONFIRM_BINDING_MISMATCH = "confirm_binding_mismatch"
    CONFIRM_REVOKED = "confirm_revoked"
    CONFIRM_EXPIRED = "confirm_expired"
    CONFIRM_NOT_YET_RECORDED = "confirm_not_yet_recorded"
    REVOKE_SELF_REFERENCE = "revoke_self_reference"
    REVOKE_TARGET_MISSING = "revoke_target_missing"
    REVOKE_TARGET_NOT_CONFIRM = "revoke_target_not_confirm"
    REVOKE_TARGET_UNUSABLE = "revoke_target_unusable"
    REVOCATION_ROW_CORRUPT = "revocation_row_corrupt"
    REVOCATION_DIGEST_MISMATCH = "revocation_digest_mismatch"
    REVOCATION_BINDING_MISMATCH = "revocation_binding_mismatch"
    REVOCATION_TRUST_UNVERIFIED = "revocation_trust_unverified"


#: `BindingRejected.codes` 的**声明序**即返回序（与 M2 `_REASON_ORDER` 同口径）。
_BINDING_REJECT_ORDER: tuple[FailureCode, ...] = (
    FailureCode.SUBJECT_SEGMENT_TYPE_INVALID,
    FailureCode.SUBJECT_SEGMENT_INCOMPLETE,
    FailureCode.SUBJECT_SEGMENT_SHAPE_INVALID,
    FailureCode.SUBJECT_REBUILD_MISMATCH,
    FailureCode.DOMAIN_TYPE_INVALID,
    FailureCode.SCOPE_INVALID,
    FailureCode.CONFIRMATION_POLICY_VERSION_INVALID,
    FailureCode.RISK_REASONS_INVALID,
    FailureCode.CANDIDATE_BINDING_INVALID,
    FailureCode.DOMAIN_SHAPE_MISMATCH,
)


# ===========================================================================
# 值对象
# ===========================================================================


def _require_str(value: object, name: str, *, max_len: int) -> str:
    """严格字符串契约：非 `str`（含 `bool`、`None`）与空串一律拒，不做 `str()` 兜底。"""
    if not isinstance(value, str):
        raise ConfirmationRecordInvariantViolation(
            f"{name} 必须是 str：type={type(value).__name__} value={value!r}"
        )
    if not value:
        raise ConfirmationRecordInvariantViolation(f"{name} 不得为空串")
    if len(value) > max_len:
        raise ConfirmationRecordInvariantViolation(
            f"{name} 超出长度上限 {max_len}：len={len(value)}"
        )
    return value


def _as_utc(value: object, name: str) -> datetime:
    """入参时间必须是 aware `datetime`：naive 拒、`bool` 拒、非 datetime 拒，统一转 UTC。"""
    if isinstance(value, bool) or not isinstance(value, datetime):
        raise ConfirmationRecordInvariantViolation(
            f"{name} 必须是 datetime：type={type(value).__name__} value={value!r}"
        )
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ConfirmationRecordInvariantViolation(f"{name} 是 naive datetime：拒绝与 aware 混用")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class ConfirmationActor:
    """一次表态的行动者三元组。**只能**由 provider 构造；本模块不会自己合成它。"""

    actor_id: str
    actor_source: str
    authenticated_at: datetime

    def __post_init__(self) -> None:
        _require_str(self.actor_id, "actor_id", max_len=_MAX_ACTOR_ID)
        _require_str(self.actor_source, "actor_source", max_len=_MAX_ACTOR_SOURCE)
        object.__setattr__(
            self, "authenticated_at", _as_utc(self.authenticated_at, "authenticated_at")
        )


@dataclass(frozen=True, slots=True)
class CandidateBinding:
    """重复候选绑定的**四项**规范化输入：批号值、包号值、候选列配置、候选列解析策略版本。

    前两项进既有的 `build_duplicate_candidate_key()`（真实候选键摘要，权威编码不改），
    后两项作为本模块 `CANDIDATE_WRAP_DOMAIN_TAG` 的额外字段一并纳入摘要。
    """

    batch_value: str
    package_value: str
    column_config: str
    candidate_policy_version: str

    def __post_init__(self) -> None:
        _require_str(self.batch_value, "candidate.batch_value", max_len=1 << 20)
        _require_str(self.package_value, "candidate.package_value", max_len=1 << 20)
        _require_str(self.column_config, "candidate.column_config", max_len=_MAX_COLUMN_CONFIG)
        _require_str(
            self.candidate_policy_version,
            "candidate.candidate_policy_version",
            max_len=_MAX_POLICY_VERSION,
        )


@dataclass(frozen=True, slots=True)
class ConfirmationBinding:
    """一条事件的**完整绑定**：12 段身份 + 域 + scope + 确认策略版本 + 风险或候选。"""

    subject: ConfirmationSubject
    domain: ConfirmationDomain
    scope: frozenset[str]
    confirmation_policy_version: str
    risk_reasons: tuple[str, ...]
    candidate: CandidateBinding | None

    def __post_init__(self) -> None:
        if not isinstance(self.domain, ConfirmationDomain):
            raise ConfirmationRecordInvariantViolation(f"domain 不是枚举成员：{self.domain!r}")
        if not isinstance(self.scope, frozenset) or not self.scope:
            raise ConfirmationRecordInvariantViolation(
                f"scope 必须是非空 frozenset：{self.scope!r}"
            )
        for item in sorted(self.scope):
            if not isinstance(item, str) or not item:
                raise ConfirmationRecordInvariantViolation(f"scope 含非串或空项：{item!r}")
        _require_str(
            self.confirmation_policy_version,
            "confirmation_policy_version",
            max_len=_MAX_POLICY_VERSION,
        )
        if not isinstance(self.risk_reasons, tuple):
            raise ConfirmationRecordInvariantViolation(
                f"risk_reasons 必须是 tuple：{type(self.risk_reasons).__name__}"
            )
        for item in self.risk_reasons:
            _require_str(item, "risk_reasons 项", max_len=1 << 16)
        if self.candidate is not None and not isinstance(self.candidate, CandidateBinding):
            raise ConfirmationRecordInvariantViolation(
                f"candidate 必须是 CandidateBinding 或 None：{self.candidate!r}"
            )
        if self.domain is ConfirmationDomain.MODEL_RISK:
            if not self.risk_reasons or self.candidate is not None:
                raise ConfirmationRecordInvariantViolation(
                    "MODEL_RISK 必须带非空风险清单且不得带候选绑定"
                )
        elif self.risk_reasons or self.candidate is None:
            raise ConfirmationRecordInvariantViolation(
                "DUPLICATE_CANDIDATE 必须带候选绑定且不得带风险清单"
            )


@dataclass(frozen=True, slots=True)
class BindingRejected:
    """`build_confirmation_binding()` 的失败返回：多因一次给全，按声明序去重排列。"""

    codes: tuple[FailureCode, ...]
    detail: str

    def __post_init__(self) -> None:
        if not self.codes:
            raise ConfirmationRecordInvariantViolation("拒绝结果不得没有原因")
        if any(not isinstance(item, FailureCode) for item in self.codes):
            raise ConfirmationRecordInvariantViolation(f"codes 含枚举外值：{self.codes!r}")
        if len(set(self.codes)) != len(self.codes):
            raise ConfirmationRecordInvariantViolation(f"codes 有重复：{self.codes!r}")
        expected = tuple(
            _BINDING_REJECT_ORDER[index]
            for index in sorted(_BINDING_REJECT_ORDER.index(item) for item in self.codes)
        )
        if tuple(self.codes) != expected:
            raise ConfirmationRecordInvariantViolation("codes 未按声明序")
        _require_str(self.detail, "BindingRejected.detail", max_len=1 << 20)


@dataclass(frozen=True, slots=True)
class RecordResult:
    """record / revoke 的结果。`written=False` ⇒ 一行都没落（未 add、未 flush）。"""

    written: bool
    record_id: str
    record_digest: str
    code: FailureCode | DenialCode | None
    detail: str

    def __post_init__(self) -> None:
        if not isinstance(self.written, bool):
            raise ConfirmationRecordInvariantViolation(
                f"written 必须是 bool：type={type(self.written).__name__} value={self.written!r}"
            )
        if self.written:
            if self.code is not None or self.record_digest == "" or self.record_id == "":
                raise ConfirmationRecordInvariantViolation("written=True 却带失败码或空摘要")
        else:
            if self.record_digest != "" or self.record_id != "":
                raise ConfirmationRecordInvariantViolation("written=False 却回显了 id 或摘要")
            if not isinstance(self.code, (FailureCode, DenialCode)):
                raise ConfirmationRecordInvariantViolation(
                    f"written=False 必须给出失败码：{self.code!r}"
                )
        _require_str(self.detail, "RecordResult.detail", max_len=1 << 20)


@dataclass(frozen=True, slots=True)
class VerificationResult:
    """`verify_confirmation()` 的**独立**返回体。

    与 `SyncRequestConfirmationFields` 无任何关系：本模块不 import 它、不构造它，
    更不会给出 `(True, True, ref)` 这种放行三元组。`satisfied=False` 时 `confirmation_ref`
    必为空串（合同第 1 节末条）。
    """

    satisfied: bool
    confirmation_ref: str
    code: FailureCode | DenialCode | None
    detail: str

    def __post_init__(self) -> None:
        if not isinstance(self.satisfied, bool):
            raise ConfirmationRecordInvariantViolation(
                f"satisfied 必须是 bool：type={type(self.satisfied).__name__}"
            )
        if self.satisfied:
            if self.code is not None:
                raise ConfirmationRecordInvariantViolation("satisfied=True 却带失败码")
            _require_str(self.confirmation_ref, "confirmation_ref", max_len=_MAX_RECORD_ID)
        else:
            if self.confirmation_ref != "":
                raise ConfirmationRecordInvariantViolation("satisfied=False 却给出非空 ref")
            if not isinstance(self.code, (FailureCode, DenialCode)):
                raise ConfirmationRecordInvariantViolation(
                    f"satisfied=False 必须给出失败码：{self.code!r}"
                )
        _require_str(self.detail, "VerificationResult.detail", max_len=1 << 20)


# ===========================================================================
# provider 协议与内置默认拒绝实现
# ===========================================================================


@dataclass(frozen=True, slots=True)
class AuthorizationQuery:
    """本模块向 provider 提的问题。**不含**任何调用方自报的 actor 字符串。"""

    action: ConfirmationAction
    domain: ConfirmationDomain
    subject_digest: str
    scope: frozenset[str]
    presented: ConfirmationActor | None
    presented_role: PresentedRole | None
    now: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.action, ConfirmationAction):
            raise ConfirmationRecordInvariantViolation(f"action 不是枚举成员：{self.action!r}")
        if not isinstance(self.domain, ConfirmationDomain):
            raise ConfirmationRecordInvariantViolation(f"domain 不是枚举成员：{self.domain!r}")
        _require_hex64(self.subject_digest, "AuthorizationQuery.subject_digest")
        if not isinstance(self.scope, frozenset) or not self.scope:
            raise ConfirmationRecordInvariantViolation("AuthorizationQuery.scope 必须非空")
        if self.action is ConfirmationAction.VERIFY_CONFIRM:
            if not isinstance(self.presented, ConfirmationActor) or not isinstance(
                self.presented_role, PresentedRole
            ):
                raise ConfirmationRecordInvariantViolation(
                    "VERIFY_CONFIRM 必须带上被复核的存量身份与其角色"
                )
        elif self.presented is not None or self.presented_role is not None:
            raise ConfirmationRecordInvariantViolation(
                "非 VERIFY_CONFIRM 不得携带被复核身份：存量 actor 不是本次动作的权限证明"
            )
        object.__setattr__(self, "now", _as_utc(self.now, "AuthorizationQuery.now"))


@dataclass(frozen=True, slots=True)
class AuthorizationGrant:
    """provider 的许可：给出 actor，并**声明**它被授权做哪个动作、覆盖哪些 scope。"""

    actor: ConfirmationActor
    authorized_action: ConfirmationAction
    authorized_scope: frozenset[str]

    def __post_init__(self) -> None:
        if not isinstance(self.actor, ConfirmationActor):
            raise ConfirmationRecordInvariantViolation(f"grant.actor 类型不对：{self.actor!r}")
        if not isinstance(self.authorized_action, ConfirmationAction):
            raise ConfirmationRecordInvariantViolation(
                f"grant.authorized_action 不是枚举成员：{self.authorized_action!r}"
            )
        if not isinstance(self.authorized_scope, frozenset) or not self.authorized_scope:
            raise ConfirmationRecordInvariantViolation(
                "grant.authorized_scope 必须是非空 frozenset"
            )
        for item in sorted(self.authorized_scope):
            if not isinstance(item, str) or not item:
                raise ConfirmationRecordInvariantViolation(
                    f"grant.authorized_scope 含非串或空项：{item!r}"
                )


@dataclass(frozen=True, slots=True)
class AuthorizationDenial:
    code: DenialCode
    detail: str

    def __post_init__(self) -> None:
        if not isinstance(self.code, DenialCode):
            raise ConfirmationRecordInvariantViolation(f"denial.code 不是枚举成员：{self.code!r}")
        _require_str(self.detail, "AuthorizationDenial.detail", max_len=1 << 20)


AuthorizationDecision = AuthorizationGrant | AuthorizationDenial


class ActorProvider(Protocol):
    """身份与作用域的唯一来源。**实现方必须自己**保证身份真实；本模块只负责 fail-closed。"""

    def authorize(self, query: AuthorizationQuery) -> AuthorizationDecision: ...


class UnverifiedActorProvider:
    """内置唯一 provider：**恒不可用**。

    本类不读环境变量、不读命令行参数、不取本机用户名、不看 `getpass`，也不接受任何
    "调用方顺手给一个 actor_id" 的兜底。它的存在只为了让"默认配置 = 什么都不许"成为
    可测事实：任何动作经它一律 `PROVIDER_UNAVAILABLE` ⇒ 零 INSERT、校验不满足。
    真实认证与角色授权是**另单**能力，不由本单元冒充（合同第 3 节第 3 条）。
    """

    def authorize(self, query: AuthorizationQuery) -> AuthorizationDecision:
        return AuthorizationDenial(
            DenialCode.PROVIDER_UNAVAILABLE,
            f"本部署未接入可信身份来源：action={query.action.value} 一律 fail-closed",
        )


def _require_hex64(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise ConfirmationRecordInvariantViolation(f"{name} 必须是 str：{type(value).__name__}")
    if len(value) != _HEX64_LEN:
        raise ConfirmationRecordInvariantViolation(f"{name} 长度必须是 64：len={len(value)}")
    if any(ch not in "0123456789abcdef" for ch in value):
        raise ConfirmationRecordInvariantViolation(f"{name} 必须是小写十六进制")
    return value


def _authorize(
    provider: ActorProvider, query: AuthorizationQuery
) -> tuple[AuthorizationGrant | None, DenialCode | None, str]:
    """向 provider 取结论，并把**一切**异常形态收敛成拒绝（绝不兜底合成 actor）。

    返回值是 `(grant, denial_code, detail)`：三者互斥 —— 有 grant 时后两项为 `None`。
    这里刻意捕获 `Exception`：provider 是外部实现，它抛错**不得**变成"当作已授权"。
    捕获范围仅限这一次调用，本模块自身的不变式异常不在此路径上。
    """
    try:
        decision = provider.authorize(query)
    except Exception as exc:  # noqa: BLE001 —— 外部 provider 抛错必须收敛为拒绝
        return None, DenialCode.PROVIDER_RAISED, f"provider 抛错：{type(exc).__name__}: {exc}"
    if isinstance(decision, AuthorizationDenial):
        return None, decision.code, decision.detail
    if not isinstance(decision, AuthorizationGrant):
        return (
            None,
            DenialCode.PROVIDER_RETURN_TYPE_INVALID,
            f"provider 返回类型：{type(decision).__name__}",
        )
    if not isinstance(decision.actor, ConfirmationActor):
        return (
            None,
            DenialCode.GRANT_ACTOR_INVALID,
            f"grant.actor 类型：{type(decision.actor).__name__}",
        )
    if decision.authorized_action is not query.action:
        return (
            None,
            DenialCode.GRANT_ACTION_MISMATCH,
            f"授权动作 {decision.authorized_action.value} 与请求 {query.action.value} 不一致",
        )
    if not decision.authorized_scope.issuperset(query.scope):
        return (
            None,
            DenialCode.GRANT_SCOPE_NOT_COVERING,
            f"授权作用域未覆盖请求 scope：缺少 {sorted(query.scope - decision.authorized_scope)}",
        )
    return decision, None, ""


# ===========================================================================
# 摘要：全部走 idempotency 的唯一权威编码（LPF），不新拼分隔符
# ===========================================================================


def _fields_in_order(
    values: Mapping[str, bytes], order: tuple[str, ...], tag: bytes
) -> list[bytes]:
    missing = [name for name in order if name not in values]
    unknown = sorted(name for name in values if name not in order)
    if missing or unknown:
        raise ConfirmationRecordInvariantViolation(
            f"{tag!r} 字段清单不符：missing={missing} unknown={unknown}（改字段须 bump tag）"
        )
    return [values[name] for name in order]


def _utc_stamp(value: datetime) -> bytes:
    return opaque_id_bytes(value.astimezone(UTC).isoformat())


def risk_reasons_digest(reasons: tuple[str, ...]) -> str:
    """风险清单摘要：**逐项长度前缀、保留原序**，并先纳入项数（空清单不调用它）。"""
    if not reasons:
        raise ConfirmationRecordInvariantViolation(
            "风险清单摘要不接受空清单：MODEL_RISK 必须有明确摘要"
        )
    fields = [normalize_identity_bytes(str(len(reasons)))]
    fields.extend(normalize_identity_bytes(item) for item in reasons)
    return digest_hex(canonical(RISK_LIST_DOMAIN_TAG, fields))


def candidate_key_digest(subject: ConfirmationSubject, candidate: CandidateBinding) -> str:
    """候选摘要：先用**既有权威编码**算真实候选键，再把列配置 / 解析策略版本纳入。"""
    inner = build_duplicate_candidate_key(
        file_ref=subject.file_ref,
        sheet_id=subject.sheet_id,
        batch_value=candidate.batch_value,
        package_value=candidate.package_value,
    )
    fields = [
        opaque_id_bytes(inner),
        normalize_identity_bytes(candidate.column_config),
        normalize_identity_bytes(candidate.candidate_policy_version),
    ]
    return digest_hex(canonical(CANDIDATE_WRAP_DOMAIN_TAG, fields))


def _record_digest(
    *,
    event_kind: ConfirmationEventKind,
    record_id: str,
    binding_digests: _BindingDigests,
    actor: ConfirmationActor,
    recorded_at: datetime,
    expires_at: datetime,
    revokes_record_id: str | None,
) -> str:
    values: dict[str, bytes] = {
        "event_kind": normalize_identity_bytes(event_kind.value),
        "record_id": opaque_id_bytes(record_id),
        "confirmation_kind": normalize_identity_bytes(binding_digests.domain.value),
        "subject_digest": opaque_id_bytes(binding_digests.subject_digest),
        "scope_json": opaque_id_bytes(binding_digests.scope_json),
        "confirmation_policy_version": normalize_identity_bytes(
            binding_digests.confirmation_policy_version
        ),
        "risk_list_null": b"1" if binding_digests.risk_reasons_digest is None else b"0",
        "risk_reasons_digest": opaque_id_bytes(binding_digests.risk_reasons_digest or ""),
        "candidate_null": b"1" if binding_digests.candidate_key_digest is None else b"0",
        "candidate_key_digest": opaque_id_bytes(binding_digests.candidate_key_digest or ""),
        "actor_id": normalize_identity_bytes(actor.actor_id),
        "actor_source": normalize_identity_bytes(actor.actor_source),
        "authenticated_at": _utc_stamp(actor.authenticated_at),
        "recorded_at": _utc_stamp(recorded_at),
        "expires_at": _utc_stamp(expires_at),
        "revokes_null": b"1" if revokes_record_id is None else b"0",
        "revokes_record_id": opaque_id_bytes(revokes_record_id or ""),
    }
    return digest_hex(
        canonical(
            RECORD_DOMAIN_TAG, _fields_in_order(values, RECORD_FIELD_ORDER, RECORD_DOMAIN_TAG)
        )
    )


@dataclass(frozen=True, slots=True)
class _BindingDigests:
    """绑定算完之后的四个派生值：一次算好，record / verify 共用同一份口径。"""

    domain: ConfirmationDomain
    subject_digest: str
    scope_json: str
    confirmation_policy_version: str
    risk_reasons_digest: str | None
    candidate_key_digest: str | None


def _binding_digests(binding: ConfirmationBinding) -> _BindingDigests:
    subject_digest = confirmation_subject_digest(binding.subject)
    scope_json = canonical_json(sorted(binding.scope))
    risk = (
        risk_reasons_digest(binding.risk_reasons)
        if binding.domain is ConfirmationDomain.MODEL_RISK
        else None
    )
    candidate = (
        candidate_key_digest(binding.subject, binding.candidate)
        if binding.candidate is not None
        else None
    )
    return _BindingDigests(
        domain=binding.domain,
        subject_digest=subject_digest,
        scope_json=scope_json,
        confirmation_policy_version=binding.confirmation_policy_version,
        risk_reasons_digest=risk,
        candidate_key_digest=candidate,
    )


# ===========================================================================
# 绑定装配
# ===========================================================================


def build_confirmation_binding(
    *,
    subject: ConfirmationSubject,
    domain: ConfirmationDomain,
    scope: frozenset[str],
    confirmation_policy_version: str,
    risk_reasons: tuple[str, ...] = (),
    candidate: CandidateBinding | None = None,
) -> ConfirmationBinding | BindingRejected:
    """装配完整绑定：12 段交回既有校验器，域与载荷形状互斥，多因一次给全。"""
    codes: list[FailureCode] = []
    details: list[str] = []

    segment_values = (
        subject.platform,
        subject.principal_id,
        subject.batch_id,
        subject.file_ref,
        subject.sheet_id,
        subject.judgment_run_id,
        subject.input_digest,
        subject.record_key,
        subject.op_kind,
        subject.operation_discriminator,
        subject.mapping_version,
        subject.payload_digest,
    )
    bad_types = [
        name
        for name, value in zip(SUBJECT_SEGMENT_NAMES, segment_values, strict=True)
        if not isinstance(value, str)
    ]
    if bad_types:
        codes.append(FailureCode.SUBJECT_SEGMENT_TYPE_INVALID)
        details.append(f"段类型非 str：{bad_types}")

    rebuilt: object = None
    if not bad_types:
        rebuilt = build_confirmation_subject(
            platform=subject.platform,
            principal_id=subject.principal_id,
            batch_id=subject.batch_id,
            file_ref=subject.file_ref,
            sheet_id=subject.sheet_id,
            judgment_run_id=subject.judgment_run_id,
            input_digest=subject.input_digest,
            record_key=subject.record_key,
            op_kind=subject.op_kind,
            operation_discriminator=subject.operation_discriminator,
            mapping_version=subject.mapping_version,
            payload_digest=subject.payload_digest,
        )
        if isinstance(rebuilt, ContextUnavailable):
            for reason in rebuilt.reasons:
                if reason.value == "subject_incomplete":
                    codes.append(FailureCode.SUBJECT_SEGMENT_INCOMPLETE)
                elif reason.value == "subject_segment_shape_invalid":
                    codes.append(FailureCode.SUBJECT_SEGMENT_SHAPE_INVALID)
                details.append(f"subject：{reason.value}|{rebuilt.detail}")
        elif rebuilt != subject:
            codes.append(FailureCode.SUBJECT_REBUILD_MISMATCH)
            details.append("subject 与既有校验器重建结果不一致：不得静默归一")

    if not isinstance(domain, ConfirmationDomain):
        codes.append(FailureCode.DOMAIN_TYPE_INVALID)
        details.append(f"domain 不是枚举成员：{domain!r}")

    if not isinstance(scope, frozenset) or not scope:
        codes.append(FailureCode.SCOPE_INVALID)
        details.append(f"scope 必须是非空 frozenset：{scope!r}")
    elif any(not isinstance(item, str) or not item for item in scope):
        codes.append(FailureCode.SCOPE_INVALID)
        details.append("scope 含非串或空项")

    if not isinstance(confirmation_policy_version, str) or not confirmation_policy_version:
        codes.append(FailureCode.CONFIRMATION_POLICY_VERSION_INVALID)
        details.append("confirmation_policy_version 必须是非空 str")
    elif len(confirmation_policy_version) > _MAX_POLICY_VERSION:
        codes.append(FailureCode.CONFIRMATION_POLICY_VERSION_INVALID)
        details.append(f"confirmation_policy_version 超长：{len(confirmation_policy_version)}")

    if isinstance(risk_reasons, tuple) and any(
        not isinstance(item, str) or not item for item in risk_reasons
    ):
        codes.append(FailureCode.RISK_REASONS_INVALID)
        details.append("risk_reasons 含非串或空项")

    candidate_invalid = False
    if candidate is not None:
        try:
            CandidateBinding(
                batch_value=candidate.batch_value,
                package_value=candidate.package_value,
                column_config=candidate.column_config,
                candidate_policy_version=candidate.candidate_policy_version,
            )
        except ConfirmationRecordInvariantViolation as exc:
            candidate_invalid = True
            codes.append(FailureCode.CANDIDATE_BINDING_INVALID)
            details.append(f"candidate：{exc}")

    if isinstance(domain, ConfirmationDomain) and not bad_types and not candidate_invalid:
        if domain is ConfirmationDomain.MODEL_RISK and (
            not isinstance(risk_reasons, tuple) or not risk_reasons or candidate is not None
        ):
            codes.append(FailureCode.DOMAIN_SHAPE_MISMATCH)
            details.append("MODEL_RISK 需要非空风险清单且 candidate 必须为 None")
        elif domain is ConfirmationDomain.DUPLICATE_CANDIDATE and (
            risk_reasons or candidate is None
        ):
            codes.append(FailureCode.DOMAIN_SHAPE_MISMATCH)
            details.append("DUPLICATE_CANDIDATE 需要 candidate 且风险清单必须为空")

    if codes:
        ordered = sorted(dict.fromkeys(codes), key=_BINDING_REJECT_ORDER.index)
        return BindingRejected(codes=tuple(ordered), detail="；".join(details))
    return ConfirmationBinding(
        subject=subject,
        domain=domain,
        scope=scope,
        confirmation_policy_version=confirmation_policy_version,
        risk_reasons=risk_reasons,
        candidate=candidate,
    )


# ===========================================================================
# Session 所有权
# ===========================================================================


def _require_borrowed_session(session: object) -> Session:
    """拒绝在调用方尚未处理的 new / dirty / deleted 状态上动 SQL。

    读这三个集合**不发 SQL**（它们是 identity map 里的内存视图），因此"脏 Session 拒绝
    ⇒ 零 SQL"是可实测的，不是纸面承诺。
    """
    if not isinstance(session, Session):
        raise SessionOwnershipViolation(
            f"session 必须是 sqlalchemy.orm.Session：{type(session).__name__}"
        )
    pending = {
        "new": tuple(repr(item) for item in session.new),
        "dirty": tuple(repr(item) for item in session.dirty),
        "deleted": tuple(repr(item) for item in session.deleted),
    }
    offenders = {name: items for name, items in pending.items() if items}
    if offenders:
        counts = {name: len(items) for name, items in offenders.items()}
        raise SessionOwnershipViolation(
            f"借来的 Session 带有调用方的待处理对象：{counts}；"
            "本模块不替他人 flush、不 rollback、不 close"
        )
    return session


# ===========================================================================
# 时间链
# ===========================================================================


def _time_violation(
    *,
    authenticated_at: datetime,
    recorded_at: datetime,
    expires_at: datetime,
    now: datetime,
) -> FailureCode | None:
    """`authenticated_at <= recorded_at <= now < expires_at`。不满足给出可定位的码。"""
    if authenticated_at > recorded_at:
        return FailureCode.TIME_ORDER_VIOLATION
    if recorded_at > now:
        return FailureCode.CONFIRM_NOT_YET_RECORDED
    if now >= expires_at:
        return FailureCode.CONFIRM_EXPIRED
    return None


# ===========================================================================
# 行 ⇄ 快照
# ===========================================================================


@dataclass(frozen=True, slots=True)
class _StoredEvent:
    """一行读回后的**自洽快照**：字段取自库，值不代表真实，只代表"库里写着这些"。"""

    record_id: str
    event_kind: ConfirmationEventKind
    subject: ConfirmationSubject
    domain: ConfirmationDomain
    digests: _BindingDigests
    risk_reasons: tuple[str, ...]
    candidate: CandidateBinding | None
    actor: ConfirmationActor
    recorded_at: datetime
    expires_at: datetime
    revokes_record_id: str | None
    record_digest: str


def _row_shape_violation(row: WpsConfirmationRecord, event_kind: ConfirmationEventKind) -> str:
    """形状**双验**：DB CHECK 之外的第二道，专防"库被人直接改过"或方言没执行 CHECK。

    只看列的 NULL / 非 NULL 组合与取值域，不看内容规范与否（那由后续解析负责）。
    返回空串表示自洽。
    """
    if event_kind is ConfirmationEventKind.CONFIRM:
        if row.revokes_record_id is not None:
            return f"CONFIRM 却带 revokes_record_id={row.revokes_record_id!r}"
    elif not isinstance(row.revokes_record_id, str) or not row.revokes_record_id:
        return f"REVOKE 却缺 revokes_record_id：{row.revokes_record_id!r}"
    has_risk = row.risk_reasons_json is not None or row.risk_reasons_digest is not None
    has_candidate = any(
        value is not None
        for value in (
            row.candidate_key_digest,
            row.candidate_batch_value,
            row.candidate_package_value,
            row.candidate_column_config,
            row.candidate_policy_version,
        )
    )
    if row.confirmation_kind == CONFIRMATION_KIND_MODEL_RISK:
        if not has_risk or has_candidate:
            return "MODEL_RISK 需要风险清单且不得带候选绑定"
    elif row.confirmation_kind == CONFIRMATION_KIND_DUPLICATE_CANDIDATE:
        if has_risk or not has_candidate:
            return "DUPLICATE_CANDIDATE 需要候选绑定且不得带风险清单"
    else:
        return f"confirmation_kind 取值域外：{row.confirmation_kind!r}"
    return ""


def _row_to_event(
    row: WpsConfirmationRecord,
    *,
    corrupt: FailureCode,
    digest_mismatch: FailureCode,
) -> tuple[_StoredEvent | None, FailureCode | None, str]:
    """把 ORM 行读成快照；任何坏形状 ⇒ `(None, code, detail)`，不猜、不补默认。

    `corrupt` / `digest_mismatch` 由调用方按**行的身份**给：确认行报确认码，
    撤销行报撤销码 —— 同一处解析逻辑不得把所有坏行都说成"确认坏了"。
    """
    try:
        event_kind = ConfirmationEventKind(row.event_kind)
    except ValueError:
        return None, corrupt, f"event_kind 取值域外：{row.event_kind!r}"
    try:
        domain = ConfirmationDomain(row.confirmation_kind)
    except ValueError:
        return None, corrupt, f"confirmation_kind 取值域外：{row.confirmation_kind!r}"
    reason = _row_shape_violation(row, event_kind)
    if reason:
        return None, corrupt, reason
    subject = ConfirmationSubject(
        platform=row.platform,
        principal_id=row.principal_id,
        batch_id=row.batch_id,
        file_ref=row.file_ref,
        sheet_id=row.sheet_id,
        judgment_run_id=row.judgment_run_id,
        input_digest=row.input_digest,
        record_key=row.record_key,
        op_kind=row.op_kind,
        operation_discriminator=row.operation_discriminator,
        mapping_version=row.mapping_version,
        payload_digest=row.payload_digest,
    )
    bad_segment = next(
        (
            name
            for name, value in zip(SUBJECT_SEGMENT_NAMES, _subject_values(subject), strict=True)
            if not isinstance(value, str) or not value
        ),
        None,
    )
    if bad_segment is not None:
        return None, corrupt, f"身份段坏：{bad_segment}"
    try:
        subject_digest = confirmation_subject_digest(subject)
    except (ContextInvariantViolation, WpsDigestFieldNone, TypeError) as exc:
        return None, corrupt, f"身份段无法复算摘要：{type(exc).__name__}: {exc}"
    if subject_digest != row.subject_digest:
        return (
            None,
            corrupt,
            (
                f"subject_digest 与 12 段不自洽：期望 {subject_digest[:16]}… "
                f"实得 {str(row.subject_digest)[:16]}…"
            ),
        )
    try:
        # 只做校验：scope_json 必须是「排序 + 确定性 JSON」的无重复字符串数组。
        # 摘要与比较都用 `scope_json` 原文（规范化后两者等价），故此处丢弃解析结果。
        _parse_string_set(row.scope_json, require_canonical=True)
    except (ConfirmationRecordError, ValueError, TypeError) as exc:
        return None, corrupt, f"scope_json 坏：{exc}"
    try:
        _require_str(
            row.confirmation_policy_version, "confirmation_policy_version", max_len=1 << 16
        )
        risk_reasons = (
            () if row.risk_reasons_json is None else _parse_string_tuple(row.risk_reasons_json)
        )
        candidate = None
        if row.candidate_key_digest is not None:
            if (
                row.candidate_batch_value is None
                or row.candidate_package_value is None
                or row.candidate_column_config is None
                or row.candidate_policy_version is None
            ):
                raise ConfirmationRecordError("候选绑定四项不全却带候选摘要")
            candidate = CandidateBinding(
                batch_value=row.candidate_batch_value,
                package_value=row.candidate_package_value,
                column_config=row.candidate_column_config,
                candidate_policy_version=row.candidate_policy_version,
            )
        digests = _BindingDigests(
            domain=domain,
            subject_digest=subject_digest,
            scope_json=row.scope_json,
            confirmation_policy_version=row.confirmation_policy_version,
            risk_reasons_digest=row.risk_reasons_digest,
            candidate_key_digest=row.candidate_key_digest,
        )
        digests = _recheck_binding_digests(digests, subject, risk_reasons, candidate)
        actor = ConfirmationActor(
            actor_id=row.actor_id,
            actor_source=row.actor_source,
            authenticated_at=_stored_to_utc(row.authenticated_at),
        )
        recorded_at = _stored_to_utc(row.recorded_at)
        expires_at = _stored_to_utc(row.expires_at)
        _require_hex64(row.record_digest, "record_digest")
    except (ConfirmationRecordError, WpsDigestFieldNone, ValueError, TypeError) as exc:
        return None, corrupt, f"行字段坏：{type(exc).__name__}: {exc}"
    event = _StoredEvent(
        record_id=row.record_id,
        event_kind=event_kind,
        subject=subject,
        domain=domain,
        digests=digests,
        risk_reasons=risk_reasons,
        candidate=candidate,
        actor=actor,
        recorded_at=recorded_at,
        expires_at=expires_at,
        revokes_record_id=row.revokes_record_id,
        record_digest=row.record_digest,
    )
    try:
        recomputed = _record_digest(
            event_kind=event_kind,
            record_id=row.record_id,
            binding_digests=digests,
            actor=actor,
            recorded_at=recorded_at,
            expires_at=expires_at,
            revokes_record_id=row.revokes_record_id,
        )
    except (ConfirmationRecordError, WpsDigestFieldNone, TypeError) as exc:
        return None, corrupt, f"摘要无法复算：{type(exc).__name__}: {exc}"
    if recomputed != event.record_digest:
        return (
            None,
            digest_mismatch,
            f"record_digest 与整行不自洽：期望 {recomputed[:16]}… 实得 {event.record_digest[:16]}…",
        )
    return event, None, ""


def _recheck_binding_digests(
    digests: _BindingDigests,
    subject: ConfirmationSubject,
    risk_reasons: tuple[str, ...],
    candidate: CandidateBinding | None,
) -> _BindingDigests:
    """库里存的两个派生摘要必须能从**同行字段**重算出来，否则该行不自洽。"""
    expected_risk = None if risk_reasons == () else risk_reasons_digest(risk_reasons)
    if digests.risk_reasons_digest != expected_risk:
        raise ConfirmationRecordInvariantViolation(
            f"risk_reasons_digest 与风险清单不自洽：期望 {expected_risk} "
            f"实得 {digests.risk_reasons_digest}"
        )
    if candidate is not None:
        expected_candidate = candidate_key_digest(subject, candidate)
        if digests.candidate_key_digest != expected_candidate:
            raise ConfirmationRecordInvariantViolation(
                f"candidate_key_digest 与候选绑定不自洽：期望 {expected_candidate} "
                f"实得 {digests.candidate_key_digest}"
            )
    elif digests.candidate_key_digest is not None:
        raise ConfirmationRecordInvariantViolation("候选摘要非空却缺候选绑定四项")
    return digests


def _stored_to_utc(value: object) -> datetime:
    if isinstance(value, bool) or not isinstance(value, datetime):
        raise ConfirmationRecordInvariantViolation(
            f"时间列类型坏：type={type(value).__name__} value={value!r}"
        )
    if value.tzinfo is not None and value.tzinfo.utcoffset(value) is not None:
        raise ConfirmationRecordInvariantViolation(
            "时间列返回了 aware 值：底层列型已被改动（本单元只写 naive-UTC），判为不自洽"
        )
    return value.replace(tzinfo=UTC)


def _parse_string_set(text: str, *, require_canonical: bool) -> frozenset[str]:
    items = list(_parse_string_tuple(text))
    if len(set(items)) != len(items):
        raise ConfirmationRecordError(f"scope 有重复项：{items!r}")
    if require_canonical and canonical_json(sorted(items)) != text:
        raise ConfirmationRecordError("scope_json 不是规范形（排序 + 确定性 JSON）")
    return frozenset(items)


def _parse_string_tuple(text: str) -> tuple[str, ...]:
    loaded: object = json.loads(text)
    if not isinstance(loaded, list):
        raise ConfirmationRecordError(f"顶层不是数组：{type(loaded).__name__}")
    items: list[str] = []
    for raw in loaded:
        if not isinstance(raw, str) or not raw:
            raise ConfirmationRecordError(f"数组项非串或空：{raw!r}")
        items.append(raw)
    if not items:
        raise ConfirmationRecordError("数组不得为空：空集合用 NULL 列表示，不用空数组冒充")
    return tuple(items)


def _subject_values(subject: ConfirmationSubject) -> tuple[str, ...]:
    return (
        subject.platform,
        subject.principal_id,
        subject.batch_id,
        subject.file_ref,
        subject.sheet_id,
        subject.judgment_run_id,
        subject.input_digest,
        subject.record_key,
        subject.op_kind,
        subject.operation_discriminator,
        subject.mapping_version,
        subject.payload_digest,
    )


# ===========================================================================
# 落库前的列宽核对与规范化
# ===========================================================================


def _naive_utc(value: datetime) -> datetime:
    """按本单元的存储约定写 **naive-UTC**：与 `wps_sync_operation` 同一列型口径。

    读回时由 `_stored_to_utc()` 补回 `tzinfo=UTC`；若某方言返回了 aware 值，说明列型被
    改动 ⇒ 判为不自洽（fail-closed），不静默兼容两种口径。
    """
    return value.astimezone(UTC).replace(tzinfo=None)


def _assert_columns_fit(row: WpsConfirmationRecord) -> None:
    """逐列核对 `String(n)` 宽度：宁可**拒写**，也不让方言静默截断参与摘要的字段。

    抛异常发生在 `add` / `flush` **之前** ⇒ 零 INSERT 成立。
    """
    offenders: list[str] = []
    for column in WpsConfirmationRecord.__table__.columns:
        value = getattr(row, column.name, None)
        length = getattr(column.type, "length", None)
        if length is not None and isinstance(value, str) and len(value) > length:
            offenders.append(f"{column.name}({len(value)}>{length})")
    if offenders:
        raise ConfirmationRecordInvariantViolation(f"值超出列宽，拒写：{offenders}")


# ===========================================================================
# 绑定与摘要的入口再核验
# ===========================================================================


def _resolve_binding(
    binding: ConfirmationBinding | BindingRejected,
) -> tuple[ConfirmationBinding | None, FailureCode | None, str]:
    """入口对绑定的**再核验**：值对象可能被手工构造，摘要前再过一次既有校验器。

    `BindingRejected` 直接透传其**声明序第一项**作为返回码（多因仍完整留在 `detail` 里），
    于是"绑定不成立"这一事实不需要调用方额外读第二处。
    """
    if isinstance(binding, BindingRejected):
        return None, binding.codes[0], f"绑定已被拒绝：{binding.detail}"
    if not isinstance(binding.subject, ConfirmationSubject):
        return (
            None,
            FailureCode.SUBJECT_SEGMENT_TYPE_INVALID,
            f"binding.subject 不是 ConfirmationSubject：{type(binding.subject).__name__}",
        )
    if binding.candidate is not None and not isinstance(binding.candidate, CandidateBinding):
        return (
            None,
            FailureCode.CANDIDATE_BINDING_INVALID,
            f"binding.candidate 不是 CandidateBinding：{type(binding.candidate).__name__}",
        )
    rebuilt = build_confirmation_binding(
        subject=binding.subject,
        domain=binding.domain,
        scope=binding.scope,
        confirmation_policy_version=binding.confirmation_policy_version,
        risk_reasons=binding.risk_reasons,
        candidate=binding.candidate,
    )
    if isinstance(rebuilt, BindingRejected):
        return None, rebuilt.codes[0], rebuilt.detail
    return rebuilt, None, ""


def _digests_or_code(
    binding: ConfirmationBinding,
) -> tuple[_BindingDigests | None, FailureCode | None, str]:
    """算派生摘要；`None` / 非串段与"段不完整 / 形状不合"分别给码。

    `ConfirmationModuleError` 的**基类**分支（段清单与 `SUBJECT_SEGMENTS` 不符）是模块级
    不变式，**不在此捕获** —— 它意味着代码被改坏，不许降级成一条业务结论。
    """
    try:
        return _binding_digests(binding), None, ""
    except ContextInvariantViolation as exc:
        return None, FailureCode.SUBJECT_SEGMENT_INCOMPLETE, f"subject：{exc}"
    except (WpsDigestFieldNone, TypeError) as exc:
        return (
            None,
            FailureCode.SUBJECT_SEGMENT_TYPE_INVALID,
            f"subject：{type(exc).__name__}: {exc}",
        )


def _time_or_code(value: object, name: str) -> tuple[datetime | None, str]:
    try:
        return _as_utc(value, name), ""
    except ConfirmationRecordInvariantViolation as exc:
        return None, str(exc)


def _event_id_or_code(value: object, name: str, code: FailureCode) -> tuple[str, str]:
    if isinstance(value, bool) or not isinstance(value, str):
        return "", f"{name} 必须是 str：type={type(value).__name__} value={value!r}"
    if not value:
        return "", f"{name} 不得为空串"
    if len(value) > _MAX_RECORD_ID:
        return "", f"{name} 超出长度上限 {_MAX_RECORD_ID}：len={len(value)}"
    return value, ""


def _first_binding_difference(stored: _BindingDigests, expected: _BindingDigests) -> str:
    """完整绑定逐项比较，返回**第一个**不符项；全等返回空串。

    逐项而非整体比较：`actor` **不在**这里比（撤销无须原确认人本人，合同第 2 节第 2 条），
    而 12 段身份、域、scope、确认策略版本、风险摘要、候选摘要**六类逐项**都必须相等 ——
    任何一项不同就是另一条绑定，不得互相解锁。
    """
    pairs: tuple[tuple[str, object, object], ...] = (
        ("domain", expected.domain, stored.domain),
        ("subject_digest", expected.subject_digest, stored.subject_digest),
        ("scope_json", expected.scope_json, stored.scope_json),
        (
            "confirmation_policy_version",
            expected.confirmation_policy_version,
            stored.confirmation_policy_version,
        ),
        ("risk_reasons_digest", expected.risk_reasons_digest, stored.risk_reasons_digest),
        ("candidate_key_digest", expected.candidate_key_digest, stored.candidate_key_digest),
    )
    for name, want, got in pairs:
        if want != got:
            return f"{name}：期望 {want!r} 实得 {got!r}"
    return ""


def _raw_binding_difference(row: WpsConfirmationRecord, expected: _BindingDigests) -> str:
    """未深校验的行只做**原始列**比较，用来判定"这行是否本次绑定的命中条"。

    坏行改了任一列就**不再命中**，于是结果为 `CONFIRM_NOT_FOUND` —— 方向仍是 fail-closed，
    不可能被用来放行；而命中条的深校验（`_row_to_event`）会抓住"改了列却没改摘要"。
    """
    pairs: tuple[tuple[str, object, object], ...] = (
        ("confirmation_kind", expected.domain.value, row.confirmation_kind),
        ("subject_digest", expected.subject_digest, row.subject_digest),
        ("scope_json", expected.scope_json, row.scope_json),
        (
            "confirmation_policy_version",
            expected.confirmation_policy_version,
            row.confirmation_policy_version,
        ),
        ("risk_reasons_digest", expected.risk_reasons_digest, row.risk_reasons_digest),
        ("candidate_key_digest", expected.candidate_key_digest, row.candidate_key_digest),
    )
    for name, want, got in pairs:
        if want != got:
            return f"{name}：期望 {want!r} 实得 {got!r}"
    return ""


def _deterministic(rows: Sequence[WpsConfirmationRecord]) -> list[WpsConfirmationRecord]:
    """**本模块自己**排序：`recorded_at` 降序、`record_id` 升序（稳定排序两次达成复合序）。

    不依赖数据库自然顺序，也不依赖 SQL 方言的 NULLS 语义。坏形状或带时区的存储时间
    用 `datetime.max` 顶到最前，先由自洽检查拦下，不让它们躲在排序末尾。
    """
    keyed: list[tuple[datetime, str, WpsConfirmationRecord]] = []
    for row in rows:
        stamp = row.recorded_at
        if isinstance(stamp, bool) or not isinstance(stamp, datetime) or stamp.tzinfo is not None:
            stamp = datetime.max
        record_id = row.record_id if isinstance(row.record_id, str) else ""
        keyed.append((stamp, record_id, row))
    keyed.sort(key=lambda item: item[1])
    keyed.sort(key=lambda item: item[0], reverse=True)
    return [item[2] for item in keyed]


def _row_write(
    *,
    store: ConfirmationRecordStore,
    record_id: str,
    event_kind: ConfirmationEventKind,
    binding: ConfirmationBinding,
    digests: _BindingDigests,
    actor: ConfirmationActor,
    now: datetime,
    expires_at: datetime,
    revokes_record_id: str | None,
) -> RecordResult:
    """三个写入步骤共用的最后一段：算摘要 → 建行 → 列宽核对 → add+flush（绝不 commit）。"""
    record_digest = _record_digest(
        event_kind=event_kind,
        record_id=record_id,
        binding_digests=digests,
        actor=actor,
        recorded_at=now,
        expires_at=expires_at,
        revokes_record_id=revokes_record_id,
    )
    candidate = binding.candidate
    risk_json = canonical_json(list(binding.risk_reasons)) if binding.risk_reasons else None
    row = WpsConfirmationRecord(
        record_id=record_id,
        event_kind=event_kind.value,
        confirmation_kind=digests.domain.value,
        **dict(zip(SUBJECT_SEGMENT_NAMES, _subject_values(binding.subject), strict=True)),
        subject_digest=digests.subject_digest,
        scope_json=digests.scope_json,
        confirmation_policy_version=digests.confirmation_policy_version,
        risk_reasons_json=risk_json,
        risk_reasons_digest=digests.risk_reasons_digest,
        candidate_key_digest=digests.candidate_key_digest,
        candidate_batch_value=None if candidate is None else candidate.batch_value,
        candidate_package_value=None if candidate is None else candidate.package_value,
        candidate_column_config=None if candidate is None else candidate.column_config,
        candidate_policy_version=None if candidate is None else candidate.candidate_policy_version,
        actor_id=actor.actor_id,
        actor_source=actor.actor_source,
        authenticated_at=_naive_utc(actor.authenticated_at),
        recorded_at=_naive_utc(now),
        expires_at=_naive_utc(expires_at),
        revokes_record_id=revokes_record_id,
        record_digest=record_digest,
    )
    _assert_columns_fit(row)
    store.append(row)
    return RecordResult(
        written=True,
        record_id=record_id,
        record_digest=record_digest,
        code=None,
        detail=(
            f"已 add+flush（未提交，提交由调用方拥有）：event_kind={event_kind.value} "
            f"actor={actor.actor_id}/{actor.actor_source} digest={record_digest[:16]}…"
        ),
    )


# ===========================================================================
# 公开入口 ①：记录一条 CONFIRM
# ===========================================================================


def record_confirmation(
    *,
    session: Session,
    provider: ActorProvider,
    binding: ConfirmationBinding | BindingRejected,
    record_id: str,
    expires_at: datetime,
    now: datetime,
) -> RecordResult:
    """记录一条确认事件：**任何**不成立都零 INSERT。

    固定顺序（每步都可能返回失败，且失败点**之前**绝不 `add`）：
    ① Session 所有权 ② `now` / `expires_at` / `record_id` 形状 ③ 绑定再核验与摘要
    ④ provider 身份与作用域授权 ⑤ 读：`record_id` 是否已被占用 ⑥ 时间链
    ⑦ 摘要 → 建行 → 列宽核对 → `add` + `flush`（**不** commit）。

    `record_id` 由调用方给且不透明：内容完全相同的两次确认必须能各自成行（合同第 2 节
    第 1 条"subject 非唯一"），内容派生主键会把第二次撞掉；反之撞同一个 `record_id`
    等于**改写既有事件**，本 append-only 仓储一律拒。
    """
    borrowed = _require_borrowed_session(session)
    store = ConfirmationRecordStore(borrowed)

    checked_now, problem = _time_or_code(now, "now")
    if checked_now is None:
        return _record_fail(FailureCode.TIME_VALUE_INVALID, problem)
    checked_expiry, problem = _time_or_code(expires_at, "expires_at")
    if checked_expiry is None:
        return _record_fail(FailureCode.TIME_VALUE_INVALID, problem)
    new_record_id, problem = _event_id_or_code(
        record_id, "record_id", FailureCode.RECORD_ID_INVALID
    )
    if not new_record_id:
        return _record_fail(FailureCode.RECORD_ID_INVALID, problem)

    resolved, code, detail = _resolve_binding(binding)
    if resolved is None:
        return _record_fail(code, detail)
    digests, code, detail = _digests_or_code(resolved)
    if digests is None:
        return _record_fail(code, detail)

    grant, denial, why = _authorize(
        provider,
        AuthorizationQuery(
            action=ConfirmationAction.RECORD_CONFIRM,
            domain=digests.domain,
            subject_digest=digests.subject_digest,
            scope=resolved.scope,
            presented=None,
            presented_role=None,
            now=checked_now,
        ),
    )
    if grant is None:
        return _record_fail(denial, f"身份/作用域未获授权，零落库：{why}")

    if store.by_record_id(new_record_id) is not None:
        return _record_fail(
            FailureCode.RECORD_ID_INVALID,
            f"record_id={new_record_id} 已存在：append-only 仓储不覆盖既有事件",
        )

    violation = _time_violation(
        authenticated_at=grant.actor.authenticated_at,
        recorded_at=checked_now,
        expires_at=checked_expiry,
        now=checked_now,
    )
    if violation is not None:
        return _record_fail(
            violation,
            f"时间链 authenticated_at<=recorded_at<=now<expires_at 不成立："
            f"authenticated_at={grant.actor.authenticated_at.isoformat()} "
            f"now={checked_now.isoformat()} expires_at={checked_expiry.isoformat()}",
        )
    return _row_write(
        store=store,
        record_id=new_record_id,
        event_kind=ConfirmationEventKind.CONFIRM,
        binding=resolved,
        digests=digests,
        actor=grant.actor,
        now=checked_now,
        expires_at=checked_expiry,
        revokes_record_id=None,
    )


def _record_fail(code: FailureCode | DenialCode | None, detail: str) -> RecordResult:
    """失败结果的唯一构造点：`written=False` 时 id 与摘要必空、码必非空（由结果类再钉一次）。"""
    if code is None:
        raise ConfirmationRecordInvariantViolation(f"失败结果不得没有原因码：{detail}")
    return RecordResult(written=False, record_id="", record_digest="", code=code, detail=detail)


# ===========================================================================
# 公开入口 ②：记录一条 REVOKE
# ===========================================================================


def revoke_confirmation(
    *,
    session: Session,
    provider: ActorProvider,
    binding: ConfirmationBinding | BindingRejected,
    record_id: str,
    revokes_record_id: str,
    expires_at: datetime,
    now: datetime,
) -> RecordResult:
    """记录一条撤销事件：指向**存在且完整绑定相同**的 CONFIRM。

    与记录确认同序，中间多两道目标核验：
    ③′ 自引（`record_id == revokes_record_id`）在**发 SQL 之前**拒；
    ⑤′ 目标必须存在、必须是 CONFIRM（⇒ 撤销一个撤销被拒）、必须自洽、必须同完整绑定。

    "撤销无须原确认人本人，但必须 provider 明确授权该 revoke 动作"（合同第 2 节第 2 条）：
    行动者来自 grant，**不**从被撤销那条确认的行里取，也不接受调用方自报 actor。
    同一条确认被撤销多次不禁止（撤销是事件流），其效果一律由 `verify_confirmation()`
    按确定性顺序判定；但撤销一个 REVOKE 直接拒。
    """
    borrowed = _require_borrowed_session(session)
    store = ConfirmationRecordStore(borrowed)

    checked_now, problem = _time_or_code(now, "now")
    if checked_now is None:
        return _record_fail(FailureCode.TIME_VALUE_INVALID, problem)
    checked_expiry, problem = _time_or_code(expires_at, "expires_at")
    if checked_expiry is None:
        return _record_fail(FailureCode.TIME_VALUE_INVALID, problem)
    new_record_id, problem = _event_id_or_code(
        record_id, "record_id", FailureCode.RECORD_ID_INVALID
    )
    if not new_record_id:
        return _record_fail(FailureCode.RECORD_ID_INVALID, problem)
    target_id, problem = _event_id_or_code(
        revokes_record_id, "revokes_record_id", FailureCode.REVOKES_RECORD_ID_INVALID
    )
    if not target_id:
        return _record_fail(FailureCode.REVOKES_RECORD_ID_INVALID, problem)
    if new_record_id == target_id:
        return _record_fail(
            FailureCode.REVOKE_SELF_REFERENCE,
            f"撤销事件的 record_id 与 revokes_record_id 相同：{new_record_id}",
        )

    resolved, code, detail = _resolve_binding(binding)
    if resolved is None:
        return _record_fail(code, detail)
    digests, code, detail = _digests_or_code(resolved)
    if digests is None:
        return _record_fail(code, detail)

    grant, denial, why = _authorize(
        provider,
        AuthorizationQuery(
            action=ConfirmationAction.REVOKE_CONFIRM,
            domain=digests.domain,
            subject_digest=digests.subject_digest,
            scope=resolved.scope,
            presented=None,
            presented_role=None,
            now=checked_now,
        ),
    )
    if grant is None:
        return _record_fail(denial, f"撤销动作未获授权，零落库：{why}")

    if store.by_record_id(new_record_id) is not None:
        return _record_fail(
            FailureCode.RECORD_ID_INVALID,
            f"record_id={new_record_id} 已存在：append-only 仓储不覆盖既有事件",
        )
    target_row = store.by_record_id(target_id)
    if target_row is None:
        return _record_fail(
            FailureCode.REVOKE_TARGET_MISSING, f"revokes_record_id={target_id} 在库里不存在"
        )
    if target_row.event_kind != EVENT_KIND_CONFIRM:
        return _record_fail(
            FailureCode.REVOKE_TARGET_NOT_CONFIRM,
            f"指向的事件类型是 {target_row.event_kind!r}：不得撤销一个撤销",
        )
    target, code, detail = _row_to_event(
        target_row,
        corrupt=FailureCode.REVOKE_TARGET_UNUSABLE,
        digest_mismatch=FailureCode.REVOKE_TARGET_UNUSABLE,
    )
    if target is None:
        return _record_fail(code, f"被撤销的确认行无法核实：{detail}")
    difference = _first_binding_difference(target.digests, digests)
    if difference:
        return _record_fail(
            FailureCode.REVOKE_TARGET_UNUSABLE,
            f"指向的确认与本事件的完整绑定不一致（跨 subject / 跨 scope 一律拒）：{difference}",
        )

    violation = _time_violation(
        authenticated_at=grant.actor.authenticated_at,
        recorded_at=checked_now,
        expires_at=checked_expiry,
        now=checked_now,
    )
    if violation is not None:
        return _record_fail(
            violation,
            f"撤销事件自身的时间链不成立：authenticated_at="
            f"{grant.actor.authenticated_at.isoformat()} now={checked_now.isoformat()} "
            f"expires_at={checked_expiry.isoformat()}",
        )
    return _row_write(
        store=store,
        record_id=new_record_id,
        event_kind=ConfirmationEventKind.REVOKE,
        binding=resolved,
        digests=digests,
        actor=grant.actor,
        now=checked_now,
        expires_at=checked_expiry,
        revokes_record_id=target_id,
    )


# ===========================================================================
# 公开入口 ③：校验一条确认是否**仍然**有效
# ===========================================================================


def _verify_query(
    *,
    action: ConfirmationAction,
    digests: _BindingDigests,
    scope: frozenset[str],
    presented: ConfirmationActor,
    presented_role: PresentedRole,
    now: datetime,
) -> AuthorizationQuery:
    return AuthorizationQuery(
        action=action,
        domain=digests.domain,
        subject_digest=digests.subject_digest,
        scope=scope,
        presented=presented,
        presented_role=presented_role,
        now=now,
    )


def verify_confirmation(
    *,
    session: Session,
    provider: ActorProvider,
    binding: ConfirmationBinding | BindingRejected,
    now: datetime,
) -> VerificationResult:
    """校验：返回**独立的** `VerificationResult`，成功时 ref 精确指向一条有效 CONFIRM。

    顺序与理由
    ----------
    ① Session 所有权 ② `now` 形状 ③ 绑定再核验与摘要 ④ 读该 subject + 域下的**全部**
    CONFIRM 行并按确定性顺序排列 ⑤ 逐行自洽：任何坏行**先失败**，不"跳过坏的取好的"
    （合同第 2 节第 3 条末句）⑥ 完整绑定相符者里取第一条（最新）⑦ 该行时间链
    ⑧ **存量确认身份**的信任检查（默认 provider 一律不可核 ⇒ 不满足）
    ⑨ 读并逐条核验指向它的 REVOKE。

    多条命中时**只取确定性顺序的第一条**（最新），第一条不成立即判不满足，
    **不回退**去采用更旧的确认：撤销了最新表态之后，"再次授权只能新建 CONFIRM 事件"
    （合同第 2 节第 3 条）才是与本单元一致的读法 —— 回退扫描等于让"没有更新表态"这件事
    本身产生授权。

    撤销的两条特殊口径
    ------------------
    * **生效**只看 `recorded_at <= now`；撤销事件的 `expires_at` 过去**不**复活旧确认
      （第 2 节第 3 条"持久不可逆"）。未来时间的撤销**既不**提前作废历史确认，也**不**被
      当作任何新的授权依据（第 2 节第 4 条末句）。
    * 撤销行坏 / 摘要不自洽 / 绑定与确认不同 / 撤销身份无法核实 ⇒ 一律**该确认不得继续
      当有效**（fail-closed），而不是"当没看见"。

    本函数**不**返回、**不**构造 `SyncRequestConfirmationFields`，不改任何传入对象；
    把 `satisfied=True` 接到发送门禁上**不是**本单元的能力（合同第 3 节第 3 条）。
    """
    borrowed = _require_borrowed_session(session)
    store = ConfirmationRecordStore(borrowed)

    checked_now, problem = _time_or_code(now, "now")
    if checked_now is None:
        return _unverified(FailureCode.TIME_VALUE_INVALID, problem)

    resolved, bind_code, bind_detail = _resolve_binding(binding)
    if resolved is None:
        return _unverified(bind_code, bind_detail)
    digests, digest_code, digest_detail = _digests_or_code(resolved)
    if digests is None:
        return _unverified(digest_code, digest_detail)

    rows = _deterministic(store.confirms(digests.subject_digest, digests.domain.value))
    candidates: list[_StoredEvent] = []
    for row in rows:
        # 先用**原始列**判断"这行是不是本次绑定的命中条"，再对命中条做深校验：
        # 同主体下另一条无关绑定的坏行，不该把一条本来有效的确认一起拖下水。
        if _raw_binding_difference(row, digests):
            continue
        event, code, detail = _row_to_event(
            row,
            corrupt=FailureCode.CONFIRM_ROW_CORRUPT,
            digest_mismatch=FailureCode.CONFIRM_DIGEST_MISMATCH,
        )
        if event is None:
            # 命中条坏了**绝不**跳过（合同第 2 节第 3 条末句）。
            return _unverified(code, f"命中的确认行无法核实，不跳过：{detail}")
        candidates.append(event)
    if not candidates:
        return _unverified(
            FailureCode.CONFIRM_NOT_FOUND,
            f"subject_digest={digests.subject_digest[:16]}… 域={digests.domain.value} "
            f"名下共 {len(rows)} 行，无一条完整绑定相符",
        )
    event = candidates[0]

    violation = _time_violation(
        authenticated_at=event.actor.authenticated_at,
        recorded_at=event.recorded_at,
        expires_at=event.expires_at,
        now=checked_now,
    )
    if violation is not None:
        return _unverified(
            violation,
            f"确认事件 record_id={event.record_id} 的时间链不成立："
            f"authenticated_at={event.actor.authenticated_at.isoformat()} "
            f"recorded_at={event.recorded_at.isoformat()} "
            f"expires_at={event.expires_at.isoformat()} now={checked_now.isoformat()}",
        )

    grant, denial, why = _authorize(
        provider,
        _verify_query(
            action=ConfirmationAction.VERIFY_CONFIRM,
            digests=event.digests,
            scope=resolved.scope,
            presented=event.actor,
            presented_role=PresentedRole.CONFIRMED_BY,
            now=checked_now,
        ),
    )
    if grant is None:
        return _unverified(denial, f"存量确认身份（{event.actor.actor_id}）无法核实，零放行：{why}")
    if grant.actor != event.actor:
        return _unverified(
            FailureCode.ACTOR_TRUST_UNVERIFIED,
            f"provider 授权的行动者（{grant.actor.actor_id}）与被复核的存量身份"
            f"（{event.actor.actor_id}）不是同一个：不得借他人授权放行",
        )

    for revoke_row in _deterministic(store.revokes_for(event.record_id)):
        revoking, code, detail = _row_to_event(
            revoke_row,
            corrupt=FailureCode.REVOCATION_ROW_CORRUPT,
            digest_mismatch=FailureCode.REVOCATION_DIGEST_MISMATCH,
        )
        if revoking is None:
            return _unverified(code, f"关联撤销无法核实，该确认不得继续当有效：{detail}")
        if revoking.revokes_record_id != event.record_id:
            return _unverified(
                FailureCode.REVOCATION_BINDING_MISMATCH,
                f"撤销行 {revoking.record_id} 指向 {revoking.revokes_record_id!r}，"
                f"与被复核确认 {event.record_id} 不符",
            )
        difference = _first_binding_difference(revoking.digests, event.digests)
        if difference:
            return _unverified(
                FailureCode.REVOCATION_BINDING_MISMATCH,
                f"撤销行 {revoking.record_id} 与确认的完整绑定不一致（坏关联 fail-closed）："
                f"{difference}",
            )
        if revoking.recorded_at > checked_now:
            continue
        revoke_grant, revoke_denial, revoke_why = _authorize(
            provider,
            _verify_query(
                action=ConfirmationAction.VERIFY_CONFIRM,
                digests=event.digests,
                scope=resolved.scope,
                presented=revoking.actor,
                presented_role=PresentedRole.REVOKED_BY,
                now=checked_now,
            ),
        )
        if revoke_grant is None or revoke_grant.actor != revoking.actor:
            return _unverified(
                FailureCode.REVOCATION_TRUST_UNVERIFIED,
                f"生效撤销 {revoking.record_id} 的身份无法核实，该确认不得继续当有效："
                f"{_denial_label(revoke_denial)}｜{revoke_why}",
            )
        return _unverified(
            FailureCode.CONFIRM_REVOKED,
            f"确认 {event.record_id} 已被撤销 {revoking.record_id}"
            f"（recorded_at={revoking.recorded_at.isoformat()} <= now，持久不可逆）",
        )

    return VerificationResult(
        satisfied=True,
        confirmation_ref=event.record_id,
        code=None,
        detail=(
            f"命中 1/共 {len(rows)} 行（确定性选取：recorded_at 降序 + record_id 升序），"
            f"完整绑定相符 {len(candidates)} 条；确认 {event.record_id} 自洽、时间链成立、"
            f"存量身份经 provider 可核、无生效撤销。"
            f"**仅**证明该行自洽且未被有效撤销，不构成发送授权。"
        ),
    )


def _denial_label(denial: DenialCode | None) -> str:
    """拒绝码的可读回显：`None` 只出现在"行动者不符"这一分支，明写出来免得 detail 断在半句。"""
    return "provider 未拒绝" if denial is None else denial.value


def _unverified(code: FailureCode | DenialCode | None, detail: str) -> VerificationResult:
    """不满足结果的唯一构造点：`satisfied=False` 时 ref 必空、码必非空。"""
    if code is None:
        raise ConfirmationRecordInvariantViolation(f"不满足结果不得没有原因码：{detail}")
    return VerificationResult(satisfied=False, confirmation_ref="", code=code, detail=detail)
