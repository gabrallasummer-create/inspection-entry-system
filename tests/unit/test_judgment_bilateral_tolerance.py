"""`BILATERAL_TOLERANCE` 双边公差判定语义（§6 类型 1）—— 全部 fixture 为**合成**，未接真实标准值。

本文件与 `tests/unit/` 下 `test_judgment_*.py` 系列共用同一套写法：`test_judgment_range.py`
是样板，本文件沿用它的结构（工厂集中定义 / 每条断言打 `status / reason_code /
exception_type / severity` 四项 / 判定一律经 `engine.evaluate` 走完整前置链，不绕过）。

口径来源：`docs/reports/M4-a1-WorkBuddy实施范围.md` §6（类型 1 `BILATERAL_TOLERANCE`）、
§5（区间三分：`⊆ ⇒ PASS`、`∩ = ∅ ⇒ FAIL`、其余 `INDETERMINATE`）、§6.1（minor 带：
**双边是唯一**允许 `MINOR_DEVIATION` 的数值类型，不推广到 `RANGE`）、§4.5.1（偏差是
**非负幅值**，负号不是有符号量）、§4.5.2 V1（负偏差 ⇒ 标准结构非法）、§7（前置链）。

约定（与同系列其他文件一致）：

* 所有标准值 / 检测值都是**合成数字**，不出现任何真实业务阈值（§15-1、§12.1）。
* `nominal ± 偏差` 解算出的允许区间**两端闭合**：`50±0.05` 含 50.05，不含 50.06。
* minor 带的三条（M-a 类型 / M-b 点区间 / M-c `span > 0`）缺一即 `MAJOR`。
"""

from decimal import Decimal

import pytest

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment.engine import evaluate
from src.domain.judgment.evaluators import (
    allowed_interval,
    minor_band_severity,
    severity_for_fail,
)
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    SPEC_INCOMPLETE,
    UNIT_DIMENSION_CONFLICT,
    UNIT_UNKNOWN,
    BilateralTolerance,
    CompareTarget,
    ExceptionType,
    Interval,
    JudgmentPolicy,
    JudgmentType,
    Measurement,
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
    text: str = "50.0",
    value: object = _UNSET,
    qualifier: Qualifier = Qualifier.NONE,
    uncertainty: str | None = None,
    unit: str = "mm",
) -> Measurement:
    """合成实测输入。默认形态是**点区间**（`qualifier=NONE` 且无不确定度）。

    点区间是 minor 带（M-b）的前提；一旦带上限定符或 `±u`，超出量就无定义，
    只能退到 `MAJOR` 或 `INDETERMINATE`。
    """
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
    criterion: BilateralTolerance,
    *,
    standard: StandardKind = StandardKind.CUSTOMER,
    is_ctq: bool = False,
) -> SpecItem:
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=standard,
        item_code="syn-code",
        item_name="SYNTHETIC width",
        unit="mm",
        is_ctq=is_ctq,
        compare_target=CompareTarget.MEASURED,
        criterion=criterion,
    )


def tolerance(nominal: str = "50", upper: str = "0.05", lower: str = "0.05") -> BilateralTolerance:
    """合成双边公差 `nominal ± 偏差`。上下**同幅**便于把两侧当作同一个 `span` 讲口径。

    三个字符串都可传 `None` 表示「该要素标准未填写」；此时允许区间解算不出来。
    """
    return BilateralTolerance(
        nominal=None if nominal is None else Decimal(nominal),
        upper_deviation=None if upper is None else Decimal(upper),
        lower_deviation=None if lower is None else Decimal(lower),
    )


# --------------------------------------------------------------------------- #
# §6 类型 1：区间三分                                                           #
# --------------------------------------------------------------------------- #


def test_point_inside_tolerance_is_pass() -> None:
    got = evaluate(measurement(text="50.0"), spec(tolerance()), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_measured_exactly_at_upper_bound_is_pass_both_sides_closed() -> None:
    """正好等于上/下限：`50±0.05` 含 50.05。**两端闭合**是本类型的定义（§6 类型 1）。"""
    got = evaluate(measurement(text="50.05"), spec(tolerance()), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO
    assert got.usl == Decimal("50.05")
    assert got.lsl == Decimal("49.95")
    assert got.allowed_interval == Interval(
        low=Decimal("49.95"), low_closed=True, high=Decimal("50.05"), high_closed=True
    )


def test_measured_exactly_at_lower_bound_is_pass_both_sides_closed() -> None:
    got = evaluate(measurement(text="49.95"), spec(tolerance()), policy=policy())

    assert got.status.value == "pass"
    assert got.severity is Severity.INFO
    assert got.lsl == Decimal("49.95")


def test_upper_side_just_outside_tolerance_is_minor_deviation() -> None:
    """正偏差：与允许集**完全不相交** ⇒ FAIL。

    刚越出半个最小有效位就够 minor 带（M-a / M-b / M-c 三条全成立），详见下一节的口径对照。
    """
    got = evaluate(measurement(text="50.06"), spec(tolerance()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MINOR_DEVIATION
    assert got.severity is Severity.MINOR


def test_lower_side_just_outside_tolerance_is_minor_deviation() -> None:
    """负偏差方向（区间在下侧越界）：与上限走**同一套**三分，不另设一条路径。"""
    got = evaluate(measurement(text="49.94"), spec(tolerance()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MINOR_DEVIATION
    assert got.severity is Severity.MINOR


def test_far_outside_upper_side_is_still_fail() -> None:
    got = evaluate(measurement(text="50.10"), spec(tolerance()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.severity is Severity.MAJOR


# --------------------------------------------------------------------------- #
# §6.1 minor 带：口径对照（常驻用例）                                            #
# --------------------------------------------------------------------------- #


def test_reading_at_120_percent_of_the_tolerance_is_minor_deviation() -> None:
    """口径对照 ①：读数 = 公差 **120%** ⇒ 判 `MINOR_DEVIATION`。

    换算关系记作「公差% = 100% + excursion × 100%」。本例 `span = 0.05`、
    超出量 `50.06 - 50.05 = 0.01`，`excursion = 0.01 / 0.05 = 0.20` —— **恰好命中阈值**，
    按「`<=` 阈值 ⇒ MINOR」判 `MINOR`。阈值取等号必须是 MINOR，否则这条换算无法自洽。
    """
    got = evaluate(measurement(text="50.06"), spec(tolerance()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MINOR_DEVIATION
    assert got.severity is Severity.MINOR


def test_reading_at_121_percent_of_the_tolerance_is_major_deviation() -> None:
    """口径对照 ②：读数 = 公差 **121%** ⇒ 判 `MAJOR_DEVIATION`。

    超出量 `50.0605 - 50.05 = 0.0105`，`excursion = 0.0105 / 0.05 = 0.21 > 0.20`
    —— 越过阈值一个台阶就掉到 MAJOR，说明阈值是闭区间上的真边界、不是「大概 MINOR」。
    """
    got = evaluate(measurement(text="50.0605"), spec(tolerance()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_minor_band_needs_all_three_conditions_and_lower_side_shares_it() -> None:
    """同一换算在下侧对称成立：`49.94` 的下侧偏差同为 `0.05`，`excursion = 0.20` ⇒ MINOR。"""
    got = evaluate(measurement(text="49.94"), spec(tolerance()), policy=policy())

    assert got.status.value == "fail"
    assert got.exception_type is ExceptionType.MINOR_DEVIATION
    assert got.severity is Severity.MINOR


def test_far_outside_upper_side_is_never_minor() -> None:
    """`50.10` ⇒ `excursion = 1.0` 远大于阈值，落回 `MAJOR`。"""
    got = evaluate(measurement(text="50.10"), spec(tolerance()), policy=policy())

    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_qualifier_makes_the_measured_non_point_so_the_fail_is_major() -> None:
    """M-b 不成立：`>50.06` 不是点区间，超出量无定义 ⇒ `FAIL` 一律 `MAJOR`（§6.1）。"""
    got = evaluate(
        measurement(text="50.06", qualifier=Qualifier.GT), spec(tolerance()), policy=policy()
    )

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_uncertainty_spanning_across_the_boundary_is_indeterminate() -> None:
    """M-b 不成立：`50.06 ± 0.1` 既不在允许集内也不与之不相交 ⇒ 三分的中态（§5）。"""
    got = evaluate(measurement(text="50.06", uncertainty="0.1"), spec(tolerance()), policy=policy())

    assert got.status.value == "indeterminate"
    assert got.reason_code == "qualifier_indeterminate"
    assert got.exception_type is None
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# `span = 0`：`±0` 公差不做除法                                                 #
# --------------------------------------------------------------------------- #


def test_zero_tolerance_accepts_only_the_nominal_point() -> None:
    got = evaluate(measurement(text="50.0"), spec(tolerance("50", "0", "0")), policy=policy())

    assert got.status.value == "pass"
    assert got.severity is Severity.INFO
    assert got.usl == Decimal("50")
    assert got.lsl == Decimal("50")


def test_zero_tolerance_fail_is_major_without_dividing_by_zero() -> None:
    """`span = 0` ⇒ M-c 不成立，**直接 MAJOR**，不得把「超出 0.01」当成「无穷大 excursion」。"""
    got = evaluate(measurement(text="50.0001"), spec(tolerance("50", "0", "0")), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_zero_tolerance_rejects_values_below_nominal_too() -> None:
    got = evaluate(measurement(text="-0.0001"), spec(tolerance("50", "0", "0")), policy=policy())

    assert got.status.value == "fail"
    assert got.severity is Severity.MAJOR


# --------------------------------------------------------------------------- #
# 审计列：usl / lsl 由 nominal 与**两侧偏差**各自派生                            #
# --------------------------------------------------------------------------- #


def test_usl_and_lsl_come_from_nominal_plus_minus_each_deviation() -> None:
    """两侧偏差可以不同幅：`usl = nominal + upper_deviation`、`lsl = nominal - lower_deviation`。

    两者都要落进 `Judgment.usl` / `Judgment.lsl` 审计列，而不是只落一侧。
    """
    got = evaluate(measurement(text="50.0"), spec(tolerance("50", "0.1", "0.2")), policy=policy())

    assert got.status.value == "pass"
    assert got.usl == Decimal("50.10")
    assert got.lsl == Decimal("49.80")
    assert got.nominal == Decimal("50")
    assert got.deviation == Decimal("0")


def test_allowed_interval_of_bilateral_criterion_is_two_sided_and_closed() -> None:
    """解算层：`allowed_interval` 返回 `[-lower, +upper]` 的**双端闭合**区间（唯一入口）。"""
    got = allowed_interval(tolerance("50", "0.1", "0.2"))

    # `upper=0.1` ⇒ high = 50.1；`lower=0.2` ⇒ low = 49.8（两侧各算各的）
    assert got == Interval(
        low=Decimal("49.8"), low_closed=True, high=Decimal("50.1"), high_closed=True
    )


# --------------------------------------------------------------------------- #
# 负数 / 科学计数法（规格书点名的边界值）                                        #
# --------------------------------------------------------------------------- #


def test_negative_reading_is_fail_and_major() -> None:
    """读数为负：允许集 `[49.95, 50.05]` 与之一**完全不相交** ⇒ FAIL / MAJOR。"""
    got = evaluate(measurement(text="-5.0"), spec(tolerance()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR
    # 标准侧照常落审计列：负值不影响 `usl` / `lsl` 的解算
    assert got.usl == Decimal("50.05")
    assert got.lsl == Decimal("49.95")


def test_scientific_notation_reading_is_compared_exactly() -> None:
    """`5.0E1` 与 `50.0` 同为点区间：全程 `Decimal`，不得走 float（§6 类型 1）。"""
    got = evaluate(measurement(text="5.0E1"), spec(tolerance()), policy=policy())

    assert got.status.value == "pass"
    assert got.measured == Decimal("50")


def test_missing_reading_is_not_judged_not_zero() -> None:
    """纸面空白 ≠ 0，`None` 也不等于「0 ± 0.05」内的点（§7 第 1 步）。"""
    got = evaluate(measurement(text="", value=None), spec(tolerance()), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == "result_missing"
    assert got.exception_type is ExceptionType.MISSING
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# 标准结构非法（V1）与要素缺失                                                  #
# --------------------------------------------------------------------------- #


def test_negative_upper_deviation_is_spec_incomplete_not_a_signed_value() -> None:
    """§4.5.1：偏差是**非负幅值**。`upper_deviation < 0` 是标准结构非法 ⇒ `NOT_JUDGED`。

    绝不能把负号读成「有符号偏差」继续算出 `nominal - upper` 当作限界。
    """
    got = evaluate(
        measurement(text="50.0"), spec(tolerance("50", "-0.05", "0.05")), policy=policy()
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == SPEC_INCOMPLETE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_negative_lower_deviation_is_spec_incomplete_too() -> None:
    got = evaluate(
        measurement(text="50.0"), spec(tolerance("50", "0.05", "-0.05")), policy=policy()
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == SPEC_INCOMPLETE
    assert got.severity is Severity.INFO


def test_allowed_interval_is_none_when_an_element_is_absent() -> None:
    """要素缺失（标准未填写）⇒ 解算不出允许区间，**绝不能**退化成「缺值当 0」。

    注意：本用例只断言**解算层**（`allowed_interval`）返回 `None`；要素缺失经
    `engine.evaluate` 应归 `NOT_JUDGED / spec_incomplete`（§4.5.1 V1-b），
    该出口由 `engine.validate_criterion` 提供，属实现侧待办，见交付报告。
    """
    assert allowed_interval(tolerance(nominal=None)) is None
    assert allowed_interval(tolerance(upper=None)) is None
    assert allowed_interval(tolerance(lower=None)) is None
    assert allowed_interval(BilateralTolerance()) is None


# --------------------------------------------------------------------------- #
# 单位 / CTQ / 标准来源                                                        #
# --------------------------------------------------------------------------- #


def test_unknown_unit_is_not_judged() -> None:
    got = evaluate(measurement(text="50.0", unit="syn-unknown"), spec(tolerance()), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == UNIT_UNKNOWN
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_dimension_conflict_is_fail_not_indeterminate() -> None:
    """单位已知但维度不同 = **真实缺陷**，按 FAIL 记，不是「不可判定」（§7 第 6 步）。"""
    got = evaluate(measurement(text="50.0", unit="kg"), spec(tolerance()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == UNIT_DIMENSION_CONFLICT
    assert got.exception_type is ExceptionType.UNIT_MISMATCH
    assert got.severity is Severity.MAJOR


def test_ctq_fail_is_critical_ctq_and_beats_the_minor_band() -> None:
    """`is_ctq=True` 的 FAIL ⇒ `CRITICAL_CTQ` / `CRITICAL`，优先于 minor 带（§6 归属表）。

    同一读数（落在 minor 带内）在 `is_ctq=False` 下是 `MINOR_DEVIATION`，
    翻成 `is_ctq=True` 必须升级，不能两条路径各判各的。
    """
    ordinary = evaluate(measurement(text="50.06"), spec(tolerance()), policy=policy())
    assert ordinary.status.value == "fail"
    assert ordinary.exception_type is ExceptionType.MINOR_DEVIATION

    ctq = evaluate(measurement(text="50.06"), spec(tolerance(), is_ctq=True), policy=policy())

    assert ctq.status.value == "fail"
    assert ctq.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert ctq.exception_type is ExceptionType.CRITICAL_CTQ
    assert ctq.severity is Severity.CRITICAL


def test_internal_standard_uses_its_own_violation_code() -> None:
    """同为超差，`standard_kind=INTERNAL` 必须给出**不同的** reason_code（§4.8）。"""
    got = evaluate(
        measurement(text="50.06"),
        spec(tolerance(), standard=StandardKind.INTERNAL),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == "internal_limit_violated"
    assert got.severity is Severity.MINOR


def test_judgment_type_is_derived_from_criterion_not_stored_twice() -> None:
    got = evaluate(measurement(text="50.0"), spec(tolerance()), policy=policy())

    assert got.judgment_type is JudgmentType.BILATERAL_TOLERANCE
    assert got.spec_version == "syn-ver-1"
    assert got.policy_version  # policy_version 由 policy_digest 派生（§4.7.1）


# --------------------------------------------------------------------------- #
# 边界扫描                                                                      #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("49.95", "pass"),
        ("49.99", "pass"),
        ("50.00", "pass"),
        ("50.01", "pass"),
        ("50.05", "pass"),
        ("50.06", "fail"),
        ("50.10", "fail"),
    ],
)
def test_boundary_table_sweep(text: str, expected: str) -> None:
    got = evaluate(measurement(text=text), spec(tolerance()), policy=policy())

    assert got.status.value == expected


@pytest.mark.parametrize(
    ("text", "exception"),
    [
        ("50.06", ExceptionType.MINOR_DEVIATION),  # 120% ⇒ excursion 恰为 0.20
        ("50.0605", ExceptionType.MAJOR_DEVIATION),  # 121% ⇒ excursion 0.21
        ("49.94", ExceptionType.MINOR_DEVIATION),  # 下侧对称
    ],
)
def test_minor_band_boundary_sweep(text: str, exception: ExceptionType) -> None:
    got = evaluate(measurement(text=text), spec(tolerance()), policy=policy())

    assert got.status.value == "fail"
    assert got.exception_type is exception


# --------------------------------------------------------------------------- #
# §6.1 minor 带：`minor_band_severity` 的两条兜底出口                            #
# --------------------------------------------------------------------------- #


def test_severity_for_fail_falls_back_to_major_when_minor_band_b_elements_are_missing() -> None:
    """M-b 要素缺失（实测 / 标称 / 上下偏差任一为 `None`）⇒ 不给 MINOR，退 MAJOR。

    `minor_band_severity` 是 §6.1 那三条的集中实现，这里逐点试的是要素缺失那一条：
    标准只写了 `50 ± 0.05` 的**一半**（`upper_deviation=None`）时，超差量无从计算，
    既不能凭空给一个 `MINOR`，也不能因为「没算出 MINOR」就放行成 PASS。

    本用例直接调 `severity_for_fail` 而不是走 `engine.evaluate`：后者会在前置链第 3 步
    （V1–V9，判 `SPEC_INCOMPLETE`）就把要素不全的标准拦下，根本进不了 §6.1，
    从那里看不到这条出口。
    """
    half_specified = tolerance(nominal="50", upper=None, lower="0.05")
    measured = Interval(
        low=Decimal("50.06"), low_closed=True, high=Decimal("50.06"), high_closed=True
    )

    assert (
        minor_band_severity(measured=measured, criterion=half_specified, ratio=Decimal("0.20"))
        is None
    )
    assert (
        severity_for_fail(measured=measured, criterion=half_specified, ratio=Decimal("0.20"))
        is Severity.MAJOR
    )


def test_severity_for_fail_with_an_in_band_point_reading_yields_no_minor() -> None:
    """点实测落在允许区间内（未越界）⇒ 不给 MINOR。

    正常路径到不了这里：`engine` 会先让 `evaluate_numeric` 判出 PASS，
    根本不会去问严重度。这条出口守的是「MINOR 必须对应一个**真实存在**的超差量」——
    没有 `over > 0` 却判出 `MINOR`，等于凭精度换了一个并不存在的严重度。
    """
    criterion = tolerance()
    in_band = Interval(
        low=Decimal("50.01"), low_closed=True, high=Decimal("50.01"), high_closed=True
    )

    assert minor_band_severity(measured=in_band, criterion=criterion, ratio=Decimal("0.20")) is None
    assert (
        severity_for_fail(measured=in_band, criterion=criterion, ratio=Decimal("0.20"))
        is Severity.MAJOR
    )
