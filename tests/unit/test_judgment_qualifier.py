"""`QUALIFIER` 限定符区间语义（§5 / §5.1）—— 全部 fixture 为**合成**，未接真实标准值。

本文件与 `tests/unit/test_judgment_range.py` 同属 `test_judgment_*.py` 系列：沿用它的
写法（工厂函数集中在文件头、断言打 `status / reason_code / exception_type / severity`
四项、行宽 100、数值一律合成），便于 machine-check 的禁词扫描与清单守卫各自定位。

口径来源：`docs/reports/M4-a1-WorkBuddy实施范围.md` §5（区间三分 + 用户裁定 5 条实例）、
§5.1（限定符 × 不确定度的 7 行形态表 + 三条阻断）、§6（异常/严重度归属）、§7（前置链）。

约定（与同系列其他文件一致）：

* 所有标准值 / 检测值都是**合成数字**，不出现任何真实业务阈值（§15-1、§12.1）。
* 断言一律打 `status / reason_code / exception_type / severity` 四项，不只打 `status`。
* 判定一律经 `engine.evaluate` 走完整前置链，不绕过前置链直接调 evaluator。
"""

from decimal import Decimal

import pytest

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment.engine import evaluate
from src.domain.judgment.qualifier import (
    classify,
    interval_of,
    is_disjoint,
    overlaps,
    uncertainty_block_code,
)
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    INTERNAL_LIMIT_VIOLATED,
    QUALIFIER_INDETERMINATE,
    QUALIFIER_WITH_UNCERTAINTY,
    UNCERTAINTY_INVALID,
    CompareTarget,
    Criterion,
    ExceptionType,
    Interval,
    JudgmentPolicy,
    JudgmentType,
    Measurement,
    RangeCriterion,
    Severity,
    SpecItem,
    StandardKind,
    UnilateralLower,
    UnilateralUpper,
)

#: 「未提供数值」哨兵。`value=None` 表示「原文在但解析不出数」。
_UNSET = object()

#: 合成基准值（§5 用户裁定实例同款量级，纯假值，不对应任何真实阈值）。
_PIVOT = "0.05"


# --------------------------------------------------------------------------- #
# fixture 工厂（合成；字段名通用，不绑定任何真实检测项）                          #
# --------------------------------------------------------------------------- #


def policy(*, ratio: str = "0.20") -> JudgmentPolicy:
    """判定策略快照。单位表 / 维度表**由本用例显式注入**，domain 不内置换算表（§8）。

    只留 `mm` 一条：限定符用例全程不换单位，多放一条只会制造无关的维度分支。
    """
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal(ratio),
        formula_precision=28,
        unit_table={"mm": Decimal("1")},
        unit_dimensions={"mm": "L"},
    )


def measurement(
    *,
    text: str = _PIVOT,
    value: object = _UNSET,
    qualifier: Qualifier = Qualifier.NONE,
    uncertainty: str | None = None,
    uncertainty_invalid: bool = False,
) -> Measurement:
    """合成实测输入。默认形态是**点区间**（`qualifier=NONE` 且无不确定度）。

    关键字传参是刻意的：`text`（原文）与 `value`（解析值）分叉时极易写错位置参数，
    而「原文在、解析值缺失」正是 `RESULT_MISSING` 的断言场景。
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
            unit="mm",
            qualifier=qualifier,
            uncertainty=None if uncertainty is None else Decimal(uncertainty),
            uncertainty_invalid=uncertainty_invalid,
        ),
    )


def spec(criterion: Criterion, *, standard: StandardKind = StandardKind.CUSTOMER) -> SpecItem:
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=standard,
        item_code="syn-code",
        item_name="SYNTHETIC flag",
        unit="mm",
        is_ctq=False,
        compare_target=CompareTarget.MEASURED,
        criterion=criterion,
    )


def standard(qualifier: Qualifier, bound: str) -> Criterion:
    """标准侧的限定符形态：`LT/LE` ⇒ `UnilateralUpper`、`GT/GE` ⇒ `UnilateralLower`。

    开闭承接限定符自身的严格性：`LT` ⇒ `(-∞, usl)`、`LE` ⇒ `(-∞, usl]`、
    `GT` ⇒ `(lsl, +∞)`、`GE` ⇒ `[lsl, +∞)`（§5 区间展开表）。
    """
    if qualifier is Qualifier.LT or qualifier is Qualifier.LE:
        return UnilateralUpper(usl=Decimal(bound), closed=qualifier is not Qualifier.LT)
    return UnilateralLower(lsl=Decimal(bound), closed=qualifier is not Qualifier.GT)


def finite_range(low: str, high: str, *, low_closed: bool = True, high_closed: bool = True):
    """有限允许集 `[low, high]`（开闭可调），用来和半无限实测区间做相交/相离对照。"""
    return RangeCriterion(
        low=Decimal(low), low_closed=low_closed, high=Decimal(high), high_closed=high_closed
    )


# --------------------------------------------------------------------------- #
# §5 用户裁定 5 条实例（常驻）                                                   #
# --------------------------------------------------------------------------- #


def test_instance_1_lt_against_le_upper_bound_is_pass() -> None:
    """实例 1：`<0.05` 对 `≤0.10` ⇒ `(-∞,0.05) ⊆ (-∞,0.10]` ⇒ PASS。"""
    got = evaluate(
        measurement(qualifier=Qualifier.LT),
        spec(standard(Qualifier.LE, "0.10")),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_instance_2_lt_against_tighter_le_upper_bound_is_indeterminate() -> None:
    """实例 2：`<0.05` 对 `≤0.01` ⇒ 只**部分**相交 ⇒ 三分的中态。"""
    got = evaluate(
        measurement(qualifier=Qualifier.LT),
        spec(standard(Qualifier.LE, "0.01")),
        policy=policy(),
    )

    assert got.status.value == "indeterminate"
    assert got.reason_code == QUALIFIER_INDETERMINATE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_instance_3_lt_against_ge_lower_bound_is_fail() -> None:
    """实例 3：`<0.05` 对 `≥0.10` ⇒ 完全不相交 ⇒ FAIL（不是「不确定」）。"""
    got = evaluate(
        measurement(qualifier=Qualifier.LT),
        spec(standard(Qualifier.GE, "0.10")),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_instance_4_le_against_lt_same_bound_is_indeterminate() -> None:
    """实例 4：`≤0.05` 对 `<0.05` ⇒ 端点归属相反 ⇒ 既非子集也不相交。"""
    got = evaluate(
        measurement(qualifier=Qualifier.LE),
        spec(standard(Qualifier.LT, _PIVOT)),
        policy=policy(),
    )

    assert got.status.value == "indeterminate"
    assert got.reason_code == QUALIFIER_INDETERMINATE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_instance_5_lt_against_lt_same_bound_is_pass() -> None:
    """实例 5：`<0.05` 对 `<0.05` ⇒ 两个区间是**同一个集合**，自身必为子集 ⇒ PASS。

    按语义应为 `PASS`（§5 三分：`⊆ ⇒ PASS`；恒等集合不可能「部分相交」）。
    当前实现在共享上界处按开闭标志判子集，半无限区间因此被判成 `INDETERMINATE`；
    这是 `src/domain/judgment/qualifier.py` 的实现缺陷，已上报，**未改 `src/`**。
    """
    got = evaluate(
        measurement(qualifier=Qualifier.LT),
        spec(standard(Qualifier.LT, _PIVOT)),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# §5 限定符 × 标准形态的判定矩阵（12 组以上，每条断言 status）                    #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("measured_qualifier", "standard_qualifier", "bound", "expected"),
    [
        # `<` 实测：`(-∞, 0.05)`
        (Qualifier.LT, Qualifier.LE, "0.10", "pass"),
        (Qualifier.LT, Qualifier.LE, _PIVOT, "pass"),
        (Qualifier.LT, Qualifier.LE, "0.01", "indeterminate"),
        (Qualifier.LT, Qualifier.LT, "0.10", "pass"),
        (Qualifier.LT, Qualifier.LT, _PIVOT, "pass"),
        (Qualifier.LT, Qualifier.LT, "0.01", "indeterminate"),
        (Qualifier.LT, Qualifier.GE, _PIVOT, "fail"),
        (Qualifier.LT, Qualifier.GE, "0.10", "fail"),
        (Qualifier.LT, Qualifier.GE, "0.01", "indeterminate"),
        (Qualifier.LT, Qualifier.GT, _PIVOT, "fail"),
        (Qualifier.LT, Qualifier.GT, "0.10", "fail"),
        # `≤` 实测：`(-∞, 0.05]`
        (Qualifier.LE, Qualifier.LE, "0.10", "pass"),
        (Qualifier.LE, Qualifier.LE, _PIVOT, "pass"),
        (Qualifier.LE, Qualifier.LE, "0.01", "indeterminate"),
        (Qualifier.LE, Qualifier.LT, _PIVOT, "indeterminate"),
        (Qualifier.LE, Qualifier.LT, "0.10", "pass"),
        (Qualifier.LE, Qualifier.GE, _PIVOT, "indeterminate"),
        (Qualifier.LE, Qualifier.GT, _PIVOT, "fail"),
        (Qualifier.LE, Qualifier.GT, "0.00", "indeterminate"),
        # `>` 实测：`(0.05, +∞)`
        (Qualifier.GT, Qualifier.GE, _PIVOT, "pass"),
        (Qualifier.GT, Qualifier.GE, "0.01", "pass"),
        (Qualifier.GT, Qualifier.GE, "0.10", "indeterminate"),
        (Qualifier.GT, Qualifier.GT, "0.01", "pass"),
        (Qualifier.GT, Qualifier.GT, "0.10", "indeterminate"),
        (Qualifier.GT, Qualifier.LE, _PIVOT, "fail"),
        (Qualifier.GT, Qualifier.LE, "0.10", "indeterminate"),
        # `≥` 实测：`[0.05, +∞)`
        (Qualifier.GE, Qualifier.GE, _PIVOT, "pass"),
        (Qualifier.GE, Qualifier.GE, "0.01", "pass"),
        (Qualifier.GE, Qualifier.GE, "0.10", "indeterminate"),
        (Qualifier.GE, Qualifier.GT, "0.01", "pass"),
        (Qualifier.GE, Qualifier.GT, _PIVOT, "indeterminate"),
        (Qualifier.GE, Qualifier.LE, _PIVOT, "indeterminate"),
        (Qualifier.GE, Qualifier.LT, _PIVOT, "fail"),
        (Qualifier.GE, Qualifier.LE, "0.10", "indeterminate"),
    ],
)
def test_qualifier_matrix(
    measured_qualifier: Qualifier, standard_qualifier: Qualifier, bound: str, expected: str
) -> None:
    """`LT/LE/GT/GE` × `pass / fail / indeterminate` 的逐格断言（§5 三分）。"""
    got = evaluate(
        measurement(qualifier=measured_qualifier),
        spec(standard(standard_qualifier, bound)),
        policy=policy(),
    )

    assert got.status.value == expected


@pytest.mark.parametrize(
    ("qualifier", "bound", "expected"),
    [
        (Qualifier.LT, Qualifier.LT, "pass"),
        (Qualifier.GT, Qualifier.GT, "pass"),
    ],
)
def test_identical_half_infinite_measurements_should_be_subset(
    qualifier: Qualifier, bound: Qualifier, expected: str
) -> None:
    """恒等半无限区间 ⇒ 按语义应为 `PASS`（自身是自身的子集）。

    两个参数的 `qualifier` 与 `bound` 同时给出，是为让「实测限定符」与「标准限定符」
    在表头里各占一列、读起来不歧义。当前实现返回 `INDETERMINATE`，属实现缺陷（§5 实例 5）。
    """
    got = evaluate(
        measurement(qualifier=qualifier),
        spec(standard(bound, _PIVOT)),
        policy=policy(),
    )

    assert got.status.value == expected


# --------------------------------------------------------------------------- #
# §5 无穷边界的相交判据（逐行，不用「同理」）                                    #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("left_qualifier", "left_bound", "right_qualifier", "right_bound", "expected_overlap"),
    [
        # `(-∞, a)` 与 `(b, +∞)`：b < a 才相交
        (Qualifier.LT, "0.05", Qualifier.GT, "0.04", True),
        (Qualifier.LT, "0.05", Qualifier.GT, _PIVOT, False),
        (Qualifier.LT, "0.05", Qualifier.GE, "0.04", True),
        (Qualifier.LT, "0.05", Qualifier.GE, _PIVOT, False),
        # `(-∞, a]` 与 `(b, +∞)` / `[b, +∞)`：b == a 时仅 `[b, +∞)` 那侧相交
        (Qualifier.LE, "0.05", Qualifier.GT, _PIVOT, False),
        (Qualifier.LE, "0.05", Qualifier.GE, _PIVOT, True),
        (Qualifier.LE, "0.05", Qualifier.GT, "0.04", True),
        # `[a, +∞)` 与 `[b, +∞)`：恒非空
        (Qualifier.GE, "0.10", Qualifier.GE, "0.02", True),
        (Qualifier.GE, _PIVOT, Qualifier.GE, _PIVOT, True),
        # `(-∞, a]` 与 `(-∞, b]`：恒非空
        (Qualifier.LE, "0.10", Qualifier.LE, "0.02", True),
        (Qualifier.LT, "0.10", Qualifier.LE, "0.02", True),
    ],
)
def test_half_infinite_intersection_table(
    left_qualifier: Qualifier,
    left_bound: str,
    right_qualifier: Qualifier,
    right_bound: str,
    expected_overlap: bool,
) -> None:
    """§5「无穷边界的相交判据」逐行判据：相交非空 ⇒ `overlaps`，空 ⇒ `is_disjoint`。

    两侧的**取值也必须各自传**（表里叫 bound）：`(-∞, 0.05)` 与 `(0.04, +∞)` 相交，
    `(-∞, 0.05)` 与 `(0.05, +∞)` 不相交，差只在那个 bound 上。
    """
    left = interval_of(
        NumericValue(raw_text=left_bound, value=Decimal(left_bound), qualifier=left_qualifier)
    )
    right = interval_of(
        NumericValue(raw_text=right_bound, value=Decimal(right_bound), qualifier=right_qualifier)
    )
    assert left is not None and right is not None

    assert overlaps(left, right) is expected_overlap
    assert is_disjoint(left, right) is not expected_overlap


def test_shared_endpoint_between_two_finite_bands_is_intersection_not_gap() -> None:
    """`[0,10]` 与 `[10,20]` 共享端点 10：相交于单点 ⇒ 相交，不是「分界」。"""
    first = Interval(low=Decimal("0"), low_closed=True, high=Decimal("10"), high_closed=True)
    second = Interval(low=Decimal("10"), low_closed=True, high=Decimal("20"), high_closed=True)

    assert overlaps(first, second) is True
    assert is_disjoint(first, second) is False


def test_open_shared_endpoint_is_empty_set_not_gap() -> None:
    """`[0,10)` 与 `(10,20]`：只有端点 10 重合且两侧都开 ⇒ 空集 ⇒ 分界。"""
    first = Interval(low=Decimal("0"), low_closed=True, high=Decimal("10"), high_closed=False)
    second = Interval(low=Decimal("10"), low_closed=False, high=Decimal("20"), high_closed=True)

    assert overlaps(first, second) is False
    assert is_disjoint(first, second) is True


@pytest.mark.parametrize(
    ("qualifier", "criterion", "expected", "expected_reason"),
    [
        # 半无限实测 vs 有限允许集：半无限区间**永远不是**有限允许集的子集
        # （无界端出不去 ⇒ 不可能 PASS），只在「相离 / 部分相交」两态间分岔
        (Qualifier.LE, finite_range("0.10", "0.20"), "fail", CUSTOMER_LIMIT_VIOLATED),
        (Qualifier.LT, finite_range("0.05", "0.20"), "fail", CUSTOMER_LIMIT_VIOLATED),
        (Qualifier.LE, finite_range("0.04", "0.20"), "indeterminate", QUALIFIER_INDETERMINATE),
        (Qualifier.LT, finite_range("0.04", "0.20"), "indeterminate", QUALIFIER_INDETERMINATE),
        (Qualifier.GT, finite_range("0.20", "0.30"), "indeterminate", QUALIFIER_INDETERMINATE),
        (Qualifier.GE, finite_range("0.20", "0.30"), "indeterminate", QUALIFIER_INDETERMINATE),
        (Qualifier.GE, finite_range("0.30", "0.40"), "indeterminate", QUALIFIER_INDETERMINATE),
        (Qualifier.GT, finite_range("0.30", "0.40"), "indeterminate", QUALIFIER_INDETERMINATE),
    ],
)
def test_half_infinite_measured_against_finite_allowed(
    qualifier: Qualifier, criterion: Criterion, expected: str, expected_reason: str
) -> None:
    """半无限实测区间 vs 有限允许集（§5 相交判据的终局形态）。"""
    got = evaluate(measurement(qualifier=qualifier), spec(criterion), policy=policy())

    assert got.status.value == expected
    assert got.reason_code == expected_reason


# --------------------------------------------------------------------------- #
# §5.1 `interval_of` 的 7 行形态表（逐行断言实际 Interval，不只看判定结果）       #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("qualifier", "uncertainty", "expected"),
    [
        # 1：`qualifier=NONE`、`uncertainty=None` ⇒ 点区间
        (Qualifier.NONE, None, Interval(low=Decimal("0.05"), high=Decimal("0.05"))),
        # 2：`qualifier=NONE`、`uncertainty=0` ⇒ 仍是点区间（`0` 不是不确定度）
        (Qualifier.NONE, "0", Interval(low=Decimal("0.05"), high=Decimal("0.05"))),
        # 3：`qualifier=NONE`、`uncertainty=u>0` ⇒ `[v-u, v+u]`
        (Qualifier.NONE, "0.01", Interval(low=Decimal("0.04"), high=Decimal("0.06"))),
        # 4：`qualifier=<` ⇒ `(-∞, v)`
        (
            Qualifier.LT,
            None,
            Interval(low=None, low_closed=False, high=Decimal("0.05"), high_closed=False),
        ),
        # 5：`qualifier=≤` ⇒ `(-∞, v]`
        (
            Qualifier.LE,
            None,
            Interval(low=None, low_closed=False, high=Decimal("0.05"), high_closed=True),
        ),
        # 6：`qualifier=> ⇒ `(v, +∞)`
        (
            Qualifier.GT,
            None,
            Interval(low=Decimal("0.05"), low_closed=False, high=None, high_closed=False),
        ),
        # 7：`qualifier=≥` ⇒ `[v, +∞)`
        (
            Qualifier.GE,
            None,
            Interval(low=Decimal("0.05"), low_closed=True, high=None, high_closed=False),
        ),
    ],
)
def test_interval_of_form_table(
    qualifier: Qualifier, uncertainty: str | None, expected: Interval
) -> None:
    got = interval_of(
        NumericValue(
            raw_text=_PIVOT,
            value=Decimal(_PIVOT),
            qualifier=qualifier,
            uncertainty=None if uncertainty is None else Decimal(uncertainty),
        )
    )

    assert got == expected


@pytest.mark.parametrize(
    ("qualifier", "uncertainty", "uncertainty_invalid", "value"),
    [
        # `qualifier ≠ NONE` 且 `uncertainty` 非 None ⇒ 不构造区间
        (Qualifier.LT, "0.01", False, _PIVOT),
        (Qualifier.LE, "0", False, _PIVOT),
        (Qualifier.GT, "0.01", False, _PIVOT),
        (Qualifier.GE, "0.01", False, _PIVOT),
        # `uncertainty_invalid=True`（`uncertainty` 本身为 None）
        (Qualifier.NONE, None, True, _PIVOT),
        (Qualifier.NONE, "0.01", True, _PIVOT),  # 两个事实同时成立：无效优先
        # `uncertainty < 0`
        (Qualifier.NONE, "-0.01", False, _PIVOT),
        (Qualifier.LT, "-0.01", False, _PIVOT),
        # `value is None`（但 `numeric` 非 None）
        (Qualifier.NONE, None, False, None),
        (Qualifier.LT, None, False, None),
    ],
)
def test_interval_of_refuses_to_construct_on_blocked_shapes(
    qualifier: Qualifier,
    uncertainty: str | None,
    uncertainty_invalid: bool,
    value: str | None,
) -> None:
    got = interval_of(
        NumericValue(
            raw_text=_PIVOT,
            value=None if value is None else Decimal(value),
            qualifier=qualifier,
            uncertainty=None if uncertainty is None else Decimal(uncertainty),
            uncertainty_invalid=uncertainty_invalid,
        )
    )

    assert got is None


@pytest.mark.parametrize(
    ("qualifier", "uncertainty", "uncertainty_invalid", "expected_block"),
    [
        (Qualifier.NONE, "0.01", False, None),
        (Qualifier.NONE, "0", False, None),
        (Qualifier.LT, None, False, None),
        (Qualifier.LT, "0.01", False, QUALIFIER_WITH_UNCERTAINTY),
        (Qualifier.GE, "0.01", False, QUALIFIER_WITH_UNCERTAINTY),
        (Qualifier.NONE, None, True, UNCERTAINTY_INVALID),
        (Qualifier.LT, "0.01", True, UNCERTAINTY_INVALID),
        (Qualifier.NONE, "-0.01", False, UNCERTAINTY_INVALID),
    ],
)
def test_uncertainty_block_code_discriminates_the_two_facts(
    qualifier: Qualifier,
    uncertainty: str | None,
    uncertainty_invalid: bool,
    expected_block: str | None,
) -> None:
    """`UNCERTAINTY_INVALID` 与 `QUALIFIER_WITH_UNCERTAINTY` 是**两个不同事实**（N-2）。"""
    got = uncertainty_block_code(
        NumericValue(
            raw_text=_PIVOT,
            value=Decimal(_PIVOT),
            qualifier=qualifier,
            uncertainty=None if uncertainty is None else Decimal(uncertainty),
            uncertainty_invalid=uncertainty_invalid,
        )
    )

    assert got == expected_block


# --------------------------------------------------------------------------- #
# 无 float 参与（§5 实现约束）                                                  #
# --------------------------------------------------------------------------- #


def test_interval_is_built_from_decimal_only_never_float() -> None:
    got = interval_of(
        NumericValue(
            raw_text=_PIVOT,
            value=Decimal(_PIVOT),
            qualifier=Qualifier.NONE,
            uncertainty=Decimal("0.01"),
        )
    )
    assert got is not None

    assert isinstance(got.low, Decimal)
    assert isinstance(got.high, Decimal)
    assert got.low == Decimal("0.04")
    assert got.high == Decimal("0.06")
    # 0.04 / 0.06 都没有精确的二进制表示：一旦有 float 参与，端点必然对不上
    assert got.low != Decimal(float("0.04"))
    assert got.high != Decimal(float("0.06"))


def test_infinite_end_is_none_not_infinity_arithmetic() -> None:
    """无穷端必须是 `None`：**禁止** `Decimal("Infinity")` / float（`§5` 明令）。"""
    got = interval_of(NumericValue(raw_text=_PIVOT, value=Decimal(_PIVOT), qualifier=Qualifier.LT))
    assert got is not None

    assert got.low is None
    assert got.low is not float("-inf")
    assert got.low is not Decimal("-Infinity")
    assert got.high == Decimal("0.05")
    assert float("inf") not in (got.low, got.high)
    assert Decimal("Infinity") not in (got.low, got.high)


def test_classify_returns_the_three_way_sentinel_on_partial_overlap() -> None:
    """`classify` 的三值：`True` = 子集、`False` = 相离、`None` = 部分相交（§5）。"""
    measured = Interval(low=None, high=Decimal("0.05"), high_closed=False)
    allowed = Interval(low=Decimal("0.01"), high=Decimal("0.09"), high_closed=True)

    assert classify(measured, allowed) is None
    assert (
        classify(Interval(low=None, high=Decimal("0.05")), Interval(low=None, high=Decimal("0.10")))
        is True
    )
    assert (
        classify(Interval(low=None, high=Decimal("0.05")), Interval(low=Decimal("0.06"), high=None))
        is False
    )


# --------------------------------------------------------------------------- #
# §7 前置链第 2 / 2b 步：三条阻断（走 `engine.evaluate`）                        #
# --------------------------------------------------------------------------- #


def test_uncertainty_invalid_flag_blocks_the_judgment() -> None:
    got = evaluate(
        measurement(uncertainty_invalid=True), spec(standard(Qualifier.GE, "0.01")), policy=policy()
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == UNCERTAINTY_INVALID
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_negative_uncertainty_blocks_the_judgment() -> None:
    got = evaluate(
        measurement(uncertainty="-0.01"), spec(standard(Qualifier.GE, "0.01")), policy=policy()
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == UNCERTAINTY_INVALID
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_qualifier_together_with_uncertainty_has_its_own_block_code() -> None:
    """`qualifier=<` + 合法 `uncertainty=0.01` ⇒ 另一码，且**不**记成 `UNCERTAINTY_INVALID`。

    若此处退化成 `UNCERTAINTY_INVALID`，机器原因码就会说假话（N-2 裁定）。
    """
    got = evaluate(
        measurement(qualifier=Qualifier.LT, uncertainty="0.01"),
        spec(finite_range("0", "1")),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == QUALIFIER_WITH_UNCERTAINTY
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_invalid_uncertainty_keeps_its_own_code_even_with_a_qualifier() -> None:
    """两个事实同时成立时，`UNCERTAINTY_INVALID` 优先（顺序即规范）。"""
    got = evaluate(
        measurement(qualifier=Qualifier.LT, uncertainty="0.01", uncertainty_invalid=True),
        spec(finite_range("0", "1")),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == UNCERTAINTY_INVALID
    assert got.reason_code != QUALIFIER_WITH_UNCERTAINTY


def test_unparsable_value_still_ends_up_as_result_missing() -> None:
    """§5.1 第 7 行：`value is None` 但 `numeric` 非 None ⇒ `RESULT_MISSING`（F8）。"""
    got = evaluate(measurement(value=None), spec(standard(Qualifier.GE, "0.01")), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == "result_missing"
    assert got.exception_type is ExceptionType.MISSING
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# §6 归属表                                                                     #
# --------------------------------------------------------------------------- #


def test_indeterminate_has_no_exception_classification() -> None:
    got = evaluate(
        measurement(qualifier=Qualifier.LT), spec(finite_range("0.01", "0.20")), policy=policy()
    )

    assert got.status.value == "indeterminate"
    assert got.reason_code == QUALIFIER_INDETERMINATE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_fail_on_customer_standard_carries_customer_code() -> None:
    got = evaluate(
        measurement(qualifier=Qualifier.LT),
        spec(standard(Qualifier.GT, _PIVOT), standard=StandardKind.CUSTOMER),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_fail_on_internal_standard_carries_internal_code() -> None:
    """同为超差，`standard_kind=INTERNAL` 必须给出**不同的** reason_code（§4.8）。"""
    got = evaluate(
        measurement(qualifier=Qualifier.LT),
        spec(standard(Qualifier.GT, _PIVOT), standard=StandardKind.INTERNAL),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == INTERNAL_LIMIT_VIOLATED
    assert got.reason_code != CUSTOMER_LIMIT_VIOLATED
    assert got.severity is Severity.MAJOR


def test_qualifier_judgment_type_is_derived_not_stored_twice() -> None:
    got = evaluate(
        measurement(qualifier=Qualifier.LT),
        spec(standard(Qualifier.LE, "0.10")),
        policy=policy(),
    )

    assert got.judgment_type is JudgmentType.UNILATERAL_UPPER
    assert got.policy_version  # policy_version 由 policy_digest 派生（§4.7.1）
