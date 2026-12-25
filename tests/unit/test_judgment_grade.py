"""`GRADE` 判定语义（§6 类型 6）—— 全部 fixture 为**合成**，未接真实标准值。

本文件与 `tests/unit/test_judgment_range.py` 同属 `test_judgment_*.py` 系列，沿用同一套
写法与命名（工厂集中定义、每条断言打四项、行宽 100），便于 machine-check 的禁词扫描与
清单守卫各自定位。

口径来源：`docs/reports/M4-a1-WorkBuddy实施范围.md` §6（类型 6 `GRADE`）、§4.5.2
（V6 / V7 与「实测跨带」的严格区分）、§6.1（`GRADE` 不设 minor 带）、§7（前置链）。

约定（与同系列其他文件一致）：

* 所有等级带边界 / 检测值都是**合成数字**，不出现任何真实业务阈值（§15-1、§12.1）。
* 断言一律打 `status / reason_code / exception_type / severity` 四项，不只打 `status`。
* 判定一律经 `engine.evaluate` 走完整前置链，不绕过前置链直接调 evaluator。
"""

from decimal import Decimal

import pytest

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment.engine import evaluate, validate_criterion
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    GRADE_BAND_AMBIGUOUS,
    INTERNAL_LIMIT_VIOLATED,
    SPEC_INCOMPLETE,
    CompareTarget,
    ExceptionType,
    GradeBand,
    GradeCriterion,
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

    `GRADE` 在 §7 里仍走**数值类**分支（区间比较），所以单位换算照跑，表必须给得出；
    `GRADE` 的 `FAIL` 不设 minor 带（§6.1），`ratio` 在本文件里只作占位。
    """
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal(ratio),
        formula_precision=28,
        unit_table={"mm": Decimal("1")},
        unit_dimensions={"mm": "L"},
    )


def measurement(
    *,
    text: str = "5.0",
    value: object = _UNSET,
    qualifier: Qualifier = Qualifier.NONE,
    uncertainty: str | None = None,
    unit: str = "mm",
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
            unit=unit,
            qualifier=qualifier,
            uncertainty=None if uncertainty is None else Decimal(uncertainty),
        ),
    )


def spec(
    criterion: GradeCriterion,
    *,
    standard: StandardKind = StandardKind.CUSTOMER,
    is_ctq: bool = False,
) -> SpecItem:
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=standard,
        item_code="syn-code",
        item_name="SYNTHETIC appearance grade",
        unit="mm",
        is_ctq=is_ctq,
        compare_target=CompareTarget.MEASURED,
        criterion=criterion,
    )


def band(
    grade: str,
    low: Decimal | None = None,
    *,
    low_closed: bool = True,
    high: Decimal | None = None,
    high_closed: bool = True,
) -> GradeBand:
    """一条等级带。`low=None` / `high=None` 表示该侧**无界**（§4.5.2）。"""
    return GradeBand(
        grade=grade, low=low, low_closed=low_closed, high=high, high_closed=high_closed
    )


def grade_bands() -> tuple[GradeBand, ...]:
    """默认三带：A `[0,10]` / B `[10,20]` / C `[20,30]`。

    相邻带共享端点（`10` / `20`）是**合法分界**；会判跨带的是「测值恰好落在分界上」。
    """
    return (
        band("A", Decimal("0"), high=Decimal("10")),
        band("B", Decimal("10"), high=Decimal("20")),
        band("C", Decimal("20"), high=Decimal("30")),
    )


def grade_criterion(
    bands: tuple[GradeBand, ...] | None = None,
    allowed: tuple[str, ...] = ("A", "B"),
) -> GradeCriterion:
    """默认条件：三带 + 允许 A/B（`C` 故意不在 `allowed` 内，供「命中但不允许」用例）。"""
    return GradeCriterion(bands=grade_bands() if bands is None else bands, allowed=tuple(allowed))


# --------------------------------------------------------------------------- #
# §6 类型 6（上）：命中唯一带且 grade ∈ allowed                                  #
# --------------------------------------------------------------------------- #


def test_unique_band_hit_and_grade_in_allowed_is_pass() -> None:
    got = evaluate(measurement(text="5.0"), spec(grade_criterion()), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_judgment_type_is_grade_and_measured_interval_survives_same_unit_rescale() -> None:
    """`GRADE` 走数值分支 ⇒ 仍过单位换算；同单位换算因子为 1，区间不得被改写。"""
    got = evaluate(measurement(text="5.0"), spec(grade_criterion()), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO
    assert got.judgment_type is JudgmentType.GRADE
    assert got.spec_version == "syn-ver-1"
    assert got.measured_interval == Interval(
        low=Decimal("5"), low_closed=True, high=Decimal("5"), high_closed=True
    )


def test_hit_but_grade_not_in_allowed_is_fail() -> None:
    """命中 C（不在 `allowed`）= 定级明确但等级不合格 ⇒ FAIL，不是 INDETERMINATE。"""
    got = evaluate(measurement(text="25.0"), spec(grade_criterion()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    # GRADE 不设 minor 带（§6.1）⇒ FAIL 即 MAJOR_DEVIATION
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


# --------------------------------------------------------------------------- #
# §4.5.2：跨带（测量侧）≠ bands 重叠（标准侧）—— 两者不得同判                    #
# --------------------------------------------------------------------------- #


def test_straddling_two_bands_is_indeterminate_not_fail() -> None:
    """测值恰好落在共享端点 `10` 上：同时压住 A 与 B ⇒ 跨带 ⇒ INDETERMINATE。"""
    got = evaluate(measurement(text="10.0"), spec(grade_criterion()), policy=policy())

    assert got.status.value == "indeterminate"
    assert got.reason_code == GRADE_BAND_AMBIGUOUS
    assert got.exception_type is None  # INDETERMINATE 无异常分类（§6 归属表）
    assert got.severity is Severity.INFO


def test_overlapping_bands_are_spec_incomplete_not_grade_band_ambiguous() -> None:
    """`bands` 自身重叠（A `[0,10]` 与 Z `[0,30]`）= **标准结构非法**（V6）。

    与上一用例的对照：一个要修标准，一个要人工复核，`status` 必须**不同**（§4.5.2）。
    """
    bands = (
        band("A", Decimal("0"), high=Decimal("10")),
        band("B", Decimal("10"), high=Decimal("20")),
        band("Z", Decimal("0"), high=Decimal("30")),
    )
    got = evaluate(measurement(text="5.0"), spec(grade_criterion(bands=bands)), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == SPEC_INCOMPLETE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_adjacent_bands_sharing_an_endpoint_are_not_overlapping() -> None:
    """共享端点是**分界**不是重叠：V6 只对开区间判重叠 ⇒ 默认三带结构合法。

    结构合法还必须落到「判得出结论」上：`19.9` 贴着 `20` 这条分界仍只压住 B ⇒ PASS。
    """
    assert validate_criterion(grade_criterion()) is None
    got = evaluate(measurement(text="19.9"), spec(grade_criterion()), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_measured_strictly_inside_a_band_is_pass_despite_shared_endpoints() -> None:
    """三带共享端点并不使判定变成跨带：`9.9` 只压住 A ⇒ PASS。"""
    got = evaluate(measurement(text="9.9"), spec(grade_criterion()), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# 带外 / 带边界                                                                 #
# --------------------------------------------------------------------------- #


def test_below_all_bands_is_fail() -> None:
    got = evaluate(measurement(text="-1.0"), spec(grade_criterion()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_above_all_bands_is_fail() -> None:
    got = evaluate(measurement(text="40.0"), spec(grade_criterion()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_measured_equal_to_band_lower_bound_is_pass() -> None:
    """正好等于带的下界 `0`：两端闭合的带**含**下界 ⇒ PASS。"""
    got = evaluate(measurement(text="0.0"), spec(grade_criterion()), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_measured_equal_to_single_band_upper_bound_is_pass() -> None:
    """单带 `[0,10]` 的上界 `10`：只压住这一带 ⇒ 不跨带 ⇒ PASS（边界值）。"""
    bands = (band("A", Decimal("0"), high=Decimal("10")),)
    got = evaluate(measurement(text="10.0"), spec(grade_criterion(bands, ("A",))), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# 单端无界带                                                                    #
# --------------------------------------------------------------------------- #


def test_single_ended_unbounded_bands_keep_the_shared_boundary_legible() -> None:
    """两带分别只在**一侧**有界：`L` 无下界、`H` 无上界，仍共享 `10` 这个分界。"""
    bands = (band("L", high=Decimal("10")), band("H", Decimal("10"), high=None))
    criterion = grade_criterion(bands, ("L", "H"))

    assert validate_criterion(criterion) is None
    got = evaluate(measurement(text="50.0"), spec(criterion), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_measured_below_an_unbounded_upper_band_is_pass() -> None:
    bands = (band("L", high=Decimal("10")), band("H", Decimal("10"), high=None))

    got = evaluate(
        measurement(text="-5.0"), spec(grade_criterion(bands, ("L", "H"))), policy=policy()
    )

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_measured_above_an_unbounded_lower_band_is_pass() -> None:
    bands = (band("L", high=Decimal("10")), band("H", Decimal("10"), high=None))

    got = evaluate(
        measurement(text="50.0"), spec(grade_criterion(bands, ("L", "H"))), policy=policy()
    )

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_measured_on_the_shared_boundary_of_unbounded_bands_is_indeterminate() -> None:
    bands = (band("L", high=Decimal("10")), band("H", Decimal("10"), high=None))

    got = evaluate(
        measurement(text="10.0"), spec(grade_criterion(bands, ("L", "H"))), policy=policy()
    )

    assert got.status.value == "indeterminate"
    assert got.reason_code == GRADE_BAND_AMBIGUOUS
    assert got.exception_type is None
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# V6 / V7：标准结构非法                                                         #
# --------------------------------------------------------------------------- #


def test_empty_bands_is_spec_incomplete() -> None:
    """`bands` 为空（V6）= 标准没写等级带，不是「什么带都不合格」。"""
    got = evaluate(measurement(text="5.0"), spec(grade_criterion(bands=())), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == SPEC_INCOMPLETE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_allowed_with_unknown_grade_is_spec_incomplete() -> None:
    """`allowed` 含 `bands` 中不存在的等级（V7）：改标准，不是改判定。"""
    got = evaluate(
        measurement(text="5.0"), spec(grade_criterion(allowed=("A", "ZZ"))), policy=policy()
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == SPEC_INCOMPLETE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_empty_allowed_is_spec_incomplete() -> None:
    """`allowed` 为空（V7）：空集合不是「什么等级都能过」。"""
    got = evaluate(measurement(text="5.0"), spec(grade_criterion(allowed=())), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == SPEC_INCOMPLETE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# CTQ 升级                                                                      #
# --------------------------------------------------------------------------- #


def test_ctq_fail_is_critical_ctq_not_major_deviation() -> None:
    got = evaluate(measurement(text="25.0"), spec(grade_criterion(), is_ctq=True), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.CRITICAL_CTQ
    assert got.severity is Severity.CRITICAL


def test_ctq_does_not_upgrade_a_pass() -> None:
    """CTQ 只升级 `FAIL`（§6 归属表）；PASS 仍为 `OK` / `INFO`。"""
    got = evaluate(measurement(text="5.0"), spec(grade_criterion(), is_ctq=True), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# 非点区间（限定符 / 不确定度展开）                                              #
# --------------------------------------------------------------------------- #


def test_qualifier_expanded_interval_straddling_bands_is_indeterminate() -> None:
    """`≥10` 展开为 `[10,+∞)`：同时压住 A/B/C ⇒ 测量不确定 ⇒ INDETERMINATE。"""
    got = evaluate(
        measurement(text="10.0", qualifier=Qualifier.GE),
        spec(grade_criterion()),
        policy=policy(),
    )

    assert got.status.value == "indeterminate"
    assert got.reason_code == GRADE_BAND_AMBIGUOUS
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_uncertainty_expanded_interval_straddling_bands_is_indeterminate() -> None:
    """点值 `10 ± 1` ⇒ `[9,11]`：跨过 `10` 这条分界 ⇒ INDETERMINATE。"""
    got = evaluate(
        measurement(text="10.0", uncertainty="1.0"), spec(grade_criterion()), policy=policy()
    )

    assert got.status.value == "indeterminate"
    assert got.reason_code == GRADE_BAND_AMBIGUOUS
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_uncertainty_expanded_interval_inside_a_single_band_is_pass() -> None:
    """非点区间本身不破坏定级：`5 ± 1` ⇒ `[4,6]` 仍只压住 A ⇒ PASS。"""
    got = evaluate(
        measurement(text="5.0", uncertainty="1.0"), spec(grade_criterion()), policy=policy()
    )

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# 标准来源 与 边界扫描                                                           #
# --------------------------------------------------------------------------- #


def test_internal_standard_uses_its_own_violation_code() -> None:
    """同为超差，`standard_kind=INTERNAL` 必须给出**不同的** reason_code（§4.8）。"""
    got = evaluate(
        measurement(text="25.0"),
        spec(grade_criterion(), standard=StandardKind.INTERNAL),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == INTERNAL_LIMIT_VIOLATED
    assert got.severity is Severity.MAJOR


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("-0.5", "fail"),
        ("0.0", "pass"),
        ("5.0", "pass"),
        ("9.9", "pass"),
        ("10.0", "indeterminate"),
        ("15.0", "pass"),
        ("25.0", "fail"),
        ("30.5", "fail"),
    ],
)
def test_boundary_table_sweep(text: str, expected: str) -> None:
    got = evaluate(measurement(text=text), spec(grade_criterion()), policy=policy())

    assert got.status.value == expected
