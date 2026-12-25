"""M4-a3 历史复现（范围 §4.1 ③ / §4.7.7 / §4.7.8 / 契约三 §4.8.3）。

**本模块回答的唯一问题**：用**当前代码**把当时那次运行重跑一遍，能不能得到
**已保存的那份结论**。

它**不是** diff
---------------

`diff` 回答"两次运行保存的结果有什么不同"（历史事实）；`replay` 回答"现在的算法
还能不能重现当年那一次"。两者是**并列的两个出参**：

* replay 得 `inconsistent` ⇒ 这是**漂移/缺陷信号**，**单独报告**；
* 它**绝不改写** `RunDifference` 的一个字段 —— 否则当前算法的偏差会把历史事实
  替换掉，diff 就不再是历史了。

三态语义（互斥，没有"默认一致"）
--------------------------------

* `reproduced` —— 解析通过、校验通过、重跑成功、逐条一致；
* `inconsistent` —— 上面都过了，但有字段对不上 ⇒ `mismatched_items` 逐条列出；
* `unreproducible` —— 快照缺失 / 校验失败 / 重跑被阻断 ⇒ `consistent` **恒为 False**。

为什么"缺快照"必须单独成一态
----------------------------

`context_snapshot` 是迁移 ``7a1c9e5d2b64`` 新增的列（F7），那之前的运行**没有**它。
若把"没有快照"当成"空策略 + 空标准项"去跑，复现会用一套凭空造出来的判据算出
"一致"——把「无法复现」显示成「已复现」。这是本模块最不能犯的错。

为什么复现要比较 `duplicate`
----------------------------

`duplicate` 是**判重先于判定**得出的记录级事实（`judgment_service._rollup` 先算
`duplicate_record_keys` 再判定）。复现比较的是**已保存的那枚布尔**，不是"重跑一遍
看看会不会又判成重复" —— 后者把"事实核对"降格成了"行为观察"。

为什么必须做**双向**完整性检查（集合 + 数量）
----------------------------------------------

只从"已保存的行"出发往重算结果里找，会在两个方向上漏：

* **删行**：库里那一行被删了，但重算照样产出它 —— 单边循环根本走不到被删的那条，
  于是"少了一行"被显示成"全都对得上"；
* **重复身份**：重算侧同一个身份出现两次时，``{record_key: record}`` 这类构造会
  **静默取最后一条**，多出来的那一身份连同它的结论一起消失，同样是"全都对得上"。

所以这里对记录键集合与项 id 集合都做**两侧相减**（saved − recomputed 与
recomputed − saved），并额外给出两侧的数量。多出来 / 少掉的那些逐条进
`mismatched_items`，字段名本身就是它所在的位置（`*_missing_in_saved` /
`*_missing_in_recomputed` / `duplicate_*_identity`）—— 集合层面的缺口与"某个字段
的值变了"是两类事情，不混在同一个字段上报告。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from src.application.judgment_diff import ITEM_RESULT_FIELDS, _field_of
from src.application.judgment_query_service import JudgmentQueryService
from src.application.judgment_service import _compute as _judgment_compute
from src.application.judgment_snapshot_codec import (
    SnapshotError,
    parse_context_snapshot,
    parse_input_snapshot,
    verify_snapshots,
)
from src.domain.judgment.types import DUPLICATE_RECORD, policy_digest
from src.infrastructure.db.judgment_tables import JudgmentRun

STATUS_REPRODUCED = "reproduced"
STATUS_INCONSISTENT = "inconsistent"
STATUS_UNREPRODUCIBLE = "unreproducible"

#: 重跑被阻断（判定编排返回 `_Block`）时的失败码。
FAIL_COMPUTE_BLOCKED = "compute_blocked"

#: 集合完整性差异的字段名：`*_missing_in_saved` = 重算有而已保存没有；
#: `*_missing_in_recomputed` = 已保存有而重算没有；`duplicate_*` = 同一身份出现多次。
FIELD_RECORD_MISSING_IN_SAVED = "record_missing_in_saved"
FIELD_RECORD_MISSING_IN_RECOMPUTED = "record_missing_in_recomputed"
FIELD_ITEM_MISSING_IN_SAVED = "item_missing_in_saved"
FIELD_ITEM_MISSING_IN_RECOMPUTED = "item_missing_in_recomputed"
FIELD_DUPLICATE_RECORD = "duplicate_record_identity"
FIELD_DUPLICATE_ITEM = "duplicate_item_identity"

#: 记录级参与比较的字段（与 `judgment_diff._record_fields` 同一口径）。
RECORD_COMPARE_FIELDS: tuple[str, ...] = (
    "quality_status",
    "workflow_status",
    "duplicate",
    "ctq_veto",
    "reason_code",
    "reason",
)


@dataclass(frozen=True, slots=True)
class ItemMismatch:
    """一条对不上的字段：`saved` 是库里保存的值，`recomputed` 是重跑出来的值。"""

    record_key: str
    item_code: str
    standard_kind: str
    field: str
    saved: str | None
    recomputed: str | None


@dataclass(frozen=True, slots=True)
class ReplayReport:
    """一次复现的结论 —— **只描述"能否重现"，不参与 diff**。

    `record_counts` / `item_counts` 是 `(已保存, 重算)` 二元组：两侧数量本身就
    是结论的一部分 —— 集合相减看得出**哪一条**缺了，数量看得出**总共**差几条，
    两者互不替代（删两条 + 增两条会让数量相等而集合不同）。
    """

    run_id: str
    status: str
    verification_ok: bool
    failed_checks: tuple[str, ...]
    checked_items: int
    mismatched_items: tuple[ItemMismatch, ...]
    consistent: bool
    record_counts: tuple[int, int]
    item_counts: tuple[int, int]


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def _flag_text(value: object) -> str:
    return "true" if value else "false"


def _judgment_field(judgment: Any, name: str) -> str | None:
    """一个 `Judgment` 字段 ⇒ 与 `JudgmentItemView` 同形的**文本**。

    **"区间存在但某一端是空"必须仍是 `None`，不能是 `"None"`**：单侧上限的判据
    （`UnilateralUpper`）没有下界 ⇒ `allowed_interval` 这个对象存在、`low` 却是 `None`，
    库里落的是 `NULL`（`_item_row` 用 `_text(...)` 逐端取）。若这里写成
    `str(interval.low)`，就会拿字符串 `"None"` 去比 `NULL`，把"本来一致"报成不一致。

    两侧必须同形，否则比较的是"表示方式"而不是"值"：库里十进制恒 `Text`
    （§9.2），所以这里也一律 `str(Decimal)`，不转 float、不做数值归一。
    """
    if name == "measured_low":
        interval = judgment.measured_interval
        return None if interval is None else _text(interval.low)
    if name == "measured_high":
        interval = judgment.measured_interval
        return None if interval is None else _text(interval.high)
    if name == "measured_low_closed":
        interval = judgment.measured_interval
        return None if interval is None else _flag_text(interval.low_closed)
    if name == "measured_high_closed":
        interval = judgment.measured_interval
        return None if interval is None else _flag_text(interval.high_closed)
    if name == "allowed_low":
        interval = judgment.allowed_interval
        return None if interval is None else _text(interval.low)
    if name == "allowed_high":
        interval = judgment.allowed_interval
        return None if interval is None else _text(interval.high)
    if name == "allowed_low_closed":
        interval = judgment.allowed_interval
        return None if interval is None else _flag_text(interval.low_closed)
    if name == "allowed_high_closed":
        interval = judgment.allowed_interval
        return None if interval is None else _flag_text(interval.high_closed)
    if name == "standard_kind":
        return str(judgment.standard_kind.value)
    if name == "compare_target":
        return str(judgment.compare_target.value)
    if name == "judgment_type":
        return str(judgment.judgment_type.value)
    if name == "status":
        return str(judgment.status.value)
    if name == "exception_type":
        return None if judgment.exception_type is None else str(judgment.exception_type.value)
    if name == "severity":
        return str(judgment.severity.value)
    if name == "is_ctq":
        return _flag_text(judgment.is_ctq)
    value = getattr(judgment, name, None)
    return None if value is None else str(value)


def _record_field(record: Any, name: str) -> str | None:
    """一个记录级字段 ⇒ 与 `judgment_record` 列同形的**文本**。

    `duplicate` 不是 `RecordJudgment` 的字段 —— `RecordJudgment` 只有两列加四属性
    （`quality_status` / `workflow_status` / `judgments` / `ctq_veto` /
    `reason_code` / `reason`）。`duplicate` 是**落库列**，写侧
    （`judgment_service.py:2187`）用 `reason_code == DUPLICATE_RECORD` 从封闭码镜像
    得到。复现核对的是**已保存的那枚布尔**，因此这里必须与写侧**同一判据**，而不是
    "重跑一遍看看会不会又判成重复" —— 后者把"事实核对"降格成"行为观察"。

    `quality_status` / `workflow_status` 是枚举，取 `.value`（库里存的是值串），
    **不**用 `str(枚举)` —— 本项目的枚举 `str()` 带类名前缀，会与库列永远对不上。
    """
    if name == "duplicate":
        return _flag_text(record.reason_code == DUPLICATE_RECORD)
    value = getattr(record, name)
    if isinstance(value, bool):
        return _flag_text(value)
    if value is None:
        return None
    inner = getattr(value, "value", value)
    return None if inner is None else str(inner)


def _item_code_of(spec_items: tuple[Any, ...], spec_item_id: str) -> tuple[str, str]:
    for item in spec_items:
        if item.spec_item_id == spec_item_id:
            return item.item_code, str(item.standard_kind.value)
    return "", ""


def replay_run(
    session: Session,
    *,
    batch_id: str,
    run_id: str,
) -> ReplayReport | None:
    """复现一次运行；`None` ⇒ 这次运行（或这个批次）不存在（由调用方报错）。

    纯读：不写库、不翻转 `is_current`、不改任何历史行。
    """
    row = session.get(JudgmentRun, run_id)
    if row is None or row.batch_id != batch_id:
        return None

    input_text = str(row.input_snapshot)
    context_text = str(row.context_snapshot)

    # ---- 1) 解析（任一失败 ⇒ 无法复现，不填默认值） ------------------------ #
    try:
        parsed_input = parse_input_snapshot(input_text)
        parsed_context = parse_context_snapshot(context_text)
    except SnapshotError as exc:
        return ReplayReport(
            run_id=run_id,
            status=STATUS_UNREPRODUCIBLE,
            verification_ok=False,
            failed_checks=(exc.reason,),
            checked_items=0,
            mismatched_items=(),
            consistent=False,
            # 走不到比对阶段 ⇒ 两侧集合无从统计，如实为 (0, 0) —— 不猜、不填。
            record_counts=(0, 0),
            item_counts=(0, 0),
        )

    # ---- 2) 六条交叉校验（C1–C5） ------------------------------------------ #
    verification = verify_snapshots(
        input_text=input_text,
        input_digest=str(row.input_digest),
        parsed_input=parsed_input,
        parsed_context=parsed_context,
        run_batch_id=str(row.batch_id),
        run_spec_version=row.spec_version,
        run_policy_version=str(row.policy_version),
        policy_digest_of=policy_digest,
    )
    if not verification.ok:
        return ReplayReport(
            run_id=run_id,
            status=STATUS_UNREPRODUCIBLE,
            verification_ok=False,
            failed_checks=verification.failed_checks,
            checked_items=0,
            mismatched_items=(),
            consistent=False,
            # 走不到比对阶段 ⇒ 两侧集合无从统计，如实为 (0, 0) —— 不猜、不填。
            record_counts=(0, 0),
            item_counts=(0, 0),
        )

    # ---- 3) 重跑（复用封存的编排，不重写一遍） ------------------------------ #
    outcome = _judgment_compute(
        readings=parsed_input.readings,
        spec_items=parsed_context.spec_items,
        field_item_map=parsed_input.field_item_map,
        policy=parsed_context.policy,
    )
    if not isinstance(outcome, tuple):
        return ReplayReport(
            run_id=run_id,
            status=STATUS_UNREPRODUCIBLE,
            verification_ok=True,
            failed_checks=(FAIL_COMPUTE_BLOCKED,),
            checked_items=0,
            mismatched_items=(),
            consistent=False,
            # 走不到比对阶段 ⇒ 两侧集合无从统计，如实为 (0, 0) —— 不猜、不填。
            record_counts=(0, 0),
            item_counts=(0, 0),
        )
    recomputed = {item.record_key: item.record for item in outcome}

    # ---- 4) 与已保存结果逐条比对 -------------------------------------------- #
    view = JudgmentQueryService(session_factory=_same_session_factory(session)).get_run(
        batch_id, run_id
    )
    if view is None:
        return ReplayReport(
            run_id=run_id,
            status=STATUS_UNREPRODUCIBLE,
            verification_ok=True,
            failed_checks=("run_view_missing",),
            checked_items=0,
            mismatched_items=(),
            consistent=False,
            # 走不到比对阶段 ⇒ 两侧集合无从统计，如实为 (0, 0) —— 不猜、不填。
            record_counts=(0, 0),
            item_counts=(0, 0),
        )

    mismatches: list[ItemMismatch] = []
    checked = 0

    # ---- 4a) 记录集合：双向 + 数量 + 重复身份 ------------------------------ #
    # 只从"已保存的行"出发往重算结果里找会漏两个方向：删掉的行（单边循环走不到）
    # 与重复的身份（`{record_key: record}` 会静默取最后一条）。三者都不会让任何一条
    # 字段比对变红 —— 它们让比对**根本没发生**，所以必须在比对之前单独核一次。
    saved_keys = tuple(record.record_key for record in view.records)
    recomputed_keys = tuple(keyed.record_key for keyed in outcome)
    mismatches.extend(
        _completeness_of(
            saved_keys=saved_keys,
            recomputed_keys=recomputed_keys,
            missing_in_saved=FIELD_RECORD_MISSING_IN_SAVED,
            missing_in_recomputed=FIELD_RECORD_MISSING_IN_RECOMPUTED,
            duplicate_field=FIELD_DUPLICATE_RECORD,
            item_code_of=lambda key: ("", ""),
        )
    )
    recomputed = {item.record_key: item.record for item in outcome}

    # ---- 4b) 逐条记录：六字段 + 各项 -------------------------------------- #
    for record in view.records:
        recomputed_record = recomputed.get(record.record_key)
        if recomputed_record is None:
            continue  # 4a 已按"重算没有这一条"报告过
        for name in RECORD_COMPARE_FIELDS:
            saved_value: Any = getattr(record, name)
            saved_text = (
                _flag_text(saved_value) if isinstance(saved_value, bool) else _text(saved_value)
            )
            recomputed_text = _record_field(recomputed_record, name)
            if saved_text != recomputed_text:
                mismatches.append(
                    ItemMismatch(
                        record_key=record.record_key,
                        item_code="",
                        standard_kind="",
                        field=name,
                        saved=saved_text,
                        recomputed=recomputed_text,
                    )
                )

        # ---- 4c) 项集合：同样是双向 + 重复身份 ---------------------------- #
        saved_item_ids = tuple(item.spec_item_id for item in record.items)
        recomputed_item_ids = tuple(
            judgment.spec_item_id for judgment in recomputed_record.judgments
        )
        mismatches.extend(
            _completeness_of(
                saved_keys=saved_item_ids,
                recomputed_keys=recomputed_item_ids,
                missing_in_saved=FIELD_ITEM_MISSING_IN_SAVED,
                missing_in_recomputed=FIELD_ITEM_MISSING_IN_RECOMPUTED,
                duplicate_field=FIELD_DUPLICATE_ITEM,
                record_key=record.record_key,
                item_code_of=lambda key: _item_code_of(parsed_context.spec_items, key),
            )
        )
        by_item_id = dict(zip(recomputed_item_ids, recomputed_record.judgments, strict=True))
        for saved_item in record.items:
            recomputed_item = by_item_id.get(saved_item.spec_item_id)
            item_code, standard_kind = _item_code_of(
                parsed_context.spec_items, saved_item.spec_item_id
            )
            if recomputed_item is None:
                continue  # 4c 已按"重算没有这一项"报告过
            checked += 1
            for name in ITEM_RESULT_FIELDS:
                saved_text = _field_of(saved_item, name)
                recomputed_text = _judgment_field(recomputed_item, name)
                if saved_text != recomputed_text:
                    mismatches.append(
                        ItemMismatch(
                            record_key=record.record_key,
                            item_code=item_code,
                            standard_kind=standard_kind,
                            field=name,
                            saved=saved_text,
                            recomputed=recomputed_text,
                        )
                    )

    saved_item_total = sum(len(record.items) for record in view.records)
    recomputed_item_total = sum(len(keyed.record.judgments) for keyed in outcome)
    status = STATUS_INCONSISTENT if mismatches else STATUS_REPRODUCED
    return ReplayReport(
        run_id=run_id,
        status=status,
        verification_ok=True,
        failed_checks=(),
        checked_items=checked,
        mismatched_items=tuple(mismatches),
        consistent=status == STATUS_REPRODUCED and checked > 0,
        record_counts=(len(view.records), len(outcome)),
        item_counts=(saved_item_total, recomputed_item_total),
    )


def _duplicates(keys: Sequence[str]) -> tuple[str, ...]:
    """按入参出现顺序去重后的重复项 ⇒ 排序元组（保证报告可逐字节重复，见 R5）。"""
    counts: dict[str, int] = {}
    for key in keys:
        counts[key] = counts.get(key, 0) + 1
    return tuple(sorted(key for key, count in counts.items() if count > 1))


def _count_of(keys: Sequence[str], key: str) -> int:
    return sum(1 for candidate in keys if candidate == key)


def _completeness_of(
    *,
    saved_keys: Sequence[str],
    recomputed_keys: Sequence[str],
    missing_in_saved: str,
    missing_in_recomputed: str,
    duplicate_field: str,
    item_code_of: Callable[[str], tuple[str, str]],
    record_key: str = "",
) -> list[ItemMismatch]:
    """集合层面的双向缺口 + 重复身份 ⇒ 一组 `ItemMismatch`（顺序确定）。

    `missing_in_saved`（重算有、已保存没有）与 `missing_in_recomputed`（已保存有、
    重算没有）是**两个方向**，不能用一个"条数不同"盖过去：删两条同时增两条会让
    数量相等。重复身份单独一类，两侧各自的条数写在 `saved` / `recomputed` 里。
    """
    found: list[ItemMismatch] = []
    for key in sorted(set(recomputed_keys) - set(saved_keys)):
        item_code, standard_kind = item_code_of(key)
        found.append(
            ItemMismatch(
                record_key=record_key or key,
                item_code=item_code,
                standard_kind=standard_kind,
                field=missing_in_saved,
                saved="0",
                recomputed=str(_count_of(recomputed_keys, key)),
            )
        )
    for key in sorted(set(saved_keys) - set(recomputed_keys)):
        item_code, standard_kind = item_code_of(key)
        found.append(
            ItemMismatch(
                record_key=record_key or key,
                item_code=item_code,
                standard_kind=standard_kind,
                field=missing_in_recomputed,
                saved=str(_count_of(saved_keys, key)),
                recomputed="0",
            )
        )
    both = tuple(sorted(set(_duplicates(saved_keys)) | set(_duplicates(recomputed_keys))))
    for key in both:
        item_code, standard_kind = item_code_of(key)
        found.append(
            ItemMismatch(
                record_key=record_key or key,
                item_code=item_code,
                standard_kind=standard_kind,
                field=duplicate_field,
                saved=str(_count_of(saved_keys, key)),
                recomputed=str(_count_of(recomputed_keys, key)),
            )
        )
    return found


def _same_session_factory(session: Session) -> sessionmaker[Session]:
    """同库的新 session factory（读侧自己开关 session，不复用传入的那个）。"""
    return sessionmaker(bind=session.get_bind(), expire_on_commit=False, future=True)


def replay_with_factory(
    session_factory: sessionmaker[Session],
    *,
    batch_id: str,
    run_id: str,
) -> ReplayReport | None:
    """开一次 session 做完整复现，并在 `finally` 里关掉（照读侧既有纪律）。"""
    session = session_factory()
    try:
        return replay_run(session, batch_id=batch_id, run_id=run_id)
    finally:
        session.close()
