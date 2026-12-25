"""M4-a3 三层差异与历史复现（契约二 §4.8.2 / 契约三 §4.8.3，A 组 + R 组用例）。

两组用例的分工
--------------

* **A 组（历史结果比较）**：全部用**已落库的保存行**构造，不经过判定。
  这样"哪些字段变了"可以被精确控制（只改 `usl`、只改开闭边界……），
  也不会被判定逻辑顺手修正掉。
* **R 组（复现）**：先跑一次封存的 `_compute` 得到"当时的结论"，再按它落库 ——
  于是"已保存结果"与"重跑结果"天然一致；R3 / R4 / R9 / R10 只改**已保存的那一行**，
  复现就必须报 `inconsistent`。这组用例证明的是"复现会核对哪些字段"。

为什么不走真实 `run_batch` 来造数据
------------------------------------

`run_batch` 会命中幂等键（§15.3）并在复用时**读回旧行**，用它造"两次运行"要么
得换批次、要么得改输入，控制力都在判定侧而不在保存侧。而本单元要验的恰恰是
**保存侧**：读的是已保存行、比的是已保存行、批次级是已保存记录行的聚合。
所以这里直接落库，判定只用于 R 组生成"一份可信的历史"。

两次运行为什么不能"五项身份完全相同"（落库前提，不是被测对象）
------------------------------------------------------------

幂等唯一键 `uq_judgment_record_identity` = `(batch_id, record_key, spec_version,
policy_version, input_digest)`（`judgment_tables.py:253-260`）。同一批次、同一输入
再跑一次在语义上**不是第二次运行**，而是**复用同一组行** —— 库里根本落不进第二行
（`sqlite3.IntegrityError: UNIQUE constraint failed: ...`）。

因此这两类用例的构造方式不同：

* **被测点就在输入身份上**（A2 读数 / A2b 映射 / A2c 标准内容 / A4 策略）：
  两侧**本来就不一样**，唯一键自然不冲突；
* **被测点不在输入身份上**（A5 / A6 系列 / A7 / A8–A10 / A12–A14 / A18）：
  被测的是"已保存行差了什么"，而输入侧必须给两次运行让出一条身份差异。
  让法有两种，本文件按**能否由被测字段自身造出来**选：
  - 变的那一项本身就是**标准内容**（A6 的 `usl` / A6b 开闭 / A6c 比较目标 /
    A6e `is_ctq`）⇒ 直接换一个 `SpecItem` 造第二次运行（`spec_digest` 变），
    身份保持相同，于是 `changed_fields` 是**唯一**差异，断言最强；
  - 变的那一项只是**结果**（A6d 的 `severity`）⇒ 标准内容无从下手，
    改用"两套 `spec_version` 字符串、判据内容相同"的版本差异来让位（即 A1 的构造）。
  无论哪种，**用例只对被测字段下断言**，让位用的身份差异不进断言。
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from src.application.judgment_diff import (
    AMBIGUITY_DUPLICATE_KEY,
    AMBIGUITY_SNAPSHOT_MISSING,
    AMBIGUITY_UNKNOWN_SPEC_ITEM,
    ITEM_IDENTITY_FIELDS,
    ITEM_RESULT_FIELDS,
    diff_runs,
    load_run_side,
)
from src.application.judgment_query_service import JudgmentItemView
from src.application.judgment_replay import (
    FAIL_COMPUTE_BLOCKED,
    FIELD_DUPLICATE_ITEM,
    FIELD_DUPLICATE_RECORD,
    FIELD_ITEM_MISSING_IN_RECOMPUTED,
    FIELD_ITEM_MISSING_IN_SAVED,
    FIELD_RECORD_MISSING_IN_RECOMPUTED,
    FIELD_RECORD_MISSING_IN_SAVED,
    STATUS_INCONSISTENT,
    STATUS_REPRODUCED,
    STATUS_UNREPRODUCIBLE,
    _completeness_of,
    replay_run,
    replay_with_factory,
)
from src.application.judgment_service import (
    Reading,
    _canonical_context_of,
    _canonical_input_of,
    _compute,
    spec_digest_of,
)
from src.application.judgment_service import (
    _item_row as _production_item_row,
)
from src.domain.judgment.engine import RecordJudgment, rollup_batch
from src.domain.judgment.types import (
    DUPLICATE_RECORD,
    CompareTarget,
    JudgmentPolicy,
    QualityStatus,
    SpecItem,
    StandardKind,
    UnilateralUpper,
    WorkflowStatus,
    policy_digest,
)
from src.infrastructure.db.base import Base
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.db.judgment_tables import (
    JudgmentItem,
    JudgmentRecord,
    JudgmentRun,
)

BATCH = "syn-batch-rd"
SPEC_VERSION_A = "SYN-RD-V1"
SPEC_VERSION_B = "SYN-RD-V2"
ITEM_CODE = "syn_rd_item"
FIELD = "syn-rd-field"
NOW = datetime(2026, 1, 1)

POLICY = JudgmentPolicy(
    minor_band_width_ratio=Decimal("0.20"),
    formula_precision=28,
    unit_table=None,
    unit_dimensions=None,
)
POLICY_VERSION = policy_digest(POLICY)


# --------------------------------------------------------------------------- #
# 夹具与落库助手                                                                #
# --------------------------------------------------------------------------- #


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """一次性 sqlite + session factory（照 `test_judgment_access_service.py` 的写法）。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'm4a3-rd.db'}")
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False, future=True)
    finally:
        engine.dispose()


def _insert(factory: sessionmaker[Session], *rows: Any) -> None:
    with factory() as session:
        session.add_all(list(rows))
        session.commit()


def _batch_row(batch_id: str = BATCH) -> ScanBatch:
    return ScanBatch(
        id=batch_id,
        source="upload",
        uploaded_by="syn-tester",
        file_name="syn.png",
        file_digest=f"syn-digest-{batch_id}",
        ingest_identity=f"syn-identity-{batch_id}",
        digest_protocol="page-bundle-v1",
        byte_size=64,
        page_count=1,
        status="done",
        attempt_count=1,
        failed_stage=None,
        failure_reason=None,
        detection_date=None,
        detection_date_source=None,
        trace_id=f"syn-trace-{batch_id}",
        attempt_token=f"syn-token-{batch_id}",
        created_at=NOW,
        updated_at=NOW,
    )


def _reading(
    *,
    field_name: str = FIELD,
    value: str = "0.01",
    page_no: int = 1,
    group_key: str | None = None,
    record_no: int | None = None,
) -> Reading:
    return Reading(
        page_no=page_no,
        field_name=field_name,
        raw_text=value,
        normalized_value=value,
        unit="mm",
        value_qualifier="none",
        value_uncertainty=None,
        uncertainty_invalid=False,
        needs_review=False,
        review_reasons=(),
        group_key=group_key,
        record_no=record_no,
    )


def _spec_item(
    *,
    item_code: str = ITEM_CODE,
    usl: str = "0.05",
    spec_item_id: str | None = None,
    closed: bool = True,
    compare_target: CompareTarget = CompareTarget.MEASURED,
    is_ctq: bool = False,
    spec_version: str = SPEC_VERSION_A,
) -> SpecItem:
    return SpecItem(
        spec_item_id=spec_item_id or f"syn-spec-item-{item_code}",
        spec_version=spec_version,
        standard_kind=StandardKind.CUSTOMER,
        item_code=item_code,
        item_name=f"SYNTHETIC {item_code}",
        unit="mm",
        is_ctq=is_ctq,
        compare_target=compare_target,
        criterion=UnilateralUpper(usl=Decimal(usl), closed=closed),
    )


def _context_text(*, items: tuple[SpecItem, ...], spec_version: str = SPEC_VERSION_A) -> str:
    return _canonical_context_of(
        policy=POLICY,
        spec_version=spec_version,
        spec_digest=spec_digest_of(items),
        spec_items=items,
    )


def _input_text(
    *,
    readings: tuple[Reading, ...],
    mapping: dict[str, str],
    spec_digest: str,
    spec_version: str = SPEC_VERSION_A,
) -> str:
    return _canonical_input_of(
        batch_id=BATCH,
        readings=readings,
        field_item_map=mapping,
        spec_version=spec_version,
        policy_version=POLICY_VERSION,
        spec_digest=spec_digest,
    )


def _item_view(**overrides: Any) -> JudgmentItemView:
    defaults: dict[str, Any] = {
        "spec_item_id": f"syn-spec-item-{ITEM_CODE}",
        "spec_version": SPEC_VERSION_A,
        "policy_version": POLICY_VERSION,
        "standard_kind": "customer",
        "compare_target": "measured",
        "judgment_type": "unilateral_upper",
        "is_ctq": False,
        "status": "pass",
        "measured": "0.01",
        "measured_low": None,
        "measured_high": None,
        "measured_low_closed": False,
        "measured_high_closed": False,
        "allowed_low": None,
        "allowed_high": "0.05",
        "allowed_low_closed": False,
        "allowed_high_closed": True,
        "nominal": None,
        "deviation": None,
        "usl": "0.05",
        "lsl": None,
        "exception_type": None,
        "severity": "info",
        "reason_code": None,
        "reason": "",
    }
    defaults.update(overrides)
    return JudgmentItemView(**defaults)


def _item_row(record_id: str, view: JudgmentItemView) -> JudgmentItem:
    return JudgmentItem(
        id=f"{record_id}-item-{view.spec_item_id}",
        record_id=record_id,
        spec_item_id=view.spec_item_id,
        spec_version=view.spec_version,
        policy_version=view.policy_version,
        standard_kind=view.standard_kind,
        compare_target=view.compare_target,
        judgment_type=view.judgment_type,
        is_ctq=view.is_ctq,
        status=view.status,
        measured=view.measured,
        measured_low=view.measured_low,
        measured_high=view.measured_high,
        measured_low_closed=view.measured_low_closed,
        measured_high_closed=view.measured_high_closed,
        allowed_low=view.allowed_low,
        allowed_high=view.allowed_high,
        allowed_low_closed=view.allowed_low_closed,
        allowed_high_closed=view.allowed_high_closed,
        nominal=view.nominal,
        deviation=view.deviation,
        usl=view.usl,
        lsl=view.lsl,
        exception_type=view.exception_type,
        severity=view.severity,
        reason_code=view.reason_code,
        reason=view.reason,
        created_at=NOW,
    )


def _write_run(
    factory: sessionmaker[Session],
    *,
    run_id: str,
    records: tuple[tuple[str, tuple[JudgmentItemView, ...]], ...],
    input_text: str,
    context_text: str,
    spec_version: str = SPEC_VERSION_A,
    policy_version: str = POLICY_VERSION,
    quality_status: str = "pass",
    workflow_status: str = "pass",
    reason_code: str | None = None,
    reason: str = "",
    duplicate: bool = False,
    ctq_veto: bool = False,
    is_current: bool = False,
    batch_id: str = BATCH,
    record_extras: dict[str, dict[str, Any]] | None = None,
    built_items: dict[str, tuple[Any, ...]] | None = None,
) -> None:
    """落一次运行的全部行（运行行 + 记录行 + 项行）；`judgment_run` 的摘要按文本现算。

    `quality_status` / `workflow_status` / `reason_code` / `reason` / `duplicate` /
    `ctq_veto` 是**记录级**六列（`RecordJudgment` 逐条给出），所以除默认值之外还提供
    `record_extras`：按 `record_key` 覆盖。R 组一次运行有多条记录且结论不同
    （一条合格、一条越界），全部套 `outcome[0]` 会让其中一条落错 ⇒ 复现必然不一致。
    """
    rows: list[Any] = [
        JudgmentRun(
            id=run_id,
            batch_id=batch_id,
            spec_version=spec_version,
            policy_version=policy_version,
            input_digest=sha256(input_text.encode("utf-8")).hexdigest(),
            input_snapshot=input_text,
            context_snapshot=context_text,
            status="ok",
            blocked_code=None,
            blocked_detail=None,
            record_count=len(records),
            is_current=is_current,
            started_at=NOW,
            finished_at=NOW,
        )
    ]
    for record_key, items in records:
        record_id = f"{run_id}-{record_key}"
        extra = (record_extras or {}).get(record_key, {})
        rows.append(
            JudgmentRecord(
                id=record_id,
                batch_id=batch_id,
                record_key=record_key,
                run_id=run_id,
                spec_version=spec_version,
                policy_version=policy_version,
                input_digest=sha256(input_text.encode("utf-8")).hexdigest(),
                quality_status=extra.get("quality_status", quality_status),
                workflow_status=extra.get("workflow_status", workflow_status),
                duplicate=extra.get("duplicate", duplicate),
                ctq_veto=extra.get("ctq_veto", ctq_veto),
                reason_code=extra.get("reason_code", reason_code),
                reason=extra.get("reason", reason),
                created_at=NOW,
                updated_at=NOW,
            )
        )
        prebuilt = (built_items or {}).get(record_key)
        if prebuilt is not None:
            rows.extend(prebuilt)
        else:
            rows.extend(_item_row(record_id, item) for item in items)
    _insert(factory, *rows)


def _both_sides(
    factory: sessionmaker[Session],
    *,
    before_items: tuple[JudgmentItemView, ...],
    after_items: tuple[JudgmentItemView, ...],
    before_context: str,
    after_context: str,
    before_input: str,
    after_input: str,
    before_spec_version: str = SPEC_VERSION_A,
    after_spec_version: str = SPEC_VERSION_A,
    before_record_extra: dict[str, Any] | None = None,
    after_record_extra: dict[str, Any] | None = None,
    before_records: tuple[tuple[str, tuple[JudgmentItemView, ...]], ...] | None = None,
    after_records: tuple[tuple[str, tuple[JudgmentItemView, ...]], ...] | None = None,
) -> Any:
    """落两次运行并返回 `RunDifference`（`before` = run-a，`after` = run-b）。"""
    _insert(factory, _batch_row())
    _write_run(
        factory,
        run_id="run-a",
        records=before_records or (("p:1", before_items),),
        input_text=before_input,
        context_text=before_context,
        spec_version=before_spec_version,
        **(before_record_extra or {}),
    )
    _write_run(
        factory,
        run_id="run-b",
        records=after_records or (("p:1", after_items),),
        input_text=after_input,
        context_text=after_context,
        spec_version=after_spec_version,
        is_current=True,
        **(after_record_extra or {}),
    )
    result = diff_runs(factory, batch_id=BATCH, from_run_id="run-a", to_run_id="run-b")
    assert result is not None
    return result


def _side_texts(
    *,
    items: tuple[SpecItem, ...],
    spec_version: str,
    readings: tuple[Reading, ...],
    mapping: dict[str, str],
) -> tuple[str, str]:
    """一侧的 `(context_text, input_text)`；**两份快照的 `spec_version` 同源**。

    两份快照里都有 `spec_version`（C5 会拿它与运行行对账），手写成不同值会让
    "让位用的版本差异"顺手把 C5 也弄挂 —— 那时失败的是夹具，不是被测代码。
    """
    spec_digest = spec_digest_of(items)
    return (
        _context_text(items=items, spec_version=spec_version),
        _input_text(
            readings=readings,
            mapping=mapping,
            spec_digest=spec_digest,
            spec_version=spec_version,
        ),
    )


def _default_input(*, readings: tuple[Reading, ...] | None = None) -> str:
    used = readings if readings is not None else (_reading(),)
    return _input_text(
        readings=used,
        mapping={FIELD: ITEM_CODE},
        spec_digest=spec_digest_of((_spec_item(),)),
    )


def _default_context() -> str:
    return _context_text(items=(_spec_item(),))


# --------------------------------------------------------------------------- #
# A 组：历史结果比较                                                             #
# --------------------------------------------------------------------------- #


def test_a1_two_saved_runs_with_identical_results_are_unchanged(
    factory: sessionmaker[Session],
) -> None:
    """A1：**两个明确保存、结果相同的运行** ⇒ 结论不变（不是"自己跟自己比"）。

    构造照 §7.1 A1：同一批次、同一读数与映射、**两套 `spec_version` 字符串但判据内容
    相同** ⇒ `spec_digest` 相同、两次运行都落库、结果逐条相同。

    "两套版本字符串"不是可选项：同批次同输入再跑一次在库里是**复用同一组行**，
    落不进第二次运行（见模块开头"两次运行为什么不能五项身份完全相同"）。

    两级分开看才是本条要验的东西：**记录级不变**（结论没变）+ **项级报身份变了**
    （比的是另一版标准）—— 若把身份变化也算进记录级，这里就会显示成"结论变了"。
    """
    readings = (_reading(),)
    mapping = {FIELD: ITEM_CODE}
    # 两侧 `spec_item_id` **相同**：`spec_digest_of` 的口径含 `spec_item_id` 而**不含**
    # `spec_version`（`judgment_service.py:625-627`），换 id 会连 `spec_digest` 一起变，
    # 于是 `input_change_scope` 不再只有 `spec_version` —— 那就测不到"只有版本身份变"了。
    before_context, before_input = _side_texts(
        items=(_spec_item(spec_version=SPEC_VERSION_A),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    after_context, after_input = _side_texts(
        items=(_spec_item(spec_version=SPEC_VERSION_B),),
        spec_version=SPEC_VERSION_B,
        readings=readings,
        mapping=mapping,
    )
    difference = _both_sides(
        factory,
        before_items=(_item_view(spec_version=SPEC_VERSION_A),),
        after_items=(_item_view(spec_version=SPEC_VERSION_B),),
        before_context=before_context,
        after_context=after_context,
        before_input=before_input,
        after_input=after_input,
        before_spec_version=SPEC_VERSION_A,
        after_spec_version=SPEC_VERSION_B,
    )
    assert difference.from_run_id == "run-a"
    assert difference.to_run_id == "run-b"
    # 记录级：结论（六字段 + 各项结果）没变。
    assert difference.records[0].change == "unchanged"
    # 项级：身份变了、结果没变 —— 两类**分别可见**。
    item = difference.records[0].items[0]
    assert item.standard_identity_changed is True
    assert item.result_changed is False
    assert item.changed_fields == ()
    assert difference.input.readings_digest_equal is True
    assert difference.input.input_change_scope == ("spec_version",)
    assert difference.spec_version_equal is False
    # 项级计数：这一条项**变了**（身份变了），所以进 `changed` 而不是 `unchanged`。
    assert difference.counts[2] == 1
    assert difference.counts[3] == 0


def test_a2_changed_readings_are_reported_as_readings(
    factory: sessionmaker[Session],
) -> None:
    """A2：读数改了 ⇒ `readings_digest_equal=False` 且 scope 含 `readings`。"""
    context = _default_context()
    difference = _both_sides(
        factory,
        before_items=(_item_view(),),
        after_items=(_item_view(status="fail", measured="0.09"),),
        before_context=context,
        after_context=context,
        before_input=_default_input(),
        after_input=_default_input(readings=(_reading(value="0.09"),)),
    )
    assert difference.input.readings_digest_equal is False
    assert "readings" in difference.input.input_change_scope
    assert difference.records[0].items[0].change == "changed"


def test_a2b_only_the_mapping_changed(factory: sessionmaker[Session]) -> None:
    """A2b：只改映射 ⇒ 输入变了但**读数没变**（两个判据必须能分开）。"""
    context = _default_context()
    readings = (_reading(),)
    difference = _both_sides(
        factory,
        before_items=(_item_view(),),
        after_items=(_item_view(),),
        before_context=context,
        after_context=context,
        before_input=_input_text(
            readings=readings,
            mapping={FIELD: ITEM_CODE},
            spec_digest=spec_digest_of((_spec_item(),)),
        ),
        after_input=_input_text(
            readings=readings,
            mapping={FIELD: "syn_rd_other"},
            spec_digest=spec_digest_of((_spec_item(),)),
        ),
    )
    assert difference.input.identity_digest_equal is False
    assert difference.input.readings_digest_equal is True
    assert difference.input.mapping_equal is False
    assert difference.input.input_change_scope == ("mapping",)
    # 已保存的两侧**项行完全相同**（身份三项也没变）⇒ 项级必须是 `unchanged`。
    # 这条是 A21 变异体（把"结论相同"硬写成 `changed`）的落点：A1 的项级本来就因为
    # 换版本而是 `changed`，抓不到它；只有"两侧真的一致"这组才抓得到。
    item = difference.records[0].items[0]
    assert item.change == "unchanged"
    assert item.standard_identity_changed is False
    assert item.result_changed is False
    assert difference.records[0].change == "unchanged"


def test_a2c_only_the_standard_content_changed(factory: sessionmaker[Session]) -> None:
    """A2c：只改标准内容 ⇒ 读数没变，但 `spec_digest` 变了（"身份当内容"的防线）。"""
    readings = (_reading(),)
    difference = _both_sides(
        factory,
        before_items=(_item_view(),),
        after_items=(_item_view(usl="0.06", allowed_high="0.06"),),
        before_context=_context_text(items=(_spec_item(usl="0.05"),)),
        after_context=_context_text(items=(_spec_item(usl="0.06"),)),
        before_input=_input_text(
            readings=readings,
            mapping={FIELD: ITEM_CODE},
            spec_digest=spec_digest_of((_spec_item(usl="0.05"),)),
        ),
        after_input=_input_text(
            readings=readings,
            mapping={FIELD: ITEM_CODE},
            spec_digest=spec_digest_of((_spec_item(usl="0.06"),)),
        ),
    )
    assert difference.input.readings_digest_equal is True
    assert difference.spec_digest_equal is False
    assert difference.input.input_change_scope == ("spec_digest",)


def test_a4_a_different_policy_is_visible(factory: sessionmaker[Session]) -> None:
    """A4：策略不同 ⇒ `policy_version_equal=False`。"""
    inputs = _default_input()
    context = _default_context()
    _insert(factory, _batch_row())
    _write_run(
        factory,
        run_id="run-a",
        records=(("p:1", (_item_view(),)),),
        input_text=inputs,
        context_text=context,
    )
    _write_run(
        factory,
        run_id="run-b",
        records=(("p:1", (_item_view(policy_version="syn-other-policy"),)),),
        input_text=inputs,
        context_text=context,
        policy_version="syn-other-policy",
        is_current=True,
    )
    difference = diff_runs(factory, batch_id=BATCH, from_run_id="run-a", to_run_id="run-b")
    assert difference is not None
    assert difference.policy_version_equal is False


def test_a5_added_and_removed_records_are_not_merged_into_changed(
    factory: sessionmaker[Session],
) -> None:
    """A5：记录新增 / 消失 ⇒ `added` / `removed`，**不**被并进 `changed`。

    p:1 两侧的已保存行完全一样 ⇒ 唯一键会冲突，所以 after 侧用 `SPEC_VERSION_B`
    让出身份差异（判据内容相同，见模块开头说明）。被测对象是 `records[].change`，
    版本差异不进断言。
    """
    difference = _both_sides(
        factory,
        before_items=(_item_view(),),
        after_items=(_item_view(),),
        before_context=_default_context(),
        after_context=_context_text(items=(_spec_item(),), spec_version=SPEC_VERSION_B),
        before_input=_default_input(),
        after_input=_input_text(
            readings=(_reading(),),
            mapping={FIELD: ITEM_CODE},
            spec_digest=spec_digest_of((_spec_item(),)),
            spec_version=SPEC_VERSION_B,
        ),
        before_records=(("p:1", (_item_view(),)),),
        after_records=(("p:1", (_item_view(),)), ("p:2", (_item_view(),))),
        after_spec_version=SPEC_VERSION_B,
    )
    changes = {record.record_key: record.change for record in difference.records}
    assert changes["p:2"] == "added"
    assert changes["p:1"] == "unchanged"
    assert difference.counts[0] == 1


def test_a6_the_same_status_with_a_moved_limit_is_changed(
    factory: sessionmaker[Session],
) -> None:
    """A6：**同为 PASS 但阈值变了** ⇒ `changed`（只比状态的旧实现在这里必须红）。

    第二次运行由**标准内容变了**造出来（`usl` 0.05→0.06 ⇒ `spec_digest` 变 ⇒ 唯一键不
    冲突），于是两侧身份字段全同、`changed_fields` 是**唯一**差异 —— 断言最强：
    "变了"只可能来自 `usl`，不可能是身份差异带出来的。
    """
    readings = (_reading(),)
    mapping = {FIELD: ITEM_CODE}
    before_context, before_input = _side_texts(
        items=(_spec_item(usl="0.05"),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    after_context, after_input = _side_texts(
        items=(_spec_item(usl="0.06"),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    difference = _both_sides(
        factory,
        before_items=(_item_view(usl="0.05"),),
        after_items=(_item_view(usl="0.06"),),
        before_context=before_context,
        after_context=after_context,
        before_input=before_input,
        after_input=after_input,
    )
    item = difference.records[0].items[0]
    assert item.before_rule_status == "pass"
    assert item.after_rule_status == "pass"
    assert item.change == "changed"
    assert item.changed_fields == ("usl",)
    assert item.standard_identity_changed is False


def test_a6b_the_same_status_with_a_moved_closed_boundary_is_changed(
    factory: sessionmaker[Session],
) -> None:
    """A6b：开闭边界变（`allowed_high_closed` True→False）⇒ `changed`。

    同样由标准内容变体（`UnilateralUpper(closed=...)`）造出第二次运行。
    """
    readings = (_reading(),)
    mapping = {FIELD: ITEM_CODE}
    before_context, before_input = _side_texts(
        items=(_spec_item(closed=True),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    after_context, after_input = _side_texts(
        items=(_spec_item(closed=False),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    difference = _both_sides(
        factory,
        before_items=(_item_view(allowed_high_closed=True),),
        after_items=(_item_view(allowed_high_closed=False),),
        before_context=before_context,
        after_context=after_context,
        before_input=before_input,
        after_input=after_input,
    )
    assert difference.records[0].items[0].changed_fields == ("allowed_high_closed",)


def test_a6c_the_same_status_with_another_compare_target_is_changed(
    factory: sessionmaker[Session],
) -> None:
    """A6c：比较目标变 ⇒ `changed`。同样由标准内容变体造出第二次运行。"""
    readings = (_reading(),)
    mapping = {FIELD: ITEM_CODE}
    before_context, before_input = _side_texts(
        items=(_spec_item(compare_target=CompareTarget.MEASURED),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    after_context, after_input = _side_texts(
        items=(_spec_item(compare_target=CompareTarget.REPORTED),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    difference = _both_sides(
        factory,
        before_items=(_item_view(compare_target="measured"),),
        after_items=(_item_view(compare_target="reported"),),
        before_context=before_context,
        after_context=after_context,
        before_input=before_input,
        after_input=after_input,
    )
    assert difference.records[0].items[0].changed_fields == ("compare_target",)


def test_a6d_the_same_status_with_another_severity_is_changed(
    factory: sessionmaker[Session],
) -> None:
    """A6d：严重度变 ⇒ `changed`。

    `severity` 是**结果**不是标准内容 ⇒ 标准侧无从下手去造第二次运行，
    只能让 `spec_version` 两套字符串让位（A1 的构造）。断言只认 `changed_fields`。
    """
    readings = (_reading(),)
    mapping = {FIELD: ITEM_CODE}
    before_context, before_input = _side_texts(
        items=(_spec_item(spec_version=SPEC_VERSION_A),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    after_context, after_input = _side_texts(
        items=(_spec_item(spec_version=SPEC_VERSION_B),),
        spec_version=SPEC_VERSION_B,
        readings=readings,
        mapping=mapping,
    )
    difference = _both_sides(
        factory,
        before_items=(_item_view(severity="info", spec_version=SPEC_VERSION_A),),
        after_items=(_item_view(severity="major", spec_version=SPEC_VERSION_B),),
        before_context=before_context,
        after_context=after_context,
        before_input=before_input,
        after_input=after_input,
        after_spec_version=SPEC_VERSION_B,
    )
    assert difference.records[0].items[0].changed_fields == ("severity",)


def test_a6e_the_same_status_with_another_ctq_flag_is_changed(
    factory: sessionmaker[Session],
) -> None:
    """A6e：CTQ 标识变 ⇒ `changed`。`is_ctq` 属于标准内容 ⇒ 用标准变体造第二次运行。"""
    readings = (_reading(),)
    mapping = {FIELD: ITEM_CODE}
    before_context, before_input = _side_texts(
        items=(_spec_item(is_ctq=False),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    after_context, after_input = _side_texts(
        items=(_spec_item(is_ctq=True),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    difference = _both_sides(
        factory,
        before_items=(_item_view(is_ctq=False),),
        after_items=(_item_view(is_ctq=True),),
        before_context=before_context,
        after_context=after_context,
        before_input=before_input,
        after_input=after_input,
    )
    assert difference.records[0].items[0].changed_fields == ("is_ctq",)


def test_a7_cross_version_items_are_aligned_by_item_code(
    factory: sessionmaker[Session],
) -> None:
    """A7：跨版本 `spec_item_id` 不同但 `item_code` + `standard_kind` 相同 ⇒ 对齐成一条。"""
    item_a = _spec_item(spec_item_id="syn-spec-item-a", spec_version=SPEC_VERSION_A)
    item_b = _spec_item(spec_item_id="syn-spec-item-b", spec_version=SPEC_VERSION_B)
    readings = (_reading(),)
    mapping = {FIELD: ITEM_CODE}
    before_context, before_input = _side_texts(
        items=(item_a,), spec_version=SPEC_VERSION_A, readings=readings, mapping=mapping
    )
    after_context, after_input = _side_texts(
        items=(item_b,), spec_version=SPEC_VERSION_B, readings=readings, mapping=mapping
    )
    difference = _both_sides(
        factory,
        before_items=(_item_view(spec_item_id="syn-spec-item-a", spec_version=SPEC_VERSION_A),),
        after_items=(
            _item_view(spec_item_id="syn-spec-item-b", spec_version=SPEC_VERSION_B, status="fail"),
        ),
        before_context=before_context,
        after_context=after_context,
        before_input=before_input,
        after_input=after_input,
        after_spec_version=SPEC_VERSION_B,
    )
    item = difference.records[0].items[0]
    assert item.item_code == ITEM_CODE
    assert item.before_spec_item_id == "syn-spec-item-a"
    assert item.after_spec_item_id == "syn-spec-item-b"
    assert len(difference.records[0].items) == 1


def test_a8_an_empty_context_snapshot_reports_ambiguity(
    factory: sessionmaker[Session],
) -> None:
    """A8：语境快照为空 ⇒ 报歧义，**不**静默按 `spec_item_id` 对齐。

    两侧快照都空 ⇒ 两侧的 `input_digest` 必须靠 `spec_version` 让出差异才能落两行。
    """
    difference = _both_sides(
        factory,
        before_items=(_item_view(),),
        after_items=(_item_view(),),
        before_context="",
        after_context="",
        before_input=_default_input(),
        after_input=_input_text(
            readings=(_reading(),),
            mapping={FIELD: ITEM_CODE},
            spec_digest=spec_digest_of((_spec_item(),)),
            spec_version=SPEC_VERSION_B,
        ),
        after_spec_version=SPEC_VERSION_B,
    )
    assert len(difference.ambiguous_items) == 2
    assert {item.ambiguity_reason for item in difference.ambiguous_items} == {
        AMBIGUITY_SNAPSHOT_MISSING
    }


def test_a9_an_unknown_spec_item_id_reports_ambiguity(
    factory: sessionmaker[Session],
) -> None:
    """A9：`spec_item_id` 不在该次运行的快照里 ⇒ 报歧义。"""
    readings = (_reading(),)
    mapping = {FIELD: ITEM_CODE}
    before_context, before_input = _side_texts(
        items=(_spec_item(spec_version=SPEC_VERSION_A),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    after_context, after_input = _side_texts(
        items=(_spec_item(spec_version=SPEC_VERSION_B),),
        spec_version=SPEC_VERSION_B,
        readings=readings,
        mapping=mapping,
    )
    difference = _both_sides(
        factory,
        before_items=(_item_view(spec_item_id="syn-spec-item-unknown"),),
        after_items=(_item_view(),),
        before_context=before_context,
        after_context=after_context,
        before_input=before_input,
        after_input=after_input,
        after_spec_version=SPEC_VERSION_B,
    )
    assert difference.ambiguous_items[0].ambiguity_reason == AMBIGUITY_UNKNOWN_SPEC_ITEM


def test_a10_a_duplicate_alignment_key_reports_ambiguity(
    factory: sessionmaker[Session],
) -> None:
    """A10：同一记录下两条同 `(item_code, standard_kind)` ⇒ 报歧义，**不**取第一条。

    两条项必须是**两个 `spec_item_id`、同一个 `item_code`**（同一版里重名项）：本夹具的
    项行 id 是 `{record_id}-item-{spec_item_id}`，两条同 id 会撞主键 —— 那不是被测的
    歧义，是夹具自己造出来的另一回事。
    """
    readings = (_reading(),)
    mapping = {FIELD: ITEM_CODE}
    before_context, before_input = _side_texts(
        items=(
            _spec_item(spec_item_id="syn-spec-dup-a", spec_version=SPEC_VERSION_A),
            _spec_item(spec_item_id="syn-spec-dup-b", spec_version=SPEC_VERSION_A),
        ),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    after_context, after_input = _side_texts(
        items=(_spec_item(spec_version=SPEC_VERSION_B),),
        spec_version=SPEC_VERSION_B,
        readings=readings,
        mapping=mapping,
    )
    difference = _both_sides(
        factory,
        before_items=(
            _item_view(spec_item_id="syn-spec-dup-a"),
            _item_view(spec_item_id="syn-spec-dup-b", measured="0.02"),
        ),
        after_items=(_item_view(),),
        before_context=before_context,
        after_context=after_context,
        before_input=before_input,
        after_input=after_input,
        after_spec_version=SPEC_VERSION_B,
    )
    assert difference.ambiguous_items[0].ambiguity_reason == AMBIGUITY_DUPLICATE_KEY


def test_a11_no_item_level_structure_carries_a_workflow_field() -> None:
    """A11：项级**不给** workflow —— 源码级断言 + 出参键名断言，双向都堵。"""
    item_fields = set(
        dataclasses.fields(
            __import__("src.application.judgment_diff", fromlist=["ItemDifference"]).ItemDifference
        )
    )
    names = {field.name for field in item_fields}
    assert not any("workflow" in name for name in names)
    view = _item_view()
    keys = set(dataclasses.asdict(view))
    assert not any("workflow" in key for key in keys)


def test_a12_record_and_batch_levels_carry_all_four_elements(
    factory: sessionmaker[Session],
) -> None:
    """A12：记录级与批次级都带出质量 / 工作流 / 原因 / CTQ 四要素。

    两侧项行不同（`status` / `measured`）但**保存的是同一批输入** ⇒ 唯一键冲突，
    故 after 侧用 `SPEC_VERSION_B` 让位；被测对象是两层的四要素，不碰身份断言。
    """
    readings = (_reading(),)
    mapping = {FIELD: ITEM_CODE}
    before_context, before_input = _side_texts(
        items=(_spec_item(spec_version=SPEC_VERSION_A),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    after_context, after_input = _side_texts(
        items=(_spec_item(spec_version=SPEC_VERSION_B),),
        spec_version=SPEC_VERSION_B,
        readings=readings,
        mapping=mapping,
    )
    difference = _both_sides(
        factory,
        before_items=(_item_view(),),
        after_items=(_item_view(status="fail", measured="0.09"),),
        before_context=before_context,
        after_context=after_context,
        before_input=before_input,
        after_input=after_input,
        after_spec_version=SPEC_VERSION_B,
        before_record_extra={"quality_status": "pass", "workflow_status": "pass"},
        after_record_extra={
            "quality_status": "fail",
            "workflow_status": "pending_review",
            "reason_code": "syn-fail",
            "reason": "syn-reason",
            "ctq_veto": True,
        },
    )
    record = difference.records[0]
    assert record.before_quality_status == "pass"
    assert record.after_quality_status == "fail"
    assert record.after_workflow_status == "pending_review"
    assert record.after_reason_code == "syn-fail"
    assert record.after_ctq_veto is True
    batch = difference.batch
    assert batch is not None
    assert batch.before_quality_status == "pass"
    assert batch.after_quality_status == "fail"
    assert batch.after_workflow_status is not None


def test_a13_the_batch_level_comes_from_saved_rows_not_from_recomputation(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A13：批次级 = 已保存记录行的聚合；把判定入口换成"必炸"后 diff 仍然正确。

    这条是 W-3 的核心断言：若 diff 的批次级去 replay，这里必然抛异常。
    """
    readings = (_reading(),)
    mapping = {FIELD: ITEM_CODE}
    before_context, before_input = _side_texts(
        items=(_spec_item(spec_version=SPEC_VERSION_A),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    after_context, after_input = _side_texts(
        items=(_spec_item(spec_version=SPEC_VERSION_B),),
        spec_version=SPEC_VERSION_B,
        readings=readings,
        mapping=mapping,
    )

    def _explode(*_: Any, **__: Any) -> Any:  # pragma: no cover - 只在误用 replay 时到达
        raise AssertionError("diff 不该调用判定内核")

    monkeypatch.setattr("src.application.judgment_service.evaluate_or_raise", _explode)
    difference = _both_sides(
        factory,
        before_items=(_item_view(),),
        after_items=(_item_view(status="fail", measured="0.09"),),
        before_context=before_context,
        after_context=after_context,
        before_input=before_input,
        after_input=after_input,
        after_spec_version=SPEC_VERSION_B,
        before_record_extra={"quality_status": "pass"},
        after_record_extra={"quality_status": "fail", "workflow_status": "pending_review"},
    )
    assert difference.batch is not None
    assert difference.batch.before_quality_status == "pass"
    assert difference.batch.after_quality_status == "fail"
    # 与"用冻结内核对已保存记录级事实再聚合一次"的期望值逐项相等。
    expected = rollup_batch(
        (
            RecordJudgment(
                quality_status=QualityStatus.PASS,
                workflow_status=WorkflowStatus.PASS,
                judgments=(),
                ctq_veto=False,
                reason_code=None,
                reason="",
            ),
        )
    )
    assert difference.batch.before_quality_status == str(expected.quality_status.value)


def test_a14_an_inconsistent_replay_never_rewrites_the_difference(
    factory: sessionmaker[Session],
) -> None:
    """A14：replay 报 `inconsistent` 时，`RunDifference` **一个字段都不变**。

    run-b 的**快照**说的是 `usl=0.05`，**保存行**写的却是 `0.06` ⇒ 复现必然不一致。
    两侧输入若逐字节相同就落不进两行，故 run-b 用 `SPEC_VERSION_B` 让位
    （两份快照同源改 B，否则 C5 会先挂，失败的是夹具不是被测代码）。
    """
    readings = (_reading(),)
    mapping = {FIELD: ITEM_CODE}
    before_context, before_input = _side_texts(
        items=(_spec_item(usl="0.05", spec_version=SPEC_VERSION_A),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    after_context, after_input = _side_texts(
        items=(_spec_item(usl="0.05", spec_version=SPEC_VERSION_B),),
        spec_version=SPEC_VERSION_B,
        readings=readings,
        mapping=mapping,
    )
    _insert(factory, _batch_row())
    _write_run(
        factory,
        run_id="run-a",
        records=(("p:1", (_item_view(usl="0.05"),)),),
        input_text=before_input,
        context_text=before_context,
    )
    _write_run(
        factory,
        run_id="run-b",
        records=(("p:1", (_item_view(usl="0.06"),)),),
        input_text=after_input,
        context_text=after_context,
        spec_version=SPEC_VERSION_B,
        is_current=True,
    )
    before = diff_runs(factory, batch_id=BATCH, from_run_id="run-a", to_run_id="run-b")
    assert before is not None
    snapshot = dataclasses.asdict(before)

    report = replay_with_factory(factory, batch_id=BATCH, run_id="run-b")
    assert report is not None
    assert report.status == STATUS_INCONSISTENT
    assert any(mismatch.field == "usl" for mismatch in report.mismatched_items)

    after = diff_runs(factory, batch_id=BATCH, from_run_id="run-a", to_run_id="run-b")
    assert after is not None
    assert dataclasses.asdict(after) == snapshot


def test_a18_the_output_order_is_deterministic(factory: sessionmaker[Session]) -> None:
    """A18：同一入参两次调用 ⇒ 输出**逐字节相同**（排序口径固定）。

    两侧故意用**相反的记录落库顺序**（p:2,p:1 与 p:1,p:2）⇒ 若排序不稳，输出就会不同。
    """
    readings = (_reading(),)
    mapping = {FIELD: ITEM_CODE}
    before_context, before_input = _side_texts(
        items=(_spec_item(spec_version=SPEC_VERSION_A),),
        spec_version=SPEC_VERSION_A,
        readings=readings,
        mapping=mapping,
    )
    after_context, after_input = _side_texts(
        items=(_spec_item(spec_version=SPEC_VERSION_B),),
        spec_version=SPEC_VERSION_B,
        readings=readings,
        mapping=mapping,
    )
    _insert(factory, _batch_row())
    _write_run(
        factory,
        run_id="run-a",
        records=(("p:2", (_item_view(),)), ("p:1", (_item_view(),))),
        input_text=before_input,
        context_text=before_context,
    )
    _write_run(
        factory,
        run_id="run-b",
        records=(("p:1", (_item_view(),)), ("p:2", (_item_view(),))),
        input_text=after_input,
        context_text=after_context,
        spec_version=SPEC_VERSION_B,
        is_current=True,
    )
    first = diff_runs(factory, batch_id=BATCH, from_run_id="run-a", to_run_id="run-b")
    second = diff_runs(factory, batch_id=BATCH, from_run_id="run-a", to_run_id="run-b")
    assert first is not None and second is not None
    assert dataclasses.asdict(first) == dataclasses.asdict(second)
    keys = [record.record_key for record in first.records]
    assert keys == sorted(keys)


def test_a_run_that_does_not_exist_answers_none(factory: sessionmaker[Session]) -> None:
    """任一侧不存在 ⇒ `None`（由 CLI 转成退出码 3，不由本模块猜）。"""
    _insert(factory, _batch_row())
    assert diff_runs(factory, batch_id=BATCH, from_run_id="run-a", to_run_id="run-b") is None


def test_the_item_field_sets_are_exhaustive() -> None:
    """21 项结果字段 + 3 项身份字段 + 对齐键 = `JudgmentItemView` 的全部 25 字段。"""
    view_fields = set(dataclasses.asdict(_item_view()))
    assert set(ITEM_RESULT_FIELDS) | set(ITEM_IDENTITY_FIELDS) | {"standard_kind"} == view_fields
    assert len(ITEM_RESULT_FIELDS) == 21
    assert len(ITEM_IDENTITY_FIELDS) == 3


# --------------------------------------------------------------------------- #
# R 组：复现契约                                                                 #
# --------------------------------------------------------------------------- #


def _computed_run(
    factory: sessionmaker[Session],
    *,
    run_id: str = "run-r",
    readings: tuple[Reading, ...],
    items: tuple[SpecItem, ...],
    mapping: dict[str, str],
    tamper: dict[str, Any] | None = None,
    spec_version: str = SPEC_VERSION_A,
) -> str:
    """跑一次 `_compute` 得到"当时的结论"，按它落库 ⇒ 复现应当一致。

    `tamper` 只改**落库的那一行**（不动快照），于是复现必须报 `inconsistent`。
    """
    outcome = _compute(readings=readings, spec_items=items, field_item_map=mapping, policy=POLICY)
    assert isinstance(outcome, tuple), "本夹具只接受成功运行"
    spec_digest = spec_digest_of(items)
    input_text = _input_text(
        readings=readings, mapping=mapping, spec_digest=spec_digest, spec_version=spec_version
    )
    context_text = _context_text(items=items, spec_version=spec_version)
    records: list[tuple[str, tuple[JudgmentItemView, ...]]] = []
    extras: dict[str, dict[str, Any]] = {}
    built_items: dict[str, tuple[Any, ...]] = {}
    for keyed in outcome:
        # 已保存的项行**直接调生产的 `_item_row`** 造，不在测试里复刻那 25 列映射：
        # 复刻一份就等于在测"我抄得像不像"，而 R 组要验的是"已保存的行 vs 重跑出来的
        # 判定"。少抄一列（比如 `exception_type`）就会把"保存侧缺字段"伪装成"复现不一致"。
        built = [
            _production_item_row(
                f"{run_id}-{keyed.record_key}",
                judgment,
                spec_version,
                POLICY_VERSION,
                NOW,
            )
            for judgment in keyed.record.judgments
        ]
        if tamper is not None:  # 只改**已保存的这一行**，不动快照
            for row in built:
                for name, value in tamper.items():
                    setattr(row, name, value)
        built_items[keyed.record_key] = tuple(built)
        records.append((keyed.record_key, ()))
        extras[keyed.record_key] = {
            # 六列都是**记录级**的：`RecordJudgment` 逐条给出，不能拿 `outcome[0]` 套全部记录。
            "quality_status": str(keyed.record.quality_status.value),
            "workflow_status": str(keyed.record.workflow_status.value),
            # `duplicate` 不是 `RecordJudgment` 的字段 —— 它是落库列，写侧
            # （`judgment_service.py:2187`）用 `reason_code == DUPLICATE_RECORD` 镜像得到。
            # 这里沿用**同一个判据**，不自造第二个来源。
            "duplicate": keyed.record.reason_code == DUPLICATE_RECORD,
            "ctq_veto": keyed.record.ctq_veto,
            "reason_code": keyed.record.reason_code,
            "reason": keyed.record.reason,
        }
    _write_run(
        factory,
        run_id=run_id,
        records=tuple(records),
        input_text=input_text,
        context_text=context_text,
        spec_version=spec_version,
        record_extras=extras,
        built_items=built_items,
    )
    return run_id


def test_r1_a_saved_run_is_reproduced(factory: sessionmaker[Session]) -> None:
    """R1：按快照重跑 ⇒ 与已保存结果逐条一致（两条读数一合格一越界）。"""
    _insert(factory, _batch_row())
    items = (_spec_item(usl="0.05"),)
    readings = (
        _reading(field_name="syn-rd-pass", value="0.01", group_key="g", record_no=1),
        _reading(field_name="syn-rd-fail", value="0.09", group_key="g", record_no=2),
    )
    run_id = _computed_run(
        factory,
        readings=readings,
        items=items,
        mapping={
            "syn-rd-pass": ITEM_CODE,
            "syn-rd-fail": ITEM_CODE,
        },
    )
    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)
    assert report is not None
    assert report.status == STATUS_REPRODUCED
    assert report.consistent is True
    assert report.checked_items > 0
    assert report.mismatched_items == ()


def test_r2_a_duplicate_record_is_reproduced(factory: sessionmaker[Session]) -> None:
    """R2：`duplicate` 是记录级事实 ⇒ 复现**比较**它，不是"重跑一遍看看"。"""
    _insert(factory, _batch_row())
    items = (_spec_item(),)
    duplicated = (
        _reading(field_name=FIELD, value="0.01", group_key="g", record_no=1),
        _reading(field_name=FIELD, value="0.01", group_key="g", record_no=1),
    )
    run_id = _computed_run(factory, readings=duplicated, items=items, mapping={FIELD: ITEM_CODE})
    with factory() as session:
        row = session.get(JudgmentRecord, f"{run_id}-p:1|g:g|r:1")
        assert row is not None
        assert row.duplicate is True
    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)
    assert report is not None
    assert report.status == STATUS_REPRODUCED


def test_r3_a_flipped_duplicate_flag_is_inconsistent(factory: sessionmaker[Session]) -> None:
    """R3（反向）：把已保存的 `duplicate` 改成 False ⇒ 报 `inconsistent` 且点名该字段。"""
    _insert(factory, _batch_row())
    items = (_spec_item(),)
    duplicated = (
        _reading(field_name=FIELD, value="0.01", group_key="g", record_no=1),
        _reading(field_name=FIELD, value="0.01", group_key="g", record_no=1),
    )
    run_id = _computed_run(factory, readings=duplicated, items=items, mapping={FIELD: ITEM_CODE})
    with factory() as session:
        row = session.get(JudgmentRecord, f"{run_id}-p:1|g:g|r:1")
        assert row is not None
        row.duplicate = False
        session.commit()
    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)
    assert report is not None
    assert report.status == STATUS_INCONSISTENT
    assert any(mismatch.field == "duplicate" for mismatch in report.mismatched_items)


def test_r4_an_edited_saved_limit_is_inconsistent(factory: sessionmaker[Session]) -> None:
    """R4（反向）：只改已保存行的 `usl` ⇒ 复现报 `inconsistent`（证明 R1 不恒真）。"""
    _insert(factory, _batch_row())
    items = (_spec_item(usl="0.05"),)
    readings = (_reading(field_name=FIELD, value="0.01", group_key="g", record_no=1),)
    run_id = _computed_run(
        factory,
        readings=readings,
        items=items,
        mapping={FIELD: ITEM_CODE},
        tamper={"usl": "0.06"},
    )
    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)
    assert report is not None
    assert report.status == STATUS_INCONSISTENT
    assert any(mismatch.field == "usl" for mismatch in report.mismatched_items)


def test_r5_replaying_twice_answers_the_same_bytes(factory: sessionmaker[Session]) -> None:
    """R5：同一条命令连续执行两次 ⇒ `ReplayReport` 逐字节相同（可重复执行）。"""
    _insert(factory, _batch_row())
    items = (_spec_item(),)
    readings = (_reading(field_name=FIELD, value="0.01", group_key="g", record_no=1),)
    run_id = _computed_run(factory, readings=readings, items=items, mapping={FIELD: ITEM_CODE})
    first = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)
    second = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)
    assert first is not None and second is not None
    assert dataclasses.asdict(first) == dataclasses.asdict(second)


def test_r6_a_missing_context_snapshot_is_unreproducible(
    factory: sessionmaker[Session],
) -> None:
    """R6：缺旧快照 ⇒ `unreproducible`，`consistent=False`，**不**返回"一致"。"""
    _insert(factory, _batch_row())
    items = (_spec_item(),)
    readings = (_reading(field_name=FIELD, value="0.01", group_key="g", record_no=1),)
    run_id = _computed_run(factory, readings=readings, items=items, mapping={FIELD: ITEM_CODE})
    with factory() as session:
        row = session.get(JudgmentRun, run_id)
        assert row is not None
        row.context_snapshot = ""
        session.commit()
    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)
    assert report is not None
    assert report.status == STATUS_UNREPRODUCIBLE
    assert report.consistent is False
    assert report.failed_checks == ("empty_snapshot",)


def test_r8_a_tampered_snapshot_fails_the_verification(
    factory: sessionmaker[Session],
) -> None:
    """R8：能解析但对不上 ⇒ `unreproducible` 且 `failed_checks` 非空，**不抛异常**。"""
    _insert(factory, _batch_row())
    items = (_spec_item(),)
    readings = (_reading(field_name=FIELD, value="0.01", group_key="g", record_no=1),)
    run_id = _computed_run(factory, readings=readings, items=items, mapping={FIELD: ITEM_CODE})
    with factory() as session:
        row = session.get(JudgmentRun, run_id)
        assert row is not None
        row.input_snapshot = row.input_snapshot.replace("0.01", "0.02", 1)
        session.commit()
    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)
    assert report is not None
    assert report.status == STATUS_UNREPRODUCIBLE
    assert "c1_input_digest" in report.failed_checks


def test_r9_a_changed_reason_is_inconsistent(factory: sessionmaker[Session]) -> None:
    """R9：只改已保存的 `reason`（两列不动）⇒ 复现报不一致 ⇒ 不只比两列。"""
    _insert(factory, _batch_row())
    items = (_spec_item(),)
    readings = (_reading(field_name=FIELD, value="0.01", group_key="g", record_no=1),)
    run_id = _computed_run(factory, readings=readings, items=items, mapping={FIELD: ITEM_CODE})
    with factory() as session:
        row = session.get(JudgmentRecord, f"{run_id}-p:1|g:g|r:1")
        assert row is not None
        row.reason = "syn-edited"
        session.commit()
    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)
    assert report is not None
    assert report.status == STATUS_INCONSISTENT
    assert any(mismatch.field == "reason" for mismatch in report.mismatched_items)


def test_r10_a_changed_severity_is_inconsistent(factory: sessionmaker[Session]) -> None:
    """R10：只改已保存的 `severity` ⇒ 复现报不一致 ⇒ 不只比 `status`。"""
    _insert(factory, _batch_row())
    items = (_spec_item(),)
    readings = (_reading(field_name=FIELD, value="0.01", group_key="g", record_no=1),)
    run_id = _computed_run(
        factory,
        readings=readings,
        items=items,
        mapping={FIELD: ITEM_CODE},
        tamper={"severity": "major"},
    )
    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)
    assert report is not None
    assert report.status == STATUS_INCONSISTENT
    assert any(mismatch.field == "severity" for mismatch in report.mismatched_items)


def test_a_run_that_does_not_exist_replays_as_none(factory: sessionmaker[Session]) -> None:
    """运行不存在 ⇒ `None`（CLI 转成退出码 3）。"""
    _insert(factory, _batch_row())
    assert replay_with_factory(factory, batch_id=BATCH, run_id="nope") is None


def test_load_run_side_reads_both_snapshots(factory: sessionmaker[Session]) -> None:
    """`load_run_side` 直读 `judgment_run` 行取两份快照（`JudgmentRunView` 里没有它们）。"""
    _insert(factory, _batch_row())
    items = (_spec_item(),)
    readings = (_reading(field_name=FIELD, value="0.01", group_key="g", record_no=1),)
    run_id = _computed_run(factory, readings=readings, items=items, mapping={FIELD: ITEM_CODE})
    with factory() as session:
        side = load_run_side(session, batch_id=BATCH, run_id=run_id)
    assert side is not None
    assert side.input_snapshot != ""
    assert side.context_snapshot != ""
    assert side.spec_version == SPEC_VERSION_A


def test_a_blocked_recomputation_is_unreproducible(factory: sessionmaker[Session]) -> None:
    """重跑被阻断 ⇒ `unreproducible` 且 `failed_checks` 含 `compute_blocked`。"""
    _insert(factory, _batch_row())
    items = (_spec_item(),)
    readings = (_reading(field_name=FIELD, value="0.01", group_key="g", record_no=1),)
    run_id = _computed_run(factory, readings=readings, items=items, mapping={FIELD: ITEM_CODE})
    with factory() as session:
        row = session.get(JudgmentRun, run_id)
        assert row is not None
        # 把语境快照里的标准项换成"另一个 item_code" ⇒ 映射找不到标准项 ⇒ 阻断。
        other = _spec_item(item_code="syn_rd_absent")
        row.context_snapshot = _context_text(items=(other,))
        row.input_snapshot = _input_text(
            readings=readings,
            mapping={FIELD: ITEM_CODE},
            spec_digest=spec_digest_of((other,)),
        )
        row.input_digest = sha256(row.input_snapshot.encode("utf-8")).hexdigest()
        session.commit()
    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)
    assert report is not None
    assert report.status == STATUS_UNREPRODUCIBLE
    assert FAIL_COMPUTE_BLOCKED in report.failed_checks or report.failed_checks[:1] == (
        "c3_spec_digest",
    )


def test_replay_run_accepts_a_session_directly(factory: sessionmaker[Session]) -> None:
    """`replay_run` 也接受现成的 session（便于调用方自己管事务边界）。"""
    _insert(factory, _batch_row())
    items = (_spec_item(),)
    readings = (_reading(field_name=FIELD, value="0.01", group_key="g", record_no=1),)
    run_id = _computed_run(factory, readings=readings, items=items, mapping={FIELD: ITEM_CODE})
    session = factory()
    try:
        report = replay_run(session, batch_id=BATCH, run_id=run_id)
    finally:
        session.close()
    assert report is not None
    assert report.status == STATUS_REPRODUCED


# --------------------------------------------------------------------------- #
# R11 – R16：集合与数量的**双向**完整性                                           #
# --------------------------------------------------------------------------- #
#
# 这一组补的是"单边循环"的盲区。旧实现只沿着"已保存的行"往重算结果里找，
# 于是三类缺口会被判成"全都对得上"：
#
# * 删行 —— 库里那一行没了，循环压根走不到它；
# * 重复身份 —— `{record_key: record}` 这类构造会静默取最后一条，多出来的那个身份
#   连同它的结论一起消失；
# * 数量 —— 反过来也不成立：删一条 + 增一条会让两侧数量相等，只有集合能看出差在哪。
#
# 所以每一种都配了用例，并且数量一侧单独有一条"数量相等但集合不同"（R14）。

RECORD_KEY_1 = "p:1|g:g|r:1"
RECORD_KEY_2 = "p:1|g:g|r:2"
RECORD_KEY_FAKE = "p:1|g:g|r:9"


def _two_record_run(factory: sessionmaker[Session]) -> str:
    """两条读数 ⇒ 两条记录（一条合格、一条越界），便于从中间删掉一条。"""
    _insert(factory, _batch_row())
    items = (_spec_item(usl="0.05"),)
    readings = (
        _reading(field_name="syn-rd-pass", value="0.01", group_key="g", record_no=1),
        _reading(field_name="syn-rd-fail", value="0.09", group_key="g", record_no=2),
    )
    return _computed_run(
        factory,
        readings=readings,
        items=items,
        mapping={"syn-rd-pass": ITEM_CODE, "syn-rd-fail": ITEM_CODE},
    )


def _record_row_id(run_id: str, record_key: str) -> str:
    return f"{run_id}-{record_key}"


def _delete_record(factory: sessionmaker[Session], run_id: str, record_key: str) -> None:
    record_id = _record_row_id(run_id, record_key)
    with factory() as session:
        session.execute(delete(JudgmentItem).where(JudgmentItem.record_id == record_id))
        session.execute(delete(JudgmentRecord).where(JudgmentRecord.id == record_id))
        session.commit()


def _add_fake_record(factory: sessionmaker[Session], run_id: str, record_key: str) -> None:
    """插一条**重算不会产出**的记录行 —— 模拟"库里多出来一行"。"""
    with factory() as session:
        session.add(
            JudgmentRecord(
                id=_record_row_id(run_id, record_key),
                batch_id=BATCH,
                record_key=record_key,
                run_id=run_id,
                spec_version=SPEC_VERSION_A,
                policy_version=POLICY_VERSION,
                input_digest="syn-fake-digest",
                quality_status="pass",
                workflow_status="pass",
                duplicate=False,
                ctq_veto=False,
                reason_code=None,
                reason="",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.commit()


def _clone_one_item(factory: sessionmaker[Session], run_id: str, record_key: str) -> None:
    """把一条已保存的项行**原样再插一条**（同一个 `spec_item_id` 出现两次）。"""
    _clone_one_item_as(factory, run_id, record_key, new_spec_item_id=None)


def _clone_one_item_as(
    factory: sessionmaker[Session],
    run_id: str,
    record_key: str,
    *,
    new_spec_item_id: str | None,
) -> None:
    """复制一条已保存的项行；`new_spec_item_id` 非空时**换成另一个 id**（库里多出一项）。"""
    from sqlalchemy import inspect as sa_inspect

    record_id = _record_row_id(run_id, record_key)
    with factory() as session:
        rows = (
            session.execute(select(JudgmentItem).where(JudgmentItem.record_id == record_id))
            .scalars()
            .all()
        )
        assert len(rows) == 1
        # 取列名而不是 `mapping.columns.keys()`：迭代 mapper.columns 给的是 Column 对象。
        columns = [column.key for column in sa_inspect(rows[0]).mapper.columns]
        columns = [key for key in columns if key != "id"]
        # `id` 必须显式给（`filterwarnings=["error"]` 下，主键无默认值会落成 SAWarning ⇒ 报错）
        session.add(
            JudgmentItem(
                id=f"{record_id}-cloned",
                **{
                    key: (
                        new_spec_item_id
                        if key == "spec_item_id" and new_spec_item_id
                        else getattr(rows[0], key)
                    )
                    for key in columns
                },
            )
        )
        session.commit()


def _delete_one_item(factory: sessionmaker[Session], run_id: str, record_key: str) -> None:
    record_id = _record_row_id(run_id, record_key)
    with factory() as session:
        rows = (
            session.execute(select(JudgmentItem).where(JudgmentItem.record_id == record_id))
            .scalars()
            .all()
        )
        assert len(rows) == 1
        session.execute(delete(JudgmentItem).where(JudgmentItem.id == rows[0].id))
        session.commit()


def test_r11_a_deleted_saved_record_is_inconsistent(factory: sessionmaker[Session]) -> None:
    """R11（删行）：删掉一条已保存的记录 ⇒ 报 `record_missing_in_saved`，不是"一致"。"""
    run_id = _two_record_run(factory)
    _delete_record(factory, run_id, RECORD_KEY_2)

    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)

    assert report is not None
    assert report.status == STATUS_INCONSISTENT
    assert any(
        mismatch.field == FIELD_RECORD_MISSING_IN_SAVED
        and mismatch.record_key == RECORD_KEY_2
        and mismatch.saved == "0"
        and mismatch.recomputed == "1"
        for mismatch in report.mismatched_items
    )
    assert report.record_counts == (1, 2)


def test_r12_a_deleted_saved_item_is_inconsistent(factory: sessionmaker[Session]) -> None:
    """R12（删行，项级）：删掉一条已保存的项 ⇒ 报 `item_missing_in_saved`。"""
    run_id = _two_record_run(factory)
    _delete_one_item(factory, run_id, RECORD_KEY_1)

    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)

    assert report is not None
    assert report.status == STATUS_INCONSISTENT
    assert any(
        mismatch.field == FIELD_ITEM_MISSING_IN_SAVED and mismatch.record_key == RECORD_KEY_1
        for mismatch in report.mismatched_items
    )
    assert report.item_counts == (1, 2)


def test_r13_an_extra_saved_record_is_inconsistent(factory: sessionmaker[Session]) -> None:
    """R13（增行）：库里多出一条重算不会产出的记录 ⇒ 报 `record_missing_in_recomputed`。"""
    run_id = _two_record_run(factory)
    _add_fake_record(factory, run_id, RECORD_KEY_FAKE)

    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)

    assert report is not None
    assert report.status == STATUS_INCONSISTENT
    assert any(
        mismatch.field == FIELD_RECORD_MISSING_IN_RECOMPUTED
        and mismatch.record_key == RECORD_KEY_FAKE
        and mismatch.saved == "1"
        and mismatch.recomputed == "0"
        for mismatch in report.mismatched_items
    )
    assert report.record_counts == (3, 2)


def test_r13b_an_extra_saved_item_is_inconsistent(factory: sessionmaker[Session]) -> None:
    """R13b（增行，项级）：库里多出一项重算不会产出的项 ⇒ `item_missing_in_recomputed`。

    与 R13 同一方向，只是落在项级 —— 单边循环同样走不到它。
    """
    run_id = _two_record_run(factory)
    _clone_one_item_as(factory, run_id, RECORD_KEY_1, new_spec_item_id="syn-absent-spec-item")

    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)

    assert report is not None
    assert report.status == STATUS_INCONSISTENT
    assert any(
        mismatch.field == FIELD_ITEM_MISSING_IN_RECOMPUTED
        and mismatch.record_key == RECORD_KEY_1
        and mismatch.saved == "1"
        and mismatch.recomputed == "0"
        for mismatch in report.mismatched_items
    )
    assert report.item_counts[0] > report.item_counts[1]


def test_r14_equal_counts_do_not_mean_equal_sets(factory: sessionmaker[Session]) -> None:
    """R14：**数量相等但集合不同** ⇒ 仍然不一致（数量取代不了集合，也反过来不成立）。"""
    run_id = _two_record_run(factory)
    _delete_record(factory, run_id, RECORD_KEY_2)
    _add_fake_record(factory, run_id, RECORD_KEY_FAKE)

    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)

    assert report is not None
    assert report.record_counts == (2, 2), "两侧条数相等，只有集合能看出差在哪"
    assert report.status == STATUS_INCONSISTENT
    fields = {mismatch.field for mismatch in report.mismatched_items}
    assert FIELD_RECORD_MISSING_IN_SAVED in fields
    assert FIELD_RECORD_MISSING_IN_RECOMPUTED in fields


def test_r15_a_duplicate_saved_item_identity_is_inconsistent(
    factory: sessionmaker[Session],
) -> None:
    """R15（重复身份）：同一 `spec_item_id` 落了两行 ⇒ 报 `duplicate_item_identity`。"""
    run_id = _two_record_run(factory)
    _clone_one_item(factory, run_id, RECORD_KEY_1)

    report = replay_with_factory(factory, batch_id=BATCH, run_id=run_id)

    assert report is not None
    assert report.status == STATUS_INCONSISTENT
    assert any(
        mismatch.field == FIELD_DUPLICATE_ITEM
        and mismatch.record_key == RECORD_KEY_1
        and mismatch.saved == "2"
        and mismatch.recomputed == "1"
        for mismatch in report.mismatched_items
    )


def test_r16_duplicates_on_the_recomputed_side_are_reported() -> None:
    """R16（重复身份，重算侧）：`{record_key: record}` 会静默取最后一条 —— 必须在建成
    那个 dict **之前**就把重复报出来，否则多出来的身份连同它的结论一起消失。
    """
    found = _completeness_of(
        saved_keys=(RECORD_KEY_1,),
        recomputed_keys=(RECORD_KEY_1, RECORD_KEY_1, RECORD_KEY_FAKE),
        missing_in_saved=FIELD_RECORD_MISSING_IN_SAVED,
        missing_in_recomputed=FIELD_RECORD_MISSING_IN_RECOMPUTED,
        duplicate_field=FIELD_DUPLICATE_RECORD,
        item_code_of=lambda key: ("", ""),
    )

    kinds = {item.field: (item.saved, item.recomputed) for item in found}
    assert kinds[FIELD_DUPLICATE_RECORD] == ("1", "2")
    assert kinds[FIELD_RECORD_MISSING_IN_SAVED] == ("0", "1")
    assert FIELD_RECORD_MISSING_IN_RECOMPUTED not in kinds
