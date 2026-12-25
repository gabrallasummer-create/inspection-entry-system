"""M4-a3 历史结果比较（范围 §4.7.1–§4.7.6 / 契约二 §4.8.2）。

**本模块回答的唯一问题**：两次运行**已保存的结果**有什么不同。

它**不做**的事（第 3 版 W-3 的落点，也是本模块存在的理由）
----------------------------------------------------------

* **不重新判定读数**。三层数据全部来自已保存的行：项级 / 记录级取自
  `judgment_item` / `judgment_record`；批次级取自对该次运行**已保存记录行**调用
  封存内核 `rollup_batch` 的结果（即 `JudgmentQueryService.get_run` 的既有路径）。
* **不消费 replay 的产物**。`RunDifference` 里没有任何一个字段来自重算 ——
  重算只出现在 `judgment_replay.ReplayReport`，两者是并列的两个出参。

为什么这条边界必须硬
--------------------

若让 diff 走重算，当前算法一旦漂移，**两端的历史结果会被同一套当前算法同时替换**，
diff 于是恒为「无差异」。那比算错更危险：输出看起来一切正常，而真正要发现的历史
差异被抹平了。所以本模块连"顺手用一下重算结果"的口子都不开 —— 入参里根本
没有判定内核的位置。

对齐
----

跨版本比较时 `spec_item_id` 必然不同（新版本的标准项是新的行、新的 id），
所以对齐键是 `(record_key, item_code, standard_kind)`；`item_code` 不在
`judgment_item` 里（F3），只能由**该次运行自己的** `context_snapshot.spec_items[]`
解析 —— 查当前 `spec_item` 表会拿到"现在这一版"，那就不是"当时那次"了。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from src.application.judgment_query_service import (
    BatchJudgmentView,
    JudgmentItemView,
    JudgmentQueryService,
    JudgmentRecordView,
)
from src.application.judgment_snapshot_codec import (
    SnapshotError,
    parse_input_snapshot,
    readings_digest_of,
)
from src.infrastructure.db.judgment_tables import JudgmentRun

#: 项级**结果**字段（21 项）：任一变化 ⇒ 结论形态已不同，哪怕 `status` 相同。
ITEM_RESULT_FIELDS: tuple[str, ...] = (
    "status",
    "reason_code",
    "reason",
    "measured",
    "measured_low",
    "measured_high",
    "measured_low_closed",
    "measured_high_closed",
    "allowed_low",
    "allowed_high",
    "allowed_low_closed",
    "allowed_high_closed",
    "nominal",
    "deviation",
    "usl",
    "lsl",
    "exception_type",
    "severity",
    "is_ctq",
    "compare_target",
    "judgment_type",
)

#: 项级**身份**字段（3 项）：变了说明"比的是另一条标准"，与结果变化分开报告。
ITEM_IDENTITY_FIELDS: tuple[str, ...] = (
    "spec_item_id",
    "spec_version",
    "policy_version",
)

#: 对齐键的一部分，两侧按定义相等，不参与变化判定。
_ALIGN_KIND = "standard_kind"

CHANGE_ADDED = "added"
CHANGE_REMOVED = "removed"
CHANGE_CHANGED = "changed"
CHANGE_UNCHANGED = "unchanged"

AMBIGUITY_SNAPSHOT_MISSING = "snapshot_items_missing"
AMBIGUITY_UNKNOWN_SPEC_ITEM = "unknown_spec_item_id"
AMBIGUITY_DUPLICATE_KEY = "duplicate_alignment_key"


@dataclass(frozen=True, slots=True)
class FieldPair:
    """一个变了的结果字段：名字 + 两侧原值（十进制一律文本，不转 float）。"""

    field_name: str
    before: str | None
    after: str | None


@dataclass(frozen=True, slots=True)
class ItemDifference:
    """项级差异 —— **只有规则层**，没有 workflow（项级不存在处置层，D-9）。"""

    record_key: str
    item_code: str
    standard_kind: str
    before_spec_item_id: str | None
    after_spec_item_id: str | None
    change: str
    standard_identity_changed: bool
    result_changed: bool
    changed_fields: tuple[str, ...]
    field_pairs: tuple[FieldPair, ...]
    before_rule_status: str | None
    after_rule_status: str | None
    before_reason_code: str | None
    after_reason_code: str | None
    ambiguity_reason: str | None = None


@dataclass(frozen=True, slots=True)
class RecordDifference:
    """记录级差异 —— 两列 + 原因 + CTQ（`duplicate` 是记录级事实，也要带出）。"""

    record_key: str
    change: str
    before_quality_status: str | None
    after_quality_status: str | None
    before_workflow_status: str | None
    after_workflow_status: str | None
    before_duplicate: bool | None
    after_duplicate: bool | None
    before_reason_code: str | None
    after_reason_code: str | None
    before_reason: str | None
    after_reason: str | None
    before_ctq_veto: bool | None
    after_ctq_veto: bool | None
    items: tuple[ItemDifference, ...]


@dataclass(frozen=True, slots=True)
class BatchDifference:
    """批次级差异 —— 两侧都来自**已保存记录行的聚合**，不是重算。"""

    before_quality_status: str | None
    after_quality_status: str | None
    before_workflow_status: str | None
    after_workflow_status: str | None
    before_reason_code: str | None
    after_reason_code: str | None
    before_reason: str | None
    after_reason: str | None
    before_ctq_veto: bool | None
    after_ctq_veto: bool | None


@dataclass(frozen=True, slots=True)
class InputComparison:
    """输入侧三个分量 —— **故意分开**，因为 `input_digest` 混了六类输入（F2）。

    `readings_digest_equal` / `mapping_equal` 为 `None` 表示**无法判定**
    （该侧的 `input_snapshot` 解析不出来），此时不得猜成 True 或 False ——
    "不知道"与"没变"是两回事。原因落在 `input_parse_error`。
    """

    identity_digest_equal: bool
    readings_digest_equal: bool | None
    mapping_equal: bool | None
    input_change_scope: tuple[str, ...]
    input_parse_error: str | None = None


@dataclass(frozen=True, slots=True)
class RunDifference:
    """一次比较的完整结果 —— **历史事实**，不含任何重算产物。"""

    batch_id: str
    from_run_id: str
    to_run_id: str
    input: InputComparison
    spec_version_equal: bool
    spec_digest_equal: bool
    policy_version_equal: bool
    batch: BatchDifference | None
    records: tuple[RecordDifference, ...]
    ambiguous_items: tuple[ItemDifference, ...]
    #: **项级**计数 `(added, removed, changed, unchanged, ambiguous)` —— 五个槽**只数项**，
    #: 不掺记录级。混着数会得到"记录 1 条 + 项 2 条 = 3"这种说不清单位的结果；
    #: 记录级的变化逐条写在 `records[].change` 里，本来就不该压成一个总数。
    counts: tuple[int, int, int, int, int]


@dataclass(frozen=True, slots=True)
class RunSide:
    """一侧的取数结果：读侧视图 + 两份快照原文 + 运行行的身份列。"""

    run_id: str
    view: BatchJudgmentView
    input_snapshot: str
    context_snapshot: str
    spec_version: str | None
    policy_version: str
    input_digest: str


def load_run_side(session: Session, *, batch_id: str, run_id: str) -> RunSide | None:
    """按 `(batch_id, run_id)` 取一侧；`None` ⇒ 这次运行（或这个批次）不存在。

    `JudgmentRunView` 不含两份快照（只有摘要），所以这里**直读 `judgment_run` 行**
    取 `input_snapshot` / `context_snapshot`。这是本单元唯一的新增读路径：
    只读、不改封存源码、不新增列、不新增迁移。
    """
    row = session.get(JudgmentRun, run_id)
    if row is None or row.batch_id != batch_id:
        return None
    view = JudgmentQueryService(session_factory=_same_session_factory(session)).get_run(
        batch_id, run_id
    )
    if view is None:
        return None
    return RunSide(
        run_id=run_id,
        view=view,
        input_snapshot=str(row.input_snapshot),
        context_snapshot=str(row.context_snapshot),
        spec_version=row.spec_version,
        policy_version=str(row.policy_version),
        input_digest=str(row.input_digest),
    )


def _same_session_factory(session: Session) -> sessionmaker[Session]:
    """把"一次性 session"包成 `JudgmentQueryService` 需要的 factory。

    `get_run` 自己会开一个 session 并在 `finally` 里关掉；这里复用同一个
    `sessionmaker` 的**绑定**，因此与原 session 同库。包出来的 factory
    每次返回**新** session（不复用传入的那个），避免读侧把它关掉。
    """
    bind = session.get_bind()
    return sessionmaker(bind=bind, expire_on_commit=False, future=True)


def _item_code_index(context_snapshot: str) -> dict[str, tuple[str, str]] | None:
    """`spec_item_id -> (item_code, standard_kind)`；快照解析不出来 ⇒ `None`。"""
    from src.application.judgment_snapshot_codec import parse_context_snapshot

    if context_snapshot == "":
        return None
    try:
        parsed = parse_context_snapshot(context_snapshot)
    except SnapshotError:
        return None
    return {
        item.spec_item_id: (item.item_code, item.standard_kind.value) for item in parsed.spec_items
    }


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def _field_of(view: JudgmentItemView, name: str) -> str | None:
    value: Any = getattr(view, name)
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _compare_items(
    *,
    record_key: str,
    key: tuple[str, str],
    before: tuple[JudgmentItemView, ...],
    after: tuple[JudgmentItemView, ...],
) -> ItemDifference:
    """同一对齐键下的两侧条目 ⇒ 一条 `ItemDifference`（含歧义分支）。"""
    item_code, standard_kind = key
    if not before and not after:  # pragma: no cover - 调用方保证至少一侧非空
        raise AssertionError("两侧都为空时不该进入比较")
    if len(before) > 1 or len(after) > 1:
        return ItemDifference(
            record_key=record_key,
            item_code=item_code,
            standard_kind=standard_kind,
            before_spec_item_id=before[0].spec_item_id if before else None,
            after_spec_item_id=after[0].spec_item_id if after else None,
            change=CHANGE_CHANGED,
            standard_identity_changed=False,
            result_changed=False,
            changed_fields=(),
            field_pairs=(),
            before_rule_status=None,
            after_rule_status=None,
            before_reason_code=None,
            after_reason_code=None,
            ambiguity_reason=AMBIGUITY_DUPLICATE_KEY,
        )
    if not before or not after:
        only = after[0] if after else before[0]
        return ItemDifference(
            record_key=record_key,
            item_code=item_code,
            standard_kind=standard_kind,
            before_spec_item_id=only.spec_item_id if before else None,
            after_spec_item_id=only.spec_item_id if after else None,
            change=CHANGE_ADDED if after else CHANGE_REMOVED,
            standard_identity_changed=bool(before and after),
            result_changed=bool(before and after),
            changed_fields=(),
            field_pairs=(),
            before_rule_status=only.status if before else None,
            after_rule_status=only.status if after else None,
            before_reason_code=only.reason_code if before else None,
            after_reason_code=only.reason_code if after else None,
        )
    left, right = before[0], after[0]
    changed_fields = tuple(
        name for name in ITEM_RESULT_FIELDS if _field_of(left, name) != _field_of(right, name)
    )
    identity_changed = any(
        _field_of(left, name) != _field_of(right, name) for name in ITEM_IDENTITY_FIELDS
    )
    result_changed = bool(changed_fields)
    change = CHANGE_CHANGED if (result_changed or identity_changed) else CHANGE_UNCHANGED
    return ItemDifference(
        record_key=record_key,
        item_code=item_code,
        standard_kind=standard_kind,
        before_spec_item_id=left.spec_item_id,
        after_spec_item_id=right.spec_item_id,
        change=change,
        standard_identity_changed=identity_changed,
        result_changed=result_changed,
        changed_fields=changed_fields,
        field_pairs=tuple(
            FieldPair(
                field_name=name,
                before=_field_of(left, name),
                after=_field_of(right, name),
            )
            for name in changed_fields
        ),
        before_rule_status=left.status,
        after_rule_status=right.status,
        before_reason_code=left.reason_code,
        after_reason_code=right.reason_code,
    )


def _group_items(
    record: JudgmentRecordView,
    index: dict[str, tuple[str, str]] | None,
) -> tuple[dict[tuple[str, str], list[JudgmentItemView]], list[JudgmentItemView]]:
    """一条记录的项 ⇒ `{(item_code, standard_kind): [视图]}`，解析不出的单列。"""
    grouped: dict[tuple[str, str], list[JudgmentItemView]] = {}
    unresolved: list[JudgmentItemView] = []
    for item in record.items:
        if index is None:
            unresolved.append(item)
            continue
        mapping = index.get(item.spec_item_id)
        if mapping is None:
            unresolved.append(item)
            continue
        grouped.setdefault(mapping, []).append(item)
    return grouped, unresolved


def _ambiguous_of(
    *,
    record_key: str,
    item: JudgmentItemView,
    index: dict[str, tuple[str, str]] | None,
) -> ItemDifference:
    reason = AMBIGUITY_SNAPSHOT_MISSING if index is None else AMBIGUITY_UNKNOWN_SPEC_ITEM
    return ItemDifference(
        record_key=record_key,
        item_code="",
        standard_kind=item.standard_kind,
        before_spec_item_id=None,
        after_spec_item_id=None,
        change=CHANGE_CHANGED,
        standard_identity_changed=False,
        result_changed=False,
        changed_fields=(),
        field_pairs=(),
        before_rule_status=None,
        after_rule_status=None,
        before_reason_code=None,
        after_reason_code=None,
        ambiguity_reason=reason,
    )


def compute_run_difference(*, from_side: RunSide, to_side: RunSide) -> RunDifference:
    """两侧已取好的数据 ⇒ `RunDifference`（**纯函数**：无 IO、无时钟、无配置）。"""
    from_index = _item_code_index(from_side.context_snapshot)
    to_index = _item_code_index(to_side.context_snapshot)

    from_records = {rec.record_key: rec for rec in from_side.view.records}
    to_records = {rec.record_key: rec for rec in to_side.view.records}

    records: list[RecordDifference] = []
    ambiguous: list[ItemDifference] = []
    counts = {CHANGE_ADDED: 0, CHANGE_REMOVED: 0, CHANGE_CHANGED: 0, CHANGE_UNCHANGED: 0}

    for record_key in sorted(set(from_records) | set(to_records)):
        left = from_records.get(record_key)
        right = to_records.get(record_key)
        left_grouped: dict[tuple[str, str], list[JudgmentItemView]] = {}
        right_grouped: dict[tuple[str, str], list[JudgmentItemView]] = {}
        if left is not None:
            left_grouped, unresolved = _group_items(left, from_index)
            for item in unresolved:
                ambiguous.append(_ambiguous_of(record_key=record_key, item=item, index=from_index))
        if right is not None:
            right_grouped, unresolved = _group_items(right, to_index)
            for item in unresolved:
                ambiguous.append(_ambiguous_of(record_key=record_key, item=item, index=to_index))

        items: list[ItemDifference] = []
        for key in sorted(set(left_grouped) | set(right_grouped)):
            difference = _compare_items(
                record_key=record_key,
                key=key,
                before=tuple(left_grouped.get(key, ())),
                after=tuple(right_grouped.get(key, ())),
            )
            # 三类歧义**同一个出口**：`ambiguous_items`。
            # 早先"重复对齐键"被塞回 `records[].items`（因为它有对齐键，看着能放下），
            # 另外两类（快照缺 / id 不在快照里）进 `ambiguous_items` ⇒ 同一个概念两个
            # 出口，调用方要按"能不能比"分两处找。现在凡 `ambiguity_reason` 非空的一律
            # 不进 `items`、`不进计数`，`items` 里只剩**真正比过的**项。
            if difference.ambiguity_reason is None:
                items.append(difference)
                counts[difference.change] += 1
            else:
                ambiguous.append(difference)

        if left is None or right is None:
            change = CHANGE_ADDED if right is not None else CHANGE_REMOVED
        elif _record_changed(left, right, items):
            change = CHANGE_CHANGED
        else:
            change = CHANGE_UNCHANGED

        records.append(
            RecordDifference(
                record_key=record_key,
                change=change,
                before_quality_status=left.quality_status if left else None,
                after_quality_status=right.quality_status if right else None,
                before_workflow_status=left.workflow_status if left else None,
                after_workflow_status=right.workflow_status if right else None,
                before_duplicate=left.duplicate if left else None,
                after_duplicate=right.duplicate if right else None,
                before_reason_code=left.reason_code if left else None,
                after_reason_code=right.reason_code if right else None,
                before_reason=left.reason if left else None,
                after_reason=right.reason if right else None,
                before_ctq_veto=left.ctq_veto if left else None,
                after_ctq_veto=right.ctq_veto if right else None,
                items=tuple(items),
            )
        )

    return RunDifference(
        batch_id=from_side.view.batch_id,
        from_run_id=from_side.run_id,
        to_run_id=to_side.run_id,
        input=_compare_input(from_side=from_side, to_side=to_side),
        spec_version_equal=from_side.spec_version == to_side.spec_version,
        spec_digest_equal=_spec_digest_of(from_side) == _spec_digest_of(to_side),
        policy_version_equal=from_side.policy_version == to_side.policy_version,
        batch=_batch_difference(from_side.view, to_side.view),
        records=tuple(records),
        ambiguous_items=tuple(ambiguous),
        counts=(
            counts[CHANGE_ADDED],
            counts[CHANGE_REMOVED],
            counts[CHANGE_CHANGED],
            counts[CHANGE_UNCHANGED],
            len(ambiguous),
        ),
    )


def _record_fields(record: JudgmentRecordView) -> tuple[object, ...]:
    """记录级参与比较的字段（`duplicate` 也在内 —— 它是记录级事实，不是项级派生）。"""
    return (
        record.quality_status,
        record.workflow_status,
        record.duplicate,
        record.ctq_veto,
        record.reason_code,
        record.reason,
    )


def _record_changed(
    left: JudgmentRecordView,
    right: JudgmentRecordView,
    items: list[ItemDifference],
) -> bool:
    """记录级是否算"结论变了" —— **只认结果变化，不认身份变化**。

    两级回答的是两个不同的问题（契约二 §4.8.2）：

    * 记录级：这条记录**判出来**的结论变了吗（六字段 + 各项的 21 项结果）；
    * 项级：这一条比的是不是**同一条标准**（`spec_item_id` / `spec_version` /
      `policy_version` 三项身份）。

    换了一版标准 id 而 21 项结果全等 ⇒ 记录级**没变**，身份变化由
    `ItemDifference.standard_identity_changed` 单独带出。若把身份变化也算进记录级，
    "换版本号但结论一致"就会被显示成"结论变了"，两类变化又混成一个数 —— 正是
    `input_digest` 混六类输入那个坑在差异侧的翻版。

    歧义项（`ambiguity_reason` 非空）**不**参与本判定：它没有对齐键，说不出"变了什么"，
    把它算进 `changed` 等于用一条无法解释的项去翻转记录级结论。它单独进
    `ambiguous_items`，由调用方决定是否阻断。
    """
    if _record_fields(left) != _record_fields(right):
        return True
    return any(
        item.ambiguity_reason is None
        and (item.result_changed or item.change in (CHANGE_ADDED, CHANGE_REMOVED))
        for item in items
    )


def _batch_difference(before: BatchJudgmentView, after: BatchJudgmentView) -> BatchDifference:
    return BatchDifference(
        before_quality_status=before.quality_status,
        after_quality_status=after.quality_status,
        before_workflow_status=before.workflow_status,
        after_workflow_status=after.workflow_status,
        before_reason_code=_text(before.reason_code),
        after_reason_code=_text(after.reason_code),
        before_reason=before.reason,
        after_reason=after.reason,
        before_ctq_veto=before.ctq_veto,
        after_ctq_veto=after.ctq_veto,
    )


def _spec_digest_of(side: RunSide) -> str | None:
    try:
        return parse_input_snapshot(side.input_snapshot).spec_digest
    except SnapshotError:
        return None


def _compare_input(*, from_side: RunSide, to_side: RunSide) -> InputComparison:
    """三分量比较；任一侧的 `input_snapshot` 解析不出来 ⇒ 该分量为 `None`。"""
    identity_equal = from_side.input_digest == to_side.input_digest
    try:
        left = parse_input_snapshot(from_side.input_snapshot)
        right = parse_input_snapshot(to_side.input_snapshot)
    except SnapshotError as exc:
        return InputComparison(
            identity_digest_equal=identity_equal,
            readings_digest_equal=None,
            mapping_equal=None,
            input_change_scope=(),
            input_parse_error=exc.reason,
        )
    readings_equal = readings_digest_of(left.readings) == readings_digest_of(right.readings)
    mapping_equal = dict(left.field_item_map) == dict(right.field_item_map)
    scope: list[str] = []
    if not readings_equal:
        scope.append("readings")
    if not mapping_equal:
        scope.append("mapping")
    if left.spec_version != right.spec_version:
        scope.append("spec_version")
    if left.policy_version != right.policy_version:
        scope.append("policy_version")
    if left.spec_digest != right.spec_digest:
        scope.append("spec_digest")
    return InputComparison(
        identity_digest_equal=identity_equal,
        readings_digest_equal=readings_equal,
        mapping_equal=mapping_equal,
        input_change_scope=tuple(scope),
    )


def diff_runs(
    session_factory: sessionmaker[Session],
    *,
    batch_id: str,
    from_run_id: str,
    to_run_id: str,
) -> RunDifference | None:
    """两次运行的差异；任一侧不存在 ⇒ `None`（由调用方决定报错还是别的处理）。"""
    session = session_factory()
    try:
        from_side = load_run_side(session, batch_id=batch_id, run_id=from_run_id)
        to_side = load_run_side(session, batch_id=batch_id, run_id=to_run_id)
    finally:
        session.close()
    if from_side is None or to_side is None:
        return None
    return compute_run_difference(from_side=from_side, to_side=to_side)
