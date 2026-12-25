"""上游确认上下文（M-2）：把「一次写回要不要人工确认」的分析结论算出来，仅此而已。

本模块是**纯分析单元**：无凭据入参、无 IO、无时钟。三条边界写在这里，免得被误读：

1. 分析态 ``CLEAN`` 只表示「本次 ``scope`` 内、由给定快照文本可推导的维度未命中风险」，
   **不**是全风险清洁证明 —— 型号状态维度绑不上（``MODEL_STATE_UNBOUND``）、run 与快照的
   可信出处未接（G1），两者都不在本单元能力范围内。
2. 因此写回出口 ``to_sync_request_fields`` 对**任何**合法结果都只给
   ``(True, False, "")``：调用方拿不到 ``requires=False``，也拿不到非空确认引用。要打开
   M-1 门禁（``wps_sync_service.py:370-383``），必须由调用方自己出示人工确认事实与引用。
3. 自洽 ≠ 出处：摘要复算只证明「给定文本与给定摘要自洽」。成对伪造一份自洽快照会通过
   全部内部检查，本模块不声称能识别它 —— 兜住风险的是出口层的保守三元组，不是检测力。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from typing import Literal

from src.adapters.wps.idempotency import (
    canonical,
    digest_hex,
    normalize_identity_bytes,
    opaque_id_bytes,
)
from src.application.judgment_service import Reading, record_key_of
from src.application.judgment_snapshot_codec import (
    InputSnapshot,
    SnapshotError,
    parse_input_snapshot,
)

SUBJECT_SEGMENTS: tuple[str, ...] = (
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
SUBJECT_DOMAIN_TAG = b"wps-confirm-subject-v1"

#: 段序 → 编码器。与 `SUBJECT_SEGMENTS` 同源同序；改段即 bump `SUBJECT_DOMAIN_TAG` 尾号。
_SEGMENT_ENCODERS: tuple[tuple[str, Callable[[str], bytes]], ...] = (
    ("platform", normalize_identity_bytes),
    ("principal_id", normalize_identity_bytes),
    ("batch_id", normalize_identity_bytes),
    ("file_ref", opaque_id_bytes),
    ("sheet_id", opaque_id_bytes),
    ("judgment_run_id", normalize_identity_bytes),
    ("input_digest", opaque_id_bytes),
    ("record_key", normalize_identity_bytes),
    ("op_kind", normalize_identity_bytes),
    ("operation_discriminator", normalize_identity_bytes),
    ("mapping_version", normalize_identity_bytes),
    ("payload_digest", opaque_id_bytes),
)

#: 只有外部 opaque ID 与摘要段带形状约束；其余段只做非空校验，不解析内部格式。
_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX64_SEGMENTS: tuple[str, ...] = ("input_digest", "payload_digest")

#: 快照内出现过的 record_key 在 detail 里最多列这么多条，避免 detail 无界膨胀。
_MAX_DETAIL_LOCATIONS = 3


class ContextState(StrEnum):
    CLEAN = "clean"
    RISK_PRESENT = "risk_present"


class ConfirmationScope(StrEnum):
    REVIEW_REASONS = "review_reasons"
    MODEL_STATE = "model_state"


class RiskCategory(StrEnum):
    LOW_CONFIDENCE = "low_confidence"
    UNPARSEABLE_NUMERIC = "unparseable_numeric"
    UNRESOLVED_RECORD = "unresolved_record"
    OTHER_REGISTERED = "other_registered"


class UnavailableReason(StrEnum):
    SUBJECT_INCOMPLETE = "subject_incomplete"
    SUBJECT_SEGMENT_SHAPE_INVALID = "subject_segment_shape_invalid"
    POLICY_NOT_CONFIGURED = "policy_not_configured"
    POLICY_INCONSISTENT = "policy_inconsistent"
    SNAPSHOT_EMPTY = "snapshot_empty"
    SNAPSHOT_DIGEST_MISMATCH = "snapshot_digest_mismatch"
    SNAPSHOT_UNPARSEABLE = "snapshot_unparseable"
    SNAPSHOT_BATCH_MISMATCH = "snapshot_batch_mismatch"
    RECORD_NOT_IN_SNAPSHOT = "record_not_in_snapshot"
    MODEL_STATE_UNBOUND = "model_state_unbound"
    RISK_REASON_UNCLASSIFIED = "risk_reason_unclassified"
    EVIDENCE_CONTRADICTION = "evidence_contradiction"


#: 声明序即返回序：多因合并按它去重排列，不靠 `sorted` 的字典序（新增枚举值才不致改序）。
_REASON_ORDER: tuple[UnavailableReason, ...] = tuple(UnavailableReason)

#: 已登记的抽取风险 reason → 类别；其余已登记值一律归 `OTHER_REGISTERED`。
_REASON_TO_CATEGORY: dict[str, RiskCategory] = {
    "low_confidence": RiskCategory.LOW_CONFIDENCE,
    "unparseable_numeric": RiskCategory.UNPARSEABLE_NUMERIC,
    "unresolved_record": RiskCategory.UNRESOLVED_RECORD,
}


class ConfirmationModuleError(Exception):
    """本模块内部不变式被违反时抛出：不捕获、不降级、不返回哨兵值。"""


class ContextInvariantViolation(ConfirmationModuleError):
    """手工构造 `ConfirmationContext` / `ContextUnavailable` 时字段互相矛盾。"""


class SyncRequestFieldsValueInvalid(ConfirmationModuleError):
    """直接构造写回返回体时给出非法值（`Literal` 不拦运行时构造，故由构造期显式拒绝）。"""


class SyncRequestFieldsInputTypeInvalid(ConfirmationModuleError):
    """`to_sync_request_fields` 收到未知类型或未知 `state`：**绝不回落清洁出口**。"""


def _require_row_count(value: object, name: str, *, minimum: int) -> int:
    """行数契约校验：只接受真整数（`bool` 是 `int` 子类，显式排除），且不得低于 `minimum`。

    浮点（含 `nan`/`inf`）与布尔一律拒绝：比较运算对 `nan` 恒为 False，会让「非负」检查
    静默放行，而这两个字段是对外数据契约的一部分，不能按「反正不影响写回」放宽。
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContextInvariantViolation(
            f"{name} 必须是整数：type={type(value).__name__} value={value!r}"
        )
    if value < minimum:
        raise ContextInvariantViolation(f"{name} 不得小于 {minimum}：value={value}")
    return value


def _require_row_pair(
    evidence_rows: object, snapshot_row_count: object, *, evidence_minimum: int
) -> tuple[int, int]:
    """校验 `(evidence_rows, snapshot_row_count)`：各自合法，且筛后行数不超过总行数。"""
    evidence = _require_row_count(evidence_rows, "evidence_rows", minimum=evidence_minimum)
    total = _require_row_count(snapshot_row_count, "snapshot_row_count", minimum=0)
    if evidence > total:
        raise ContextInvariantViolation(f"筛后行数 {evidence} 大于快照总行数 {total}")
    return evidence, total


@dataclass(frozen=True, slots=True)
class ConfirmationPolicy:
    """本次分析采用哪一套风险口径。空集合与域外值都是**配置事实**，不折叠成「无风险」。"""

    version: str
    scopes: frozenset[ConfirmationScope]
    risk_review_reasons: frozenset[str]
    risk_model_states: frozenset[str]
    known_model_states: frozenset[str]


@dataclass(frozen=True, slots=True)
class ConfirmationSubject:
    """一次写回attempt 的 12 段身份；`input_digest` 由本模块复算校验，`payload_digest` 只绑定。"""

    platform: str
    principal_id: str
    batch_id: str
    file_ref: str
    sheet_id: str
    judgment_run_id: str
    input_digest: str
    record_key: str
    op_kind: str
    operation_discriminator: str
    mapping_version: str
    payload_digest: str


@dataclass(frozen=True, slots=True)
class ConfirmationContext:
    """分析成功时的返回值。

    刻意**不**带 `requires_human_confirmation` 布尔：分析态与覆盖范围只由 `state` +
    `scope` 表达，实际请求布尔只由 `to_sync_request_fields` 生成 —— 分析上下文无权
    声称「全局不需确认」。
    """

    state: ContextState
    scope: frozenset[ConfirmationScope]
    policy_version: str
    risk_categories: tuple[RiskCategory, ...]
    matched: tuple[tuple[int, str, str], ...]  # (page_no, field_name, reason)，快照原序
    evidence_rows: int
    snapshot_row_count: int  # 快照 readings 总行数：覆盖性由快照自证，不由调用方声称
    subject: ConfirmationSubject

    def __post_init__(self) -> None:
        if not isinstance(self.state, ContextState):
            raise ContextInvariantViolation(f"state 不是 ContextState 成员：{self.state!r}")
        if not self.scope:
            raise ContextInvariantViolation("scope 不得为空集")
        if any(not isinstance(item, ConfirmationScope) for item in self.scope):
            raise ContextInvariantViolation(f"scope 含枚举外值：{self.scope!r}")
        if not self.policy_version:
            raise ContextInvariantViolation("policy_version 为空")
        _require_row_pair(self.evidence_rows, self.snapshot_row_count, evidence_minimum=1)
        if self.state is ContextState.CLEAN and (self.risk_categories or self.matched):
            raise ContextInvariantViolation("CLEAN 却带风险类别或 matched 项")
        if self.state is ContextState.RISK_PRESENT and not self.risk_categories:
            raise ContextInvariantViolation("RISK_PRESENT 却无风险类别")


@dataclass(frozen=True, slots=True)
class ContextUnavailable:
    """本单元**无从分析**时的返回值：多因按声明序全部给出，不吞后项。"""

    reasons: tuple[UnavailableReason, ...]
    detail: tuple[str, ...]
    evidence_rows: int
    snapshot_row_count: int

    def __post_init__(self) -> None:
        if not self.reasons:
            raise ContextInvariantViolation("不可用结果不得没有原因")
        if any(not isinstance(item, UnavailableReason) for item in self.reasons):
            raise ContextInvariantViolation(f"reasons 含枚举外值：{self.reasons!r}")
        if len(set(self.reasons)) != len(self.reasons):
            raise ContextInvariantViolation(f"reasons 有重复：{self.reasons!r}")
        expected = tuple(
            _REASON_ORDER[index]
            for index in sorted(_REASON_ORDER.index(item) for item in self.reasons)
        )
        if tuple(self.reasons) != expected:
            raise ContextInvariantViolation("reasons 未按 UnavailableReason 声明序")
        if len(self.detail) != len(self.reasons):
            raise ContextInvariantViolation("detail 与 reasons 数量不一一对应")
        _require_row_pair(self.evidence_rows, self.snapshot_row_count, evidence_minimum=0)


@dataclass(frozen=True, slots=True)
class SyncRequestConfirmationFields:
    """写回请求的三个确认字段。本单元唯一可能的取值是 `(True, False, "")`。"""

    requires_human_confirmation: Literal[True]
    human_confirmed: Literal[False]
    confirmation_ref: Literal[""]

    def __post_init__(self) -> None:
        # 用 `is not` 而非假值判断：0 / "" / None 这类「看着像 False」的入参同样拒绝。
        if self.requires_human_confirmation is not True:
            raise SyncRequestFieldsValueInvalid("requires_human_confirmation 必须是 True")
        if self.human_confirmed is not False:
            raise SyncRequestFieldsValueInvalid("human_confirmed 必须是 False")
        if self.confirmation_ref != "":
            raise SyncRequestFieldsValueInvalid("confirmation_ref 必须是空串")


def _locations(items: list[str]) -> str:
    """detail 里汇总定位：每码一条，条内最多给 `_MAX_DETAIL_LOCATIONS` 个定位。"""
    shown = "; ".join(items[:_MAX_DETAIL_LOCATIONS])
    if len(items) > _MAX_DETAIL_LOCATIONS:
        return f"{shown}; …（共 {len(items)} 处，余下省略）"
    return shown


def _unavailable(
    reasons: Mapping[UnavailableReason, str],
    *,
    evidence_rows: int,
    snapshot_row_count: int,
) -> ContextUnavailable:
    """把已判定的原因按声明序去重排列后返回；未执行阶段的原因**不会**被凭空补上。"""
    ordered = sorted(reasons.keys(), key=_REASON_ORDER.index)
    return ContextUnavailable(
        reasons=tuple(ordered),
        detail=tuple(reasons[reason] for reason in ordered),
        evidence_rows=evidence_rows,
        snapshot_row_count=snapshot_row_count,
    )


def _encode_segments(
    values: Mapping[str, str],
) -> tuple[tuple[bytes, ...], dict[UnavailableReason, str]]:
    """逐段编码并给出主体层的失败原因。

    `None` 在这里**不**被折叠成空串：编码器自身抛 `WpsDigestFieldNone`，本模块不捕获
    （与既有规则 6 同口径 —— `None` ≠ 空串 ≠ 缺失）。
    """
    encoded: list[bytes] = []
    incomplete: list[str] = []
    for name, encoder in _SEGMENT_ENCODERS:
        data = encoder(values[name])
        encoded.append(data)
        if not data:
            incomplete.append(name)

    reasons: dict[UnavailableReason, str] = {}
    if incomplete:
        reasons[UnavailableReason.SUBJECT_INCOMPLETE] = f"空段：{incomplete}"

    shape_bad: list[str] = []
    for name in _HEX64_SEGMENTS:
        value = values[name]
        if _HEX64.fullmatch(value) is None:
            shape_bad.append(name)
    if shape_bad:
        reasons[UnavailableReason.SUBJECT_SEGMENT_SHAPE_INVALID] = (
            f"需 64 位小写十六进制：{shape_bad}"
        )
    return tuple(encoded), reasons


def build_confirmation_subject(
    *,
    platform: str,
    principal_id: str,
    batch_id: str,
    file_ref: str,
    sheet_id: str,
    judgment_run_id: str,
    input_digest: str,
    record_key: str,
    op_kind: str,
    operation_discriminator: str,
    mapping_version: str,
    payload_digest: str,
) -> ConfirmationSubject | ContextUnavailable:
    """装配 12 段主体；段缺失或摘要段形状不对 ⇒ 不可用，绝不静默补默认。"""
    values: dict[str, str] = {
        "platform": platform,
        "principal_id": principal_id,
        "batch_id": batch_id,
        "file_ref": file_ref,
        "sheet_id": sheet_id,
        "judgment_run_id": judgment_run_id,
        "input_digest": input_digest,
        "record_key": record_key,
        "op_kind": op_kind,
        "operation_discriminator": operation_discriminator,
        "mapping_version": mapping_version,
        "payload_digest": payload_digest,
    }
    _, reasons = _encode_segments(values)
    if reasons:
        return _unavailable(reasons, evidence_rows=0, snapshot_row_count=0)
    return ConfirmationSubject(
        platform=platform,
        principal_id=principal_id,
        batch_id=batch_id,
        file_ref=file_ref,
        sheet_id=sheet_id,
        judgment_run_id=judgment_run_id,
        input_digest=input_digest,
        record_key=record_key,
        op_kind=op_kind,
        operation_discriminator=operation_discriminator,
        mapping_version=mapping_version,
        payload_digest=payload_digest,
    )


def confirmation_subject_digest(subject: ConfirmationSubject) -> str:
    """主体身份摘要。

    它是**身份**证明，不是**授权**证明：同主体恒得同摘要、任一段变即变，但它不携带任何
    确认事实。段清单顺序与 `SUBJECT_SEGMENTS` 不一致即报错 —— 顺序即契约。
    """
    names = tuple(name for name, _ in _SEGMENT_ENCODERS)
    if names != SUBJECT_SEGMENTS:
        raise ConfirmationModuleError(
            f"段清单与 SUBJECT_SEGMENTS 不一致（改段/改序须 bump domain tag）：{names}"
        )
    values: dict[str, str] = {
        "platform": subject.platform,
        "principal_id": subject.principal_id,
        "batch_id": subject.batch_id,
        "file_ref": subject.file_ref,
        "sheet_id": subject.sheet_id,
        "judgment_run_id": subject.judgment_run_id,
        "input_digest": subject.input_digest,
        "record_key": subject.record_key,
        "op_kind": subject.op_kind,
        "operation_discriminator": subject.operation_discriminator,
        "mapping_version": subject.mapping_version,
        "payload_digest": subject.payload_digest,
    }
    encoded, reasons = _encode_segments(values)
    if reasons:
        raise ContextInvariantViolation(
            f"主体不完整，拒绝产出摘要：{ {str(k): v for k, v in reasons.items()} }"
        )
    return digest_hex(canonical(SUBJECT_DOMAIN_TAG, list(encoded)))


def _check_policy(policy: ConfirmationPolicy) -> dict[UnavailableReason, str]:
    """P1 第 1–4 步：策略层**全部**可判定错误一次收集完，口径唯一。

    空集合 ⇒ `POLICY_NOT_CONFIGURED`（含未激活维度以外的、激活维度的空集合）；
    只有域外值、空白项与子集不满足 ⇒ `POLICY_INCONSISTENT`。
    """
    reasons: dict[UnavailableReason, str] = {}
    not_configured: list[str] = []
    inconsistent: list[str] = []

    if not policy.version:
        not_configured.append("version 为空")
    if not policy.scopes:
        not_configured.append("scopes 为空集（空 scope ≠ 无风险 ⇒ 全清洁）")
    for scope in sorted(policy.scopes, key=str):
        if not isinstance(scope, ConfirmationScope):
            inconsistent.append(f"scope 取值域外：{scope!r}")
    for reason in sorted(item for item in policy.risk_review_reasons if not item.strip()):
        inconsistent.append(f"risk_review_reasons 含空白项：{reason!r}")

    if ConfirmationScope.REVIEW_REASONS in policy.scopes and not policy.risk_review_reasons:
        not_configured.append("激活 REVIEW_REASONS 而 risk_review_reasons 为空集")
    if ConfirmationScope.MODEL_STATE in policy.scopes:
        if not policy.risk_model_states:
            not_configured.append("激活 MODEL_STATE 而 risk_model_states 为空集")
        if not policy.known_model_states:
            not_configured.append("激活 MODEL_STATE 而 known_model_states 为空集")

    unbound = policy.risk_model_states - policy.known_model_states
    if unbound:
        inconsistent.append(f"risk_model_states ⊄ known_model_states：{sorted(unbound)}")

    if not_configured:
        reasons[UnavailableReason.POLICY_NOT_CONFIGURED] = _locations(not_configured)
    if inconsistent:
        reasons[UnavailableReason.POLICY_INCONSISTENT] = _locations(inconsistent)
    return reasons


def build_confirmation_context(
    *,
    subject: ConfirmationSubject,
    input_snapshot: str,
    policy: ConfirmationPolicy,
) -> ConfirmationContext | ContextUnavailable:
    """按 P1–P5 阶段制产出分析结论。

    阶段失败的固定口径：P1 第 1–4 步命中即停（策略无效时不解析快照、不逐行判因，也不
    声称它们没有风险）；P2 任一步失败即停（无可信解析结果 ⇒ 行级原因无从安全判定）；
    P3 失败即停。只有 `MODEL_STATE_UNBOUND` 例外：它只依赖 `scopes`，记下后继续跑后续
    阶段，最后与已判定原因按声明序合并。
    """
    pending: dict[UnavailableReason, str] = {}

    # ---- P1 策略与 scope 域 ----
    policy_reasons = _check_policy(policy)
    if policy_reasons:
        return _unavailable(policy_reasons, evidence_rows=0, snapshot_row_count=0)
    if ConfirmationScope.MODEL_STATE in policy.scopes:
        # 快照十二个输入维度不含 model_state（READING_DIMENSIONS），且 model_state 与
        # judgment_run 之间无版本链接列 ⇒ 「那次 run 当时的值」无从绑定，只能判不可用。
        pending[UnavailableReason.MODEL_STATE_UNBOUND] = (
            f"MODEL_STATE ∈ scopes 但本单元无权威来源关联：risk_model_states="
            f"{sorted(policy.risk_model_states)}"
        )

    # ---- P2 快照自洽：先摘要，后解析 ----
    if not input_snapshot:
        return _unavailable(
            {**pending, UnavailableReason.SNAPSHOT_EMPTY: "input_snapshot 为空，无内容可解析"},
            evidence_rows=0,
            snapshot_row_count=0,
        )
    recomputed = sha256(input_snapshot.encode("utf-8")).hexdigest()
    if recomputed != subject.input_digest:
        return _unavailable(
            {
                **pending,
                UnavailableReason.SNAPSHOT_DIGEST_MISMATCH: (
                    f"复算={recomputed} 主体声明={subject.input_digest}"
                ),
            },
            evidence_rows=0,
            snapshot_row_count=0,
        )

    parsed: InputSnapshot
    try:
        parsed = parse_input_snapshot(input_snapshot)
    except SnapshotError as exc:
        return _unavailable(
            {
                **pending,
                UnavailableReason.SNAPSHOT_UNPARSEABLE: (
                    f"reason={exc.reason} detail={exc.detail[:120]}"
                ),
            },
            evidence_rows=0,
            snapshot_row_count=0,
        )

    snapshot_row_count = len(parsed.readings)
    if parsed.batch_id != subject.batch_id:
        return _unavailable(
            {
                **pending,
                UnavailableReason.SNAPSHOT_BATCH_MISMATCH: (
                    f"主体 batch_id={subject.batch_id!r} 快照 batch_id={parsed.batch_id!r}"
                ),
            },
            evidence_rows=0,
            snapshot_row_count=snapshot_row_count,
        )

    # ---- P3 归属：只有属于本 record_key 的行进入证据集合 ----
    evidence: list[Reading] = [
        reading
        for reading in parsed.readings
        if record_key_of(
            group_key=reading.group_key,
            record_no=reading.record_no,
            page_no=reading.page_no,
        )
        == subject.record_key
    ]
    if not evidence:
        keys = sorted(
            {
                record_key_of(
                    group_key=reading.group_key,
                    record_no=reading.record_no,
                    page_no=reading.page_no,
                )
                for reading in parsed.readings
            }
        )[:8]
        return _unavailable(
            {
                **pending,
                UnavailableReason.RECORD_NOT_IN_SNAPSHOT: (
                    f"主体 record_key={subject.record_key!r}，快照内实际键（最多 8 个）={keys}"
                ),
            },
            evidence_rows=0,
            snapshot_row_count=snapshot_row_count,
        )
    evidence_rows = len(evidence)

    # ---- P4 行级：矛盾与未登记值先于分类 ----
    if ConfirmationScope.REVIEW_REASONS in policy.scopes:
        contradictions: list[str] = []
        unclassified: list[str] = []
        for ordinal, reading in enumerate(evidence):
            location = f"{reading.page_no}|{reading.field_name}|{ordinal}"
            if reading.needs_review is False and reading.review_reasons:
                contradictions.append(
                    f"{location}|needs_review=False 却带 reasons={reading.review_reasons!r}"
                )
            if reading.needs_review is True and not reading.review_reasons:
                contradictions.append(f"{location}|needs_review=True 却无任何 reason")
            unknown = sorted(set(reading.review_reasons) - policy.risk_review_reasons)
            if unknown:
                unclassified.append(f"{location}|未登记={unknown}")

        p4: dict[UnavailableReason, str] = {}
        if contradictions:
            p4[UnavailableReason.EVIDENCE_CONTRADICTION] = _locations(contradictions)
        if unclassified:
            # 本步在分类**之前**：不得靠「反正有已登记项」跳过未登记 reason。
            p4[UnavailableReason.RISK_REASON_UNCLASSIFIED] = _locations(unclassified)
        if p4:
            return _unavailable(
                {**pending, **p4},
                evidence_rows=evidence_rows,
                snapshot_row_count=snapshot_row_count,
            )

    # ---- P5 分类与出口 ----
    if pending:
        return _unavailable(
            pending, evidence_rows=evidence_rows, snapshot_row_count=snapshot_row_count
        )

    matched: list[tuple[int, str, str]] = []
    used: set[RiskCategory] = set()
    for reading in evidence:  # 快照原序：定序即证据，不做二次排序
        for reason in reading.review_reasons:
            category = _REASON_TO_CATEGORY.get(reason, RiskCategory.OTHER_REGISTERED)
            matched.append((reading.page_no, reading.field_name, reason))
            used.add(category)

    state = ContextState.CLEAN if not matched else ContextState.RISK_PRESENT
    risk_categories = tuple(category for category in RiskCategory if category in used)
    return ConfirmationContext(
        state=state,
        scope=policy.scopes,
        policy_version=policy.version,
        risk_categories=risk_categories,
        matched=tuple(matched),
        evidence_rows=evidence_rows,
        snapshot_row_count=snapshot_row_count,
        subject=subject,
    )


def to_sync_request_fields(
    outcome: ConfirmationContext | ContextUnavailable,
) -> SyncRequestConfirmationFields:
    """把分析结论换算成写回请求的三个确认字段 —— 三条路径给同一组常量。

    ① `CLEAN` 也要求确认：型号维度与 run↔快照出处都没接，本单元没有任何路径可以合法
    关闭 M-1 门禁；② 函数体从不读取入参的 `human_confirmed` / `confirmation_ref`，返回
    的三个值全是字面常量；③ 未知 `state` 与未知类型显式抛错，没有默认分支。
    """
    if isinstance(outcome, ContextUnavailable):
        return SyncRequestConfirmationFields(True, False, "")
    if isinstance(outcome, ConfirmationContext):
        if outcome.state in (ContextState.CLEAN, ContextState.RISK_PRESENT):
            return SyncRequestConfirmationFields(True, False, "")
        raise SyncRequestFieldsInputTypeInvalid(f"未知 state：{outcome.state!r}")
    raise SyncRequestFieldsInputTypeInvalid(f"未知 outcome 类型：{type(outcome).__name__}")
