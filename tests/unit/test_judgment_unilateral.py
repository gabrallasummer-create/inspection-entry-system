"""`UNILATERAL_UPPER` / `UNILATERAL_LOWER` 单边判定语义（§6 类型 2/3）—— 全部 fixture 为**合成**，
未接真实标准值。

本文件与 `tests/unit/` 下 `test_judgment_*.py` 系列共用同一套写法：`test_judgment_range.py`
是样板，本文件沿用它的结构（工厂集中定义 / 每条断言打 `status / reason_code /
exception_type / severity` 四项 / 判定一律经 `engine.evaluate` 走完整前置链，不绕过）。

口径来源：`docs/reports/M4-a1-WorkBuddy实施范围.md` §6（类型 2 `UNILATERAL_UPPER`、
类型 3 `UNILATERAL_LOWER`）、§5（区间三分）、§4.5.2 **V9**（限值缺失 = 标准未填写，
不是「无上限 / 无下限」）、§6.1（minor 带只限 `BILATERAL_TOLERANCE`，单边的 `FAIL` 即
`MAJOR_DEVIATION`）、§7（前置链）。

约定（与同系列其他文件一致）：

* 所有标准值 / 检测值都是**合成数字**，不出现任何真实业务阈值（§15-1、§12.1）。
* `closed=True` ⇒ `(-∞, usl]` / `[lsl, +∞)`；`closed=False` ⇒ `(-∞, usl)` / `(lsl, +∞)`。
* 单边判定的另一头是**无穷**（`low=None` / `high=None`），不是某个具体限值。
"""

from decimal import Decimal

import pytest

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment.engine import evaluate
from src.domain.judgment.evaluators import allowed_interval
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    INTERNAL_LIMIT_VIOLATED,
    SPEC_INCOMPLETE,
    UNIT_UNKNOWN,
    CompareTarget,
    ExceptionType,
    Interval,
    JudgmentPolicy,
    JudgmentType,
    Measurement,
    Severity,
    SpecItem,
    StandardKind,
    UnilateralLower,
    UnilateralUpper,
)

#: 「未提供数值」哨兵。`value=None` 表示「原文在但解析不出数」，两者都要归 `RESULT_MISSING`。
_UNSET = object()


# --------------------------------------------------------------------------- #
# fixture 工厂（合成；字段名通用，不绑定任何真实检测项）                          #
# --------------------------------------------------------------------------- #


def policy(*, ratio: str = "0.20") -> JudgmentPolicy:
    """判定策略快照。单位表 / 维度表**由本用例显式注入**，domain 不内置换算表（§8）。"""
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
    """合成实测输入。默认形态是**点区间**（`qualifier=NONE` 且无不确定度）。"""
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
    criterion: UnilateralUpper | UnilateralLower,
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


def upper_limit(usl: str | None = "50", *, closed: bool = True) -> UnilateralUpper:
    """单边上限：允许集 `(-∞, usl]` / `(-∞, usl)`。`usl=None` = 标准未填写（V9）。"""
    return UnilateralUpper(usl=None if usl is None else Decimal(usl), closed=closed)


def lower_limit(lsl: str | None = "50", *, closed: bool = True) -> UnilateralLower:
    """单边下限：允许集 `[lsl, +∞)` / `(lsl, +∞)`。`lsl=None` = 标准未填写（V9）。"""
    return UnilateralLower(lsl=None if lsl is None else Decimal(lsl), closed=closed)


# --------------------------------------------------------------------------- #
# §6 类型 2/3：上限 / 下限                                                      #
# --------------------------------------------------------------------------- #


def test_value_below_usl_is_pass() -> None:
    got = evaluate(measurement(text="49.0"), spec(upper_limit()), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_value_equal_to_closed_usl_is_pass() -> None:
    """`closed=True` ⇒ 允许集含端点，正好等于限值 ⇒ PASS。"""
    got = evaluate(measurement(text="50.0"), spec(upper_limit()), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_value_above_usl_is_fail() -> None:
    """越界 ⇒ FAIL。单边**没有** minor 带（§6.1 M-a 只认 `BILATERAL_TOLERANCE`）⇒ MAJOR。"""
    got = evaluate(measurement(text="50.1"), spec(upper_limit()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_value_above_lsl_is_pass() -> None:
    got = evaluate(measurement(text="51.0"), spec(lower_limit()), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_value_equal_to_closed_lsl_is_pass() -> None:
    got = evaluate(measurement(text="50.0"), spec(lower_limit()), policy=policy())

    assert got.status.value == "pass"
    assert got.severity is Severity.INFO


def test_value_below_lsl_is_fail() -> None:
    got = evaluate(measurement(text="49.9"), spec(lower_limit()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


# --------------------------------------------------------------------------- #
# `closed=False`：端点被排除（必红反例）                                        #
# --------------------------------------------------------------------------- #


def test_open_usl_equals_the_boundary_point_is_fail() -> None:
    """`closed=False` × 读数正好等于限值 ⇒ `FAIL`（§5 三分：`∩ = ∅`）。

    允许集是 `(-∞,50)`（不含 50），实测是点区间 `[50,50]`。`[50,50]` 里**没有任何一个点**
    落在 `(-∞,50)` 内，故 `∩ = ∅` ⇒ FAIL。读数 50.0 不满足「< 50」就是不满足，
    不能因为「差得极少」就落进中态；真正会走中态的是**限定符本身有歧义**的情形
    （例如 `≤0.05` 对 `<0.05`，见 §5 实例 4），而不是点值恰好压在开界上。
    """
    got = evaluate(measurement(text="50.0"), spec(upper_limit(closed=False)), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.severity is Severity.MAJOR


def test_open_usl_still_passes_below_the_boundary() -> None:
    got = evaluate(measurement(text="49.9"), spec(upper_limit(closed=False)), policy=policy())

    assert got.status.value == "pass"
    assert got.exception_type is ExceptionType.OK


def test_open_usl_fails_above_the_boundary() -> None:
    got = evaluate(measurement(text="50.1"), spec(upper_limit(closed=False)), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.severity is Severity.MAJOR


def test_open_lsl_equals_the_boundary_point_is_fail() -> None:
    """下限侧对称：点区间 `[50,50]` 压在 `(50, +∞)` 的开口上 ⇒ `∩ = ∅` ⇒ `FAIL`。"""
    got = evaluate(measurement(text="50.0"), spec(lower_limit(closed=False)), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.severity is Severity.MAJOR


def test_open_lsl_fails_below_the_boundary() -> None:
    got = evaluate(measurement(text="49.9"), spec(lower_limit(closed=False)), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.severity is Severity.MAJOR


# --------------------------------------------------------------------------- #
# V9：限值缺失 = 标准未填写（既不是 0，也不是「无上限」）                        #
# --------------------------------------------------------------------------- #


def test_missing_usl_is_spec_incomplete_not_infinite_limit() -> None:
    """`usl=None` 不是「没有上限」：标准没写 ⇒ 解算不出允许区间 ⇒ `NOT_JUDGED`。"""
    got = evaluate(measurement(text="50.0"), spec(upper_limit(usl=None)), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == SPEC_INCOMPLETE
    assert got.exception_type is None
    assert got.severity is Severity.INFO
    assert allowed_interval(upper_limit(usl=None)) is None


def test_missing_lsl_is_spec_incomplete_too() -> None:
    got = evaluate(measurement(text="50.0"), spec(lower_limit(lsl=None)), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == SPEC_INCOMPLETE
    assert got.severity is Severity.INFO
    assert allowed_interval(lower_limit(lsl=None)) is None


# --------------------------------------------------------------------------- #
# 单端无穷：另一侧不是具体限值                                                  #
# --------------------------------------------------------------------------- #


def test_upper_limit_allowance_is_unbounded_below() -> None:
    """上限判定不受 `-∞` 那头影响：极小读数照样 PASS，允许集下界为 `None`。"""
    got = evaluate(measurement(text="-1000000000"), spec(upper_limit()), policy=policy())

    assert got.status.value == "pass"
    assert got.allowed_interval is not None and got.allowed_interval.low is None
    assert got.allowed_interval == Interval(
        low=None, low_closed=False, high=Decimal("50"), high_closed=True
    )


def test_lower_limit_allowance_is_unbounded_above() -> None:
    got = evaluate(measurement(text="1000000000"), spec(lower_limit()), policy=policy())

    assert got.status.value == "pass"
    assert got.allowed_interval is not None and got.allowed_interval.high is None
    assert got.allowed_interval == Interval(
        low=Decimal("50"), low_closed=True, high=None, high_closed=False
    )


def test_open_upper_interval_excludes_the_end_point_in_solving_layer() -> None:
    """解算层：`closed=False` 的允许集把端点排除在外（表里 `high_closed=False`）。"""
    assert allowed_interval(upper_limit(closed=False)) == Interval(
        low=None, low_closed=False, high=Decimal("50"), high_closed=False
    )
    assert allowed_interval(lower_limit(closed=False)) == Interval(
        low=Decimal("50"), low_closed=False, high=None, high_closed=False
    )


# --------------------------------------------------------------------------- #
# 审计列：usl / lsl 各落一列，另一侧为 `None`（不是 0）                          #
# --------------------------------------------------------------------------- #


def test_upper_limit_audit_columns_carry_usl_only() -> None:
    got = evaluate(measurement(text="49.0"), spec(upper_limit()), policy=policy())

    assert got.status.value == "pass"
    assert got.usl == Decimal("50")
    assert got.lsl is None
    assert got.judgment_type is JudgmentType.UNILATERAL_UPPER


def test_lower_limit_audit_columns_carry_lsl_only() -> None:
    got = evaluate(measurement(text="51.0"), spec(lower_limit()), policy=policy())

    assert got.status.value == "pass"
    assert got.lsl == Decimal("50")
    assert got.usl is None
    assert got.judgment_type is JudgmentType.UNILATERAL_LOWER


# --------------------------------------------------------------------------- #
# 限定符组合                                                                    #
# --------------------------------------------------------------------------- #


def test_le_qualifier_reaching_the_closed_usl_is_pass() -> None:
    """`≤50` 对 `(-∞,50]`：端点闭合对齐 ⇒ 子集成立 ⇒ PASS。"""
    got = evaluate(
        measurement(text="50.0", qualifier=Qualifier.LE), spec(upper_limit()), policy=policy()
    )

    assert got.status.value == "pass"
    assert got.exception_type is ExceptionType.OK


def test_lt_qualifier_open_at_the_usl_is_pass() -> None:
    """`<50` 对 `(-∞,50]`：上界更紧且开，仍是子集 ⇒ PASS（更严的读数不冤枉值）。"""
    got = evaluate(
        measurement(text="50.0", qualifier=Qualifier.LT), spec(upper_limit()), policy=policy()
    )

    assert got.status.value == "pass"
    assert got.severity is Severity.INFO


def test_ge_qualifier_crossing_the_upper_limit_is_indeterminate() -> None:
    """`≥50` 对 `(-∞,50]`：上半支越出允许集、下半支还在里面 ⇒ 三分的中态。"""
    got = evaluate(
        measurement(text="50.0", qualifier=Qualifier.GE), spec(upper_limit()), policy=policy()
    )

    assert got.status.value == "indeterminate"
    assert got.reason_code == "qualifier_indeterminate"
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_gt_qualifier_above_the_upper_limit_is_fail() -> None:
    """`>51` 对 `(-∞,50]`：完全在允许集之外 ⇒ FAIL（不是「大概不可判定」）。"""
    got = evaluate(
        measurement(text="51.0", qualifier=Qualifier.GT), spec(upper_limit()), policy=policy()
    )

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_le_qualifier_below_a_lower_limit_is_fail() -> None:
    """下限侧的限定符形态：`≤49` 对 `[50,+∞)` 完全不相交 ⇒ FAIL。"""
    got = evaluate(
        measurement(text="49.0", qualifier=Qualifier.LE), spec(lower_limit()), policy=policy()
    )

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.severity is Severity.MAJOR


# --------------------------------------------------------------------------- #
# 空值 / CTQ / 标准来源                                                        #
# --------------------------------------------------------------------------- #


def test_missing_reading_is_result_missing_not_infinite_valid() -> None:
    """纸面空白 ≠ 0，也 ≠「无限合规」（§7 第 1 步）。"""
    got = evaluate(measurement(text="", value=None), spec(upper_limit()), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == "result_missing"
    assert got.exception_type is ExceptionType.MISSING
    assert got.severity is Severity.INFO


def test_missing_reading_against_a_lower_limit_is_result_missing() -> None:
    got = evaluate(measurement(text="", value=None), spec(lower_limit()), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == "result_missing"
    assert got.exception_type is ExceptionType.MISSING


def test_ctq_fail_is_critical_ctq() -> None:
    """`is_ctq=True` 的 FAIL ⇒ `CRITICAL_CTQ` / `CRITICAL`，优先于任何 minor 设想（§6 归属表）。"""
    upper = evaluate(measurement(text="50.1"), spec(upper_limit(), is_ctq=True), policy=policy())
    lower = evaluate(measurement(text="49.9"), spec(lower_limit(), is_ctq=True), policy=policy())

    for got in (upper, lower):
        assert got.status.value == "fail"
        assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
        assert got.exception_type is ExceptionType.CRITICAL_CTQ
        assert got.severity is Severity.CRITICAL


def test_internal_standard_uses_its_own_violation_code() -> None:
    got = evaluate(
        measurement(text="50.1"),
        spec(upper_limit(), standard=StandardKind.INTERNAL),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == INTERNAL_LIMIT_VIOLATED
    assert got.severity is Severity.MAJOR


def test_unknown_unit_is_not_judged() -> None:
    got = evaluate(
        measurement(text="50.0", unit="syn-unknown"), spec(upper_limit()), policy=policy()
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == UNIT_UNKNOWN
    assert got.exception_type is None
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# 边界扫描                                                                      #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("49.99", "pass"),
        ("50.00", "pass"),
        ("50.01", "fail"),
        ("51.00", "fail"),
    ],
)
def test_upper_boundary_table_sweep(text: str, expected: str) -> None:
    got = evaluate(measurement(text=text), spec(upper_limit()), policy=policy())

    assert got.status.value == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("49.99", "fail"),
        ("50.00", "pass"),
        ("50.01", "pass"),
    ],
)
def test_lower_boundary_table_sweep(text: str, expected: str) -> None:
    got = evaluate(measurement(text=text), spec(lower_limit()), policy=policy())

    assert got.status.value == expected


@pytest.mark.parametrize(("closed",), [(True,), (False,)])
def test_boundary_point_depend_on_closedness(closed: bool) -> None:
    """同一读数（正好等于限值）在两态下结论相反：`closed=True` ⇒ PASS，否则 ⇒ FAIL。

    开态下点值落在允许集之外（`∩ = ∅`），这是**确定性**的 FAIL；它与「限定符有歧义」
    导致的 INDETERMINATE 是两条完全不同的路径，不要混为一谈。
    """
    got = evaluate(measurement(text="50.0"), spec(upper_limit(closed=closed)), policy=policy())

    assert got.status.value == ("pass" if closed else "fail")
