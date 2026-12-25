"""`RANGE` 判定语义（§6 类型 4）—— 全部 fixture 为**合成**，未接真实标准值。

本文件是 `tests/unit/` 下 `test_judgment_*.py` 系列的**样式样板**：同系列其他文件
（限定符 / 双边 / 单边 / 枚举 / 外观 / 布尔 / 公式 / 版本 / 聚合 / policy / criterion）
一律沿用这里的写法与命名，便于 machine-check 的禁词扫描与清单守卫各自定位。

口径来源：`docs/reports/M4-a1-WorkBuddy实施范围.md` §6（类型 4 `RANGE`）、§5（区间三分）、
§7（前置链）、§6.1（minor 带只限双边，本类型 `FAIL` 即 `MAJOR_DEVIATION`）。

约定（与同系列其他文件一致）：

* 所有标准值 / 检测值都是**合成数字**，不出现任何真实业务阈值（§15-1、§12.1）。
* 断言一律打 `status / reason_code / exception_type / severity` 四项，不只打 `status`。
* 判定一律经 `engine.evaluate` 走完整前置链，不绕过前置链直接调 evaluator。
"""

from decimal import Decimal

import pytest

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment.engine import evaluate
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    RESULT_MISSING,
    UNIT_DIMENSION_CONFLICT,
    UNIT_UNKNOWN,
    CompareTarget,
    ExceptionType,
    Interval,
    JudgmentPolicy,
    JudgmentType,
    Measurement,
    RangeCriterion,
    Severity,
    SpecItem,
    StandardKind,
)

#: 「未提供数值」哨兵。`value=None` 表示「原文在但解析不出数」，两者都要归 `RESULT_MISSING`。
_UNSET = object()


# --------------------------------------------------------------------------- #
# fixture 工厂（合成；字段名通用，不绑定任何真实检测项）                          #
# --------------------------------------------------------------------------- #


def policy(*, ratio: str = "0.20") -> JudgmentPolicy:
    """判定策略快照。单位表 / 维度表**由本用例显式注入**，domain 不内置换算表（§8）。

    `kg` 与 `mm` 同在表中但维度不同（`M` vs `L`），供「维度冲突 ⇒ FAIL」用例造反例。
    """
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal(ratio),
        formula_precision=28,
        unit_table={"mm": Decimal("1"), "cm": Decimal("10"), "kg": Decimal("1")},
        unit_dimensions={"mm": "L", "cm": "L", "kg": "M"},
    )


def measurement(
    *,
    text: str = "25.0",
    value: object = _UNSET,
    qualifier: Qualifier = Qualifier.NONE,
    uncertainty: str | None = None,
    unit: str = "mm",
    has_numeric: bool = True,
) -> Measurement:
    """合成实测输入。默认形态是**点区间**（`qualifier=NONE` 且无不确定度）。

    关键字传参是刻意的：`text`（原文）与 `value`（解析值）分叉时极易写错位置参数，
    而「原文在、解析值缺失」正是 `RESULT_MISSING` 的断言场景。

    `has_numeric=False` 表示**连数值对象都没有**（与「对象在但 `value` 为 `None`」
    是两件事）：区分这两者正是前置链第 1 步的职责，缺对象时 `reason` 必须指名
    `compare_target`，缺值时要带上 `raw_text`。
    """
    if not has_numeric:
        return Measurement(field_name="syn-field", raw_text=text, numeric=None)
    if value is _UNSET:
        parsed: Decimal | None = Decimal(text)
    elif value is None:
        parsed = None
    else:
        parsed = Decimal(str(value))
    return Measurement(
        field_name="syn-field",
        raw_text=text,
        numeric=NumericValue(
            raw_text=text,
            value=parsed,
            unit=unit,
            qualifier=qualifier,
            uncertainty=None if uncertainty is None else Decimal(uncertainty),
        ),
    )


def spec(
    criterion: RangeCriterion,
    *,
    standard: StandardKind = StandardKind.CUSTOMER,
    target: CompareTarget = CompareTarget.MEASURED,
) -> SpecItem:
    """`target` 供「被比较值缺失」用例用：同一份读数指向不同 `compare_target` 时，
    `reason` 必须指名是哪一个（`MEASURED` / `REPORTED` 各自的数值对象缺失是两件事）。"""
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=standard,
        item_code="syn-code",
        item_name="SYNTHETIC width",
        unit="mm",
        is_ctq=False,
        compare_target=target,
        criterion=criterion,
    )


def closed_range(low: str, high: str) -> RangeCriterion:
    """`20~30` 形态：两端**闭合**（业务规则 §4，无比较符号的区间包含两端）。"""
    return RangeCriterion(low=Decimal(low), low_closed=True, high=Decimal(high), high_closed=True)


def at_least(low: str, *, closed: bool = True) -> RangeCriterion:
    """`(low, +∞)` / `[low, +∞)`。"""
    return RangeCriterion(low=Decimal(low), low_closed=closed, high=None, high_closed=False)


def at_most(high: str, *, closed: bool = True) -> RangeCriterion:
    """`(-∞, high)` / `(-∞, high]`。"""
    return RangeCriterion(low=None, low_closed=False, high=Decimal(high), high_closed=closed)


# --------------------------------------------------------------------------- #
# §6 类型 4：区间三分                                                           #
# --------------------------------------------------------------------------- #


def test_point_inside_both_closed_bounds_is_pass() -> None:
    got = evaluate(measurement(text="25.0"), spec(closed_range("20", "30")), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_measured_exactly_at_lower_bound_is_pass_because_both_sides_closed() -> None:
    """正好等于上/下限（规格书点名边界值）：`[20,30]` **含** 20 与 30。"""
    got = evaluate(measurement(text="20.0"), spec(closed_range("20", "30")), policy=policy())

    assert got.status.value == "pass"
    assert got.allowed_interval == Interval(
        low=Decimal("20"), low_closed=True, high=Decimal("30"), high_closed=True
    )


def test_measured_exactly_at_upper_bound_is_pass_because_both_sides_closed() -> None:
    got = evaluate(measurement(text="30.0"), spec(closed_range("20", "30")), policy=policy())

    assert got.status.value == "pass"


def test_measured_below_whole_range_is_fail() -> None:
    got = evaluate(measurement(text="19.9"), spec(closed_range("20", "30")), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    # RANGE 不设 minor 带（§6.1 M-a 只认 BILATERAL_TOLERANCE）⇒ FAIL 即 MAJOR
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_measured_above_whole_range_is_fail() -> None:
    got = evaluate(measurement(text="30.1"), spec(closed_range("20", "30")), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.severity is Severity.MAJOR


def test_measured_straddling_the_range_is_indeterminate() -> None:
    """`>25` 对 `[20,30]`：只**部分**相交 ⇒ 三分的中态，既不能断言合格也不能断言不合格。"""
    got = evaluate(
        measurement(text="25.0", qualifier=Qualifier.GT),
        spec(closed_range("20", "30")),
        policy=policy(),
    )

    assert got.status.value == "indeterminate"
    assert got.reason_code == "qualifier_indeterminate"
    assert got.exception_type is None  # INDETERMINATE 无异常分类（§6 归属表）
    assert got.severity is Severity.INFO


def test_open_lower_bound_equal_to_closed_allowed_lower_bound_is_subset() -> None:
    """`(20,+∞)` 对 `[20,+∞)`：下界相等时外端**闭合** ⇒ 子集成立 ⇒ PASS。"""
    got = evaluate(
        measurement(text="20.0", qualifier=Qualifier.GT),
        spec(at_least("20")),
        policy=policy(),
    )

    assert got.status.value == "pass"


def test_open_lower_bound_touching_the_low_bound_of_a_finite_range_is_indeterminate() -> None:
    """`>20` 相对 `(20,30]`：下界重合开 ⇒ 既非子集也不相交 ⇒ INDETERMINATE。"""
    got = evaluate(
        measurement(text="20.0", qualifier=Qualifier.GT),
        spec(
            RangeCriterion(
                low=Decimal("20"), low_closed=False, high=Decimal("30"), high_closed=True
            )
        ),
        policy=policy(),
    )

    assert got.status.value == "indeterminate"
    assert got.reason_code == "qualifier_indeterminate"


# --------------------------------------------------------------------------- #
# 边界：混合开闭 `>20 且 ≤30`                                                   #
# --------------------------------------------------------------------------- #


def test_measured_equals_open_low_bound_is_fail() -> None:
    """点值 20.0 压在允许区间 `(20,30]` 的**开口**上 ⇒ `∩ = ∅` ⇒ `FAIL`（§5 三分）。

    允许集不含 20，点区间 `[20,20]` 唯一的点就是 20，故两侧交集为空。
    这与「限定符歧义」的 INDETERMINATE 无关：这里没有任何模糊性，20.0 就是不满足「>20」。
    """
    got = evaluate(
        measurement(text="20.0"),
        spec(
            RangeCriterion(
                low=Decimal("20"), low_closed=False, high=Decimal("30"), high_closed=True
            )
        ),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED


def test_measured_equals_closed_high_bound_of_mixed_range_is_pass() -> None:
    got = evaluate(
        measurement(text="30.0"),
        spec(
            RangeCriterion(
                low=Decimal("20"), low_closed=False, high=Decimal("30"), high_closed=True
            )
        ),
        policy=policy(),
    )

    assert got.status.value == "pass"


# --------------------------------------------------------------------------- #
# 单端无穷                                                                      #
# --------------------------------------------------------------------------- #


def test_single_sided_upper_infinite_range_accepts_larger_values() -> None:
    got = evaluate(measurement(text="300.0"), spec(at_least("20")), policy=policy())

    assert got.status.value == "pass"
    assert got.allowed_interval is not None and got.allowed_interval.high is None


def test_single_sided_lower_infinite_range_rejects_smaller_values() -> None:
    got = evaluate(measurement(text="31.0"), spec(at_most("30")), policy=policy())

    assert got.status.value == "fail"
    assert got.severity is Severity.MAJOR


def test_qualifier_above_the_closed_upper_bound_is_fail() -> None:
    """`>30` 对 `(-∞,30]`：完全在允许集之外（**不相交**）⇒ FAIL，不是 INDETERMINATE。"""
    got = evaluate(
        measurement(text="30.0", qualifier=Qualifier.GT),
        spec(at_most("30")),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED


def test_qualifier_below_the_closed_lower_bound_is_fail() -> None:
    got = evaluate(
        measurement(text="20.0", qualifier=Qualifier.LT),
        spec(at_least("20")),
        policy=policy(),
    )

    assert got.status.value == "fail"


# --------------------------------------------------------------------------- #
# 空值 / 负数 / 科学计数法（规格书点名的边界值）                                  #
# --------------------------------------------------------------------------- #


def test_missing_value_is_not_judged_not_pass() -> None:
    """纸面空白 ≠ 0，且**不得**回退到另一 `compare_target`（§7 第 1 步 / F8）。"""
    got = evaluate(
        measurement(text="", value=None), spec(closed_range("20", "30")), policy=policy()
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == "result_missing"
    assert got.exception_type is ExceptionType.MISSING
    assert got.severity is Severity.INFO


def test_unparsable_value_is_result_missing_not_fail() -> None:
    got = evaluate(
        measurement(text="-", value=None), spec(closed_range("20", "30")), policy=policy()
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == "result_missing"


def test_negative_value_is_failing_the_positive_range() -> None:
    got = evaluate(measurement(text="-5.0"), spec(closed_range("20", "30")), policy=policy())

    assert got.status.value == "fail"
    assert got.severity is Severity.MAJOR


def test_scientific_notation_value_is_compared_exactly() -> None:
    """`2.5E1` 与 `25.0` 同为点区间，比较结果必须一致（全程 `Decimal`，不得走 float）。"""
    got = evaluate(measurement(text="2.5E1"), spec(closed_range("20", "30")), policy=policy())

    assert got.status.value == "pass"
    assert got.measured == Decimal("25")


# --------------------------------------------------------------------------- #
# 结构非法（V3）与单位                                                          #
# --------------------------------------------------------------------------- #


def test_low_greater_than_high_is_spec_incomplete_not_empty_fail() -> None:
    """`low > high` 是**标准结构非法**（§4.5.2 V3），不是「空集 ⇒ 不合格」。"""
    got = evaluate(measurement(text="25.0"), spec(closed_range("30", "20")), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == "spec_incomplete"
    assert got.exception_type is None


def test_negative_span_range_criterion_is_spec_incomplete() -> None:
    got = evaluate(measurement(text="25.0"), spec(closed_range("-1", "-30")), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == "spec_incomplete"


def test_same_low_and_high_degenerates_to_point_and_is_still_judgable() -> None:
    """`low == high` **合法**（退化为点区间，§4.5.2 V3 注）。"""
    got = evaluate(measurement(text="25.0"), spec(closed_range("25", "25")), policy=policy())

    assert got.status.value == "pass"


def test_same_point_criterion_misses_the_value() -> None:
    got = evaluate(measurement(text="25.0"), spec(closed_range("26", "26")), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED


def test_unknown_unit_is_not_judged() -> None:
    got = evaluate(
        measurement(text="25.0", unit="syn-unknown"),
        spec(closed_range("20", "30")),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == UNIT_UNKNOWN


def test_dimension_conflict_is_fail_not_indeterminate() -> None:
    """单位已知但维度不同 = **真实缺陷**（§7 第 6 步 / D-6）⇒ FAIL，不是不可判定。"""
    got = evaluate(
        measurement(text="25.0", unit="kg"), spec(closed_range("20", "30")), policy=policy()
    )

    assert got.status.value == "fail"
    assert got.reason_code == UNIT_DIMENSION_CONFLICT
    assert got.exception_type is ExceptionType.UNIT_MISMATCH
    assert got.severity is Severity.MAJOR


def test_judgment_type_is_derived_from_criterion_not_stored_twice() -> None:
    got = evaluate(measurement(text="25.0"), spec(closed_range("20", "30")), policy=policy())

    assert got.judgment_type is JudgmentType.RANGE
    assert got.spec_version == "syn-ver-1"
    assert got.policy_version  # policy_version 由 policy_digest 派生（§4.7.1）


def test_internal_standard_uses_its_own_violation_code() -> None:
    """同为超差，`standard_kind=INTERNAL` 必须给出**不同的** reason_code（§4.8）。"""
    got = evaluate(
        measurement(text="31.0"),
        spec(closed_range("20", "30"), standard=StandardKind.INTERNAL),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == "internal_limit_violated"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("20.0", "pass"),
        ("25.0", "pass"),
        ("30.0", "pass"),
        ("19.99", "fail"),
        ("30.01", "fail"),
    ],
)
def test_boundary_table_sweep(text: str, expected: str) -> None:
    got = evaluate(measurement(text=text), spec(closed_range("20", "30")), policy=policy())

    assert got.status.value == expected


# --------------------------------------------------------------------------- #
# §7 第 1 步：被比较值整体缺失（数值对象一个都没有）                                #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("target", [CompareTarget.MEASURED, CompareTarget.REPORTED])
def test_missing_numeric_object_names_the_compare_target(target: CompareTarget) -> None:
    """`compare_target` 指向的**数值对象根本不存在** ⇒ `RESULT_MISSING`，`reason` 指名是哪一个。

    与「数值对象在但 `value` 为 `None`」（原文读得到、读不出数）是两件不同的事实，
    两者都归 `RESULT_MISSING`，但后者必须把 `raw_text` 带上——本用例锁的是前者：
    整段原文形如 `25.0` 却连一个 `NumericValue` 都没有（`measurement` 工厂默认不给），
    此时前置链不该退化成「当 0 处理」，也不该悄悄改去查另一个 `compare_target`。

    只断言 `status == "not_judged"` 是不够的：光看状态码看不出 `reason` 是否指对了
    `compare_target`，而 `reason` 是回改录入界面时唯一的定位线索。
    """
    got = evaluate(
        measurement(text="25.0", has_numeric=False),
        spec(closed_range("20", "30"), target=target),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == RESULT_MISSING
    assert got.reason == f"compare_target={target.name} 对应的数值对象缺失"
