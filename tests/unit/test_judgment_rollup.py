"""`ROLLUP` 聚合语义（`src/domain/judgment/engine.py` 的 `rollup_record` / `rollup_batch`）——
全部 fixture 为**合成**，未接真实标准值。

口径来源：`docs/reports/M4-a1-WorkBuddy实施范围.md` §11.1（记录级两列）、§11.2（批次级两列）、
`D-9`（两列：客观质量 / 工作流处置，**不合并、不互相推导**）。

约定（沿用同系列 `test_judgment_range.py` 的写法）：

* 所有判定条目都是**合成假值**：字段名 / 版本串 / 原因串通用，不绑定任何真实检测项（§15-1、§12.1）。
* 判定结果一律**两列**断言：`quality_status`（事实层）与 `workflow_status`（处置层）分开打，
  绝不写成「`quality` 转复核所以变 `PASS`」这类把两列压成一列的断言。
* 每条断言的 `status` / `reason_code` / `exception_type` / `severity` 四项按各自载体展开：
  输入 `Judgment` 打 `status` + `exception_type` + `severity`，聚合成果打 `reason_code`；
  输入条目的 `status` 与聚合列的取值始终同时可见。
* 不变量守卫：PASS 条目的 `reason_code` 必为 `None`（`Judgment` 契约里 PASS 不占 `reason_code`）。
"""

from decimal import Decimal

import pytest

from src.domain.extraction.types import NumericValue
from src.domain.judgment.engine import evaluate, rollup_batch, rollup_record
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    DUPLICATE_RECORD,
    RESULT_MISSING,
    CompareTarget,
    ExceptionType,
    Judgment,
    JudgmentPolicy,
    JudgmentType,
    Measurement,
    QualityStatus,
    RangeCriterion,
    RuleStatus,
    Severity,
    SpecItem,
    StandardKind,
    WorkflowStatus,
)

#: 合成原因串（覆盖「聚合取第一个 FAIL 的 reason_code / reason」的传递路径）。
_REASON_OUT_OF_BAND = "合成：超上限"


# --------------------------------------------------------------------------- #
# fixture 工厂（合成；字段通用，不绑定任何真实检测项）                              #
# --------------------------------------------------------------------------- #


def judgment(
    *,
    status: RuleStatus = RuleStatus.PASS,
    is_ctq: bool = False,
    reason_code: str | None = None,
    reason: str = "合成：判定合格",
    item_id: str = "syn-item-1",
    exception_type: ExceptionType | None = None,
    severity: Severity | None = None,
) -> Judgment:
    """合成一个 `Judgment`。默认 `PASS` 且 `reason_code=None`，守 PASS 不变量。

    关键字传参是刻意的：`Judgment` 十九列里 `status` 与 `reason_code` 最容易被对位写错，
    而「PASS ⇒ reason_code 为 None」正是本文件要守卫的那条一致性。
    `exception_type` / `severity` 两项按 §6 归属表的默认值派生（可调覆盖），这样每条
    聚合断言都能照样板连 `exception_type` / `severity` 一起打。
    """
    if status is RuleStatus.PASS:
        reason_code = None
    if exception_type is None:
        exception_type = (
            ExceptionType.OK
            if status is RuleStatus.PASS
            else ExceptionType.MAJOR_DEVIATION
            if status is RuleStatus.FAIL
            else None
        )
    if severity is None:
        severity = Severity.MAJOR if status is RuleStatus.FAIL else Severity.INFO
    return Judgment(
        spec_item_id=item_id,
        spec_version="syn-ver-1",
        policy_version="syn-digest",
        standard_kind=StandardKind.CUSTOMER,
        compare_target=CompareTarget.MEASURED,
        judgment_type=JudgmentType.RANGE,
        is_ctq=is_ctq,
        status=status,
        measured=None,
        measured_interval=None,
        allowed_interval=None,
        nominal=None,
        deviation=None,
        usl=None,
        lsl=None,
        exception_type=exception_type,
        severity=severity,
        reason_code=reason_code,
        reason=reason,
    )


def policy(*, ratio: str = "0.20") -> JudgmentPolicy:
    """判定策略快照。单位表 / 维度表**由本用例显式注入**，domain 不内置换算表（§8）。"""
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal(ratio),
        formula_precision=28,
        unit_table={"mm": Decimal("1"), "cm": Decimal("10"), "kg": Decimal("1")},
        unit_dimensions={"mm": "L", "cm": "L", "kg": "M"},
    )


def measurement(
    *, text: str = "25.0", value: Decimal | None = Decimal("25"), unit: str = "mm"
) -> Measurement:
    """合成实测输入；`value=None` 表示「原文在但解析不出数」（⇒ `RESULT_MISSING`）。"""
    return Measurement(
        field_name="syn-field",
        raw_text=text,
        numeric=NumericValue(raw_text=text, value=value, unit=unit),
    )


def spec(criterion: RangeCriterion, *, standard: StandardKind = StandardKind.CUSTOMER) -> SpecItem:
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=standard,
        item_code="syn-code",
        item_name="SYNTHETIC width",
        unit="mm",
        is_ctq=False,
        compare_target=CompareTarget.MEASURED,
        criterion=criterion,
    )


def closed_range(low: str, high: str) -> RangeCriterion:
    """`20~30` 形态：两端闭合（业务规则 §4，无比较符号的区间包含两端）。"""
    return RangeCriterion(low=Decimal(low), low_closed=True, high=Decimal(high), high_closed=True)


# --------------------------------------------------------------------------- #
# §11.1  记录级：六条优先路径逐行                                                 #
# --------------------------------------------------------------------------- #


def test_all_pass_items_yield_two_pass_columns_when_input_is_non_empty() -> None:
    got = rollup_record(
        (judgment(), judgment(item_id="syn-item-2"), judgment(item_id="syn-item-3"))
    )

    assert got.judgments  # 非空输入且全 PASS 才允许两列 PASS
    assert got.quality_status is QualityStatus.PASS
    assert got.workflow_status is WorkflowStatus.PASS
    assert got.ctq_veto is False
    assert got.reason_code is None


def test_empty_input_is_not_judged_in_both_columns_not_pass() -> None:
    """空输入**不得**判 PASS：没有任何结论时「放行」是最危险的默认值。"""
    got = rollup_record(())

    assert got.judgments == ()
    assert got.quality_status is QualityStatus.NOT_JUDGED
    assert got.workflow_status is WorkflowStatus.NOT_JUDGED
    assert got.ctq_veto is False
    assert got.reason_code is None


def test_any_fail_is_quality_fail_and_pending_review_not_pass() -> None:
    items = (
        judgment(item_id="syn-item-1"),
        judgment(
            status=RuleStatus.FAIL,
            reason_code=CUSTOMER_LIMIT_VIOLATED,
            reason="合成：超上限",
            item_id="syn-item-2",
        ),
    )
    got = rollup_record(items)

    assert items[0].status is RuleStatus.PASS and items[1].status is RuleStatus.FAIL
    assert items[1].exception_type is ExceptionType.MAJOR_DEVIATION
    assert items[1].severity is Severity.MAJOR
    assert got.quality_status is QualityStatus.FAIL
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW
    assert got.quality_status is not QualityStatus.PASS  # 转复核不把质量列洗成 PASS


def test_indeterminate_splits_the_two_columns() -> None:
    """两列可分的**常驻证明**：同一批输入下，质量列停在 NOT_JUDGED、处置列却已 PENDING_REVIEW。

    若两列被合并（D-9 禁止），这里只能得到同一个值。
    """
    got = rollup_record(
        (
            judgment(
                status=RuleStatus.INDETERMINATE,
                reason_code="qualifier_indeterminate",
                item_id="syn-item-1",
            ),
            judgment(item_id="syn-item-2"),
        )
    )

    assert got.quality_status is QualityStatus.NOT_JUDGED
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW
    assert got.ctq_veto is False
    assert got.reason_code is None  # 不可判定不是异常分类，不给 reason_code


def test_indeterminate_without_fail_is_never_quality_fail() -> None:
    got = rollup_record((judgment(status=RuleStatus.INDETERMINATE, item_id="syn-item-1"),))

    assert got.quality_status is QualityStatus.NOT_JUDGED
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW
    assert got.quality_status is not QualityStatus.FAIL


def test_not_judged_does_not_roll_up_to_pass() -> None:
    """`NOT_JUDGED` 是「判定没做完」，不是「判定合格」：两列都停 NOT_JUDGED。"""
    items = (
        judgment(
            status=RuleStatus.NOT_JUDGED,
            reason_code=RESULT_MISSING,
            reason="合成：数值缺失",
            item_id="syn-item-1",
            exception_type=ExceptionType.MISSING,
        ),
        judgment(item_id="syn-item-2"),
    )
    got = rollup_record(items)

    assert items[0].status is RuleStatus.NOT_JUDGED
    assert items[0].exception_type is ExceptionType.MISSING
    assert items[0].severity is Severity.INFO
    assert got.quality_status is QualityStatus.NOT_JUDGED
    assert got.workflow_status is WorkflowStatus.NOT_JUDGED
    assert got.workflow_status is not WorkflowStatus.PENDING_REVIEW  # 未完成 ≠ 待复核
    assert got.reason_code is None


def test_ctq_fail_vetoes_the_quality_column() -> None:
    items = (
        judgment(
            status=RuleStatus.FAIL,
            is_ctq=True,
            reason_code=CUSTOMER_LIMIT_VIOLATED,
            reason="合成：关键项超差",
            exception_type=ExceptionType.CRITICAL_CTQ,
            severity=Severity.CRITICAL,
        ),
        judgment(),
    )
    got = rollup_record(items)

    assert items[0].status is RuleStatus.FAIL and items[0].is_ctq is True
    assert items[0].exception_type is ExceptionType.CRITICAL_CTQ
    assert items[0].severity is Severity.CRITICAL
    assert got.ctq_veto is True  # 一票否决
    assert got.quality_status is QualityStatus.FAIL
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW


def test_non_ctq_fail_does_not_raise_the_veto() -> None:
    got = rollup_record(
        (
            judgment(
                status=RuleStatus.FAIL,
                reason_code=CUSTOMER_LIMIT_VIOLATED,
                reason=_REASON_OUT_OF_BAND,
            ),
            judgment(),
        )
    )

    assert got.ctq_veto is False
    assert got.quality_status is QualityStatus.FAIL


def test_duplicate_with_all_pass_items_still_fails_and_goes_to_review() -> None:
    """重复录入与其中各项结论无关：整条记录转复核，质量列就是 FAIL。"""
    got = rollup_record((judgment(), judgment(item_id="syn-item-2")), duplicate=True)

    assert got.quality_status is QualityStatus.FAIL
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW
    assert got.ctq_veto is False
    assert got.reason_code == "duplicate_record"


def test_duplicate_false_keeps_the_normal_path() -> None:
    got = rollup_record((judgment(), judgment(item_id="syn-item-2")), duplicate=False)

    assert got.quality_status is QualityStatus.PASS
    assert got.workflow_status is WorkflowStatus.PASS
    assert got.reason_code is None


def test_duplicate_false_with_a_failing_item_still_reports_that_items_reason_code() -> None:
    got = rollup_record(
        (
            judgment(
                status=RuleStatus.FAIL,
                reason_code=CUSTOMER_LIMIT_VIOLATED,
                reason=_REASON_OUT_OF_BAND,
            ),
        ),
        duplicate=False,
    )

    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.reason == _REASON_OUT_OF_BAND
    assert got.quality_status is QualityStatus.FAIL


def test_fail_takes_priority_over_indeterminate_and_not_judged() -> None:
    """优先级固定：FAIL ⇒ INDETERMINATE ⇒ NOT_JUDGED，三者同在时取 FAIL。"""
    got = rollup_record(
        (
            judgment(
                status=RuleStatus.NOT_JUDGED, reason_code=RESULT_MISSING, reason="合成：数值缺失"
            ),
            judgment(status=RuleStatus.INDETERMINATE, item_id="syn-item-2"),
            judgment(
                status=RuleStatus.FAIL,
                reason_code=CUSTOMER_LIMIT_VIOLATED,
                reason=_REASON_OUT_OF_BAND,
                item_id="syn-item-3",
            ),
        )
    )

    assert got.quality_status is QualityStatus.FAIL
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED  # 取第一个 FAIL 的 reason_code
    assert got.reason == _REASON_OUT_OF_BAND


def test_reason_code_and_reason_are_taken_from_the_first_failing_item() -> None:
    first_fail = judgment(
        status=RuleStatus.FAIL,
        reason_code=CUSTOMER_LIMIT_VIOLATED,
        reason=_REASON_OUT_OF_BAND,
        item_id="syn-item-2",
    )
    second_fail = judgment(
        status=RuleStatus.FAIL,
        reason_code="internal_limit_violated",
        reason="合成：内控超差",
        item_id="syn-item-3",
    )
    got = rollup_record(
        (
            judgment(
                status=RuleStatus.NOT_JUDGED, reason_code=RESULT_MISSING, reason="合成：数值缺失"
            ),
            first_fail,
            second_fail,
        )
    )

    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.reason == _REASON_OUT_OF_BAND
    assert first_fail.status is RuleStatus.FAIL and second_fail.status is RuleStatus.FAIL


def test_large_mixed_record_keeps_the_two_columns() -> None:
    """大批量（≥3 条混合）：一条 NOT_JUDGED、一条 INDETERMINATE、两条 FAIL ⇒ FAIL + 转复核。"""
    items = (
        judgment(
            status=RuleStatus.NOT_JUDGED,
            reason_code=RESULT_MISSING,
            reason="合成：数值缺失",
            item_id="syn-item-1",
        ),
        judgment(status=RuleStatus.INDETERMINATE, item_id="syn-item-2"),
        judgment(status=RuleStatus.PASS, item_id="syn-item-3"),
        judgment(
            status=RuleStatus.FAIL,
            reason_code=CUSTOMER_LIMIT_VIOLATED,
            reason=_REASON_OUT_OF_BAND,
            item_id="syn-item-4",
        ),
    )
    got = rollup_record(items)

    assert len(got.judgments) == 4
    assert got.quality_status is QualityStatus.FAIL
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.ctq_veto is False  # 非 CTQ 项的 FAIL 不触发一票否决


# --------------------------------------------------------------------------- #
# 不变量守卫：PASS ⇒ reason_code 为 None                                         #
# --------------------------------------------------------------------------- #


def test_pass_produced_by_the_engine_carries_no_reason_code() -> None:
    """不变量不靠构造保证：走完整前置链的 PASS 也必须 `reason_code is None`。"""
    got = evaluate(measurement(text="25.0"), spec(closed_range("20", "30")), policy=policy())

    assert got.status is RuleStatus.PASS
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO

    record = rollup_record((got,))
    assert record.quality_status is QualityStatus.PASS
    assert record.workflow_status is WorkflowStatus.PASS
    assert record.reason_code is None


def test_not_judged_produced_by_the_engine_does_not_pass_in_either_column() -> None:
    got = evaluate(
        measurement(text="", value=None), spec(closed_range("20", "30")), policy=policy()
    )

    assert got.status is RuleStatus.NOT_JUDGED
    assert got.reason_code == RESULT_MISSING
    assert got.exception_type is ExceptionType.MISSING

    record = rollup_record((got,))
    assert record.quality_status is QualityStatus.NOT_JUDGED
    assert record.workflow_status is WorkflowStatus.NOT_JUDGED
    assert record.quality_status is not QualityStatus.PASS


# --------------------------------------------------------------------------- #
# §11.2  批次级：与记录级同一套算法，同样两列                                      #
# --------------------------------------------------------------------------- #


def test_batch_empty_input_is_not_judged_in_both_columns_not_pass() -> None:
    got = rollup_batch(())

    assert got.records == ()
    assert got.quality_status is QualityStatus.NOT_JUDGED
    assert got.workflow_status is WorkflowStatus.NOT_JUDGED
    assert got.ctq_veto is False
    assert got.reason_code is None


def test_batch_failing_record_is_failure_in_both_columns() -> None:
    records = (
        rollup_record((judgment(), judgment(item_id="syn-item-2"))),
        rollup_record(
            (
                judgment(
                    status=RuleStatus.FAIL,
                    reason_code=CUSTOMER_LIMIT_VIOLATED,
                    reason=_REASON_OUT_OF_BAND,
                ),
            )
        ),
    )
    got = rollup_batch(records)

    assert len(records[0].judgments) == 2 and len(records[1].judgments) == 1
    assert got.quality_status is QualityStatus.FAIL
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED  # 第一个 FAIL 记录的原因码
    assert got.reason == _REASON_OUT_OF_BAND


def test_batch_pending_review_record_yields_quality_not_judged_with_review_column() -> None:
    """待复核是**处置层**状态：质量列不能跟着变 PASS，只能停在 NOT_JUDGED。"""
    got = rollup_batch(
        (
            rollup_record(
                (
                    judgment(
                        status=RuleStatus.INDETERMINATE,
                        reason_code="qualifier_indeterminate",
                        item_id="syn-item-1",
                    ),
                )
            ),
            rollup_record((judgment(), judgment(item_id="syn-item-2"))),
        )
    )

    assert got.quality_status is QualityStatus.NOT_JUDGED
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW
    assert got.ctq_veto is False
    assert got.reason_code is None


def test_batch_not_judged_record_leaves_both_columns_not_judged() -> None:
    got = rollup_batch(
        (
            rollup_record(
                (
                    judgment(
                        status=RuleStatus.NOT_JUDGED,
                        reason_code=RESULT_MISSING,
                        reason="合成：数值缺失",
                    ),
                )
            ),
            rollup_record((judgment(),)),
        )
    )

    assert got.quality_status is QualityStatus.NOT_JUDGED
    assert got.workflow_status is WorkflowStatus.NOT_JUDGED
    assert got.workflow_status is not WorkflowStatus.PENDING_REVIEW


def test_batch_all_records_pass_yields_two_pass_columns() -> None:
    got = rollup_batch(
        (
            rollup_record((judgment(), judgment(item_id="syn-item-2"))),
            rollup_record((judgment(item_id="syn-item-3"),), duplicate=False),
        )
    )

    assert got.quality_status is QualityStatus.PASS
    assert got.workflow_status is WorkflowStatus.PASS
    assert got.ctq_veto is False
    assert got.reason_code is None


def test_batch_ctq_veto_is_the_or_of_its_records() -> None:
    clean = rollup_record((judgment(), judgment(item_id="syn-item-2")))
    vetoed = rollup_record(
        (
            judgment(
                status=RuleStatus.FAIL,
                is_ctq=True,
                reason_code=CUSTOMER_LIMIT_VIOLATED,
                reason="合成：关键项超差",
            ),
        )
    )
    got = rollup_batch((clean, vetoed))

    assert clean.ctq_veto is False and vetoed.ctq_veto is True
    assert got.ctq_veto is True
    assert got.quality_status is QualityStatus.FAIL
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW


def test_batch_duplicate_record_still_fails_the_whole_batch() -> None:
    """重复录入的记录会把整批拖到 FAIL + 转复核，且批次必须**沿用记录层的原因**。

    P1-7 返修后 `rollup_batch` 的 FAIL 分支直接取 `failing.reason_code` / `failing.reason`（记录层
    自己的两列），不再从 `record.judgments` 各项的 status 里重算。重算会把原因丢掉：重复录入的
    记录各项可能全是 `PASS`，于是批次层回填 `None` /「全部判定合格」——一条明确标了「重复录入、
    转人工复核」的记录，在批次汇总里变成一个说不清原因的合格批。原因码不能静默，故此处连同
    `reason_code` 与 `reason` 一起钉住。
    """
    got = rollup_batch((rollup_record((judgment(),), duplicate=True),))

    assert got.quality_status is QualityStatus.FAIL
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW
    assert got.reason_code == DUPLICATE_RECORD
    assert got.reason == "重复录入，转人工复核"
    assert got.records[0].reason_code == DUPLICATE_RECORD


def test_batch_duplicate_with_an_indeterminate_item_attributes_human_confirmation() -> None:
    """重复录入 + 记录内有无法判定项：批次沿用记录层原因，**哪一项要人定仍可追溯**。

    `duplicate=True` 让记录层的质量列强制 FAIL 并把原因钉成「重复录入，转人工复核」；
    P1-7 返修后批次层直接沿用这两列（原先供批次重算原因的辅助函数已从 `engine` 删除），
    故批次给出的是**可定位**的 `duplicate_record`，而不是 `None`。

    归因不静默这条原意由「批次给得出原因码」继承；而「哪一项需要人来确认」这句换了地方
    断言——`duplicate` 并不改写记录内各项的状态，项目级的 INDETERMINATE 仍原样留在
    `batch.records[*].judgments` 里，顺着记录往下走一层即可取回。本用例把两层同时钉住：
    批次层讲得清为什么 FAIL，项目层讲得清哪一项待人工确认。
    """
    got = rollup_batch(
        (rollup_record((judgment(status=RuleStatus.INDETERMINATE),), duplicate=True),)
    )

    assert got.quality_status is QualityStatus.FAIL
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW
    assert got.reason_code == DUPLICATE_RECORD
    assert got.reason == "重复录入，转人工复核"
    # 项目级状态不受 `duplicate` 影响：待人工确认的那一项仍可从记录里追溯
    assert got.records[0].judgments[0].status is RuleStatus.INDETERMINATE


def test_batch_duplicate_with_only_not_judged_items_attributes_incomplete_judgment() -> None:
    """重复录入 + 记录内只有「判定未完成」⇒ 批次仍沿用记录层的重复原因。

    与上一条是相邻两格：都是 `duplicate=True` 造成的质量列 FAIL，区别只在记录内那一项是
    INDETERMINATE 还是 NOT_JUDGED。P1-7 返修后（原供批次重算原因的辅助函数已从 `engine`
    删除）两格都落到记录层自己的 `duplicate_record`，所以这条能反过来证明：**批次层不再
    顺着各项状态查下去**，而是无条件信任记录层结论——两格分开断言，正是为了让「没有那个
    重算」这件事变得可见。

    项目级的 NOT_JUDGED 与它的原因码不受影响，仍可从 `batch.records[*].judgments` 追溯。
    """
    got = rollup_batch(
        (
            rollup_record(
                (
                    judgment(
                        status=RuleStatus.NOT_JUDGED,
                        reason_code=RESULT_MISSING,
                        reason="合成：数值缺失",
                    ),
                ),
                duplicate=True,
            ),
        )
    )

    assert got.quality_status is QualityStatus.FAIL
    assert got.reason_code == DUPLICATE_RECORD
    assert got.reason == "重复录入，转人工复核"
    # 项目级状态原样保留：判定未完成的那一项仍可从记录里定位
    assert got.records[0].judgments[0].status is RuleStatus.NOT_JUDGED
    assert got.records[0].judgments[0].reason_code == RESULT_MISSING


def test_batch_priority_fail_beats_pending_review_beats_not_judged() -> None:
    not_judged = rollup_record(
        (
            judgment(
                status=RuleStatus.NOT_JUDGED, reason_code=RESULT_MISSING, reason="合成：数值缺失"
            ),
        )
    )
    under_review = rollup_record((judgment(status=RuleStatus.INDETERMINATE, item_id="syn-item-2"),))
    failing = rollup_record(
        (
            judgment(
                status=RuleStatus.FAIL,
                reason_code=CUSTOMER_LIMIT_VIOLATED,
                reason=_REASON_OUT_OF_BAND,
            ),
        )
    )
    got = rollup_batch((not_judged, under_review, failing))

    assert got.quality_status is QualityStatus.FAIL
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.reason == _REASON_OUT_OF_BAND


def test_batch_large_mixed_records_keep_the_two_columns() -> None:
    """大批量（≥3 条混合记录）：PASS / 待复核 / FAIL 三条 ⇒ FAIL + 转复核。"""
    records = (
        rollup_record((judgment(), judgment(item_id="syn-item-2"))),
        rollup_record((judgment(status=RuleStatus.INDETERMINATE, item_id="syn-item-3"),)),
        rollup_record(
            (
                judgment(
                    status=RuleStatus.FAIL,
                    reason_code=CUSTOMER_LIMIT_VIOLATED,
                    reason=_REASON_OUT_OF_BAND,
                ),
            )
        ),
    )
    got = rollup_batch(records)

    assert len(got.records) == 3
    assert got.quality_status is QualityStatus.FAIL
    assert got.workflow_status is WorkflowStatus.PENDING_REVIEW
    assert got.ctq_veto is False
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED


@pytest.mark.parametrize(
    ("status", "quality", "workflow"),
    [
        (RuleStatus.PASS, QualityStatus.PASS, WorkflowStatus.PASS),
        (RuleStatus.FAIL, QualityStatus.FAIL, WorkflowStatus.PENDING_REVIEW),
        (RuleStatus.INDETERMINATE, QualityStatus.NOT_JUDGED, WorkflowStatus.PENDING_REVIEW),
        (RuleStatus.NOT_JUDGED, QualityStatus.NOT_JUDGED, WorkflowStatus.NOT_JUDGED),
    ],
)
def test_single_item_record_two_column_table(
    status: RuleStatus, quality: QualityStatus, workflow: WorkflowStatus
) -> None:
    """四值 × 两列的全表对照：同一状态重复两条，记录级结论与单条一致。"""
    items = (judgment(status=status), judgment(status=status, item_id="syn-item-2"))
    got = rollup_record(items)

    assert got.quality_status is quality
    assert got.workflow_status is workflow
    assert len(got.judgments) == 2
