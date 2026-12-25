"""`§4.5.2` 条件结构合法性矩阵 **V1–V9**（fail-closed）—— 全部 fixture 为**合成**，
未接任何真实标准值（§15-1 第 1 项：真实阈值至今未提供，故本文件在文件头即声明 synthetic）。

本文件与 `tests/unit/test_judgment_range.py` / `test_judgment_grade.py` 同属 `test_judgment_*.py`
系列，沿用同一套写法（工厂集中在文件顶部、每条用例一个明确语义、断言打
`status / reason_code / exception_type / severity` 四项、行宽 100）。

覆盖口径（`docs/reports/M4-a1-WorkBuddy实施范围.md` §12.2 的 `test_judgment_criterion.py` 一行）：

* **V1–V9 逐条**：命中任一条 ⇒ `NOT_JUDGED / SPEC_INCOMPLETE`。**不**抛异常、**也**不退化成
  「空集 ⇒ FAIL」——「标准不完整」与「实测不合格」是两种事实，共用出口会把前者算成后者。
  `reason` 文本必须**点名**要改的那一列（改标准的人不看 code，看人话）。
* **F5 的核心区分**：「**标准** band 重叠」⇒ `SPEC_INCOMPLETE`（**标准坏了，要改标准**）与
  「**实测**区间跨多个 grade band」⇒ `INDETERMINATE / GRADE_BAND_AMBIGUOUS`
  （**测量不确定，要人工确认**）**不得同判**。见 `test_f5_*` / `test_v6_*` 的成对对照。
* §4.5.1 的负偏差 fail-closed，外加一条**反向守卫**：负偏差**不得**取绝对值后继续算出结论。
* §7.2 的 `SpecNotFoundError` raise 契约，以及 `SPEC_MISSING` 只作**异常属性**、不是
  `Judgment.reason_code` 的定位。

约定（与同系列其他文件一致）：

* 所有标准值 / 检测值都是**合成数字或合成文本**（编号、代号一律 `syn-*` / `SYNTHETIC`），
  不出现任何真实业务阈值与真实业务字段名（§15-1、§12.1、§12.1.1 的 R3）。
* 一切数值用 `Decimal` 且显式 `Decimal("...")` 构造，禁 float。
* 判定一律经 `engine.evaluate` / `engine.evaluate_or_raise` 走完整前置链。
"""

import inspect
from decimal import Decimal

import pytest

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment.engine import evaluate, evaluate_or_raise, validate_criterion
from src.domain.judgment.types import (
    GRADE_BAND_AMBIGUOUS,
    SPEC_INCOMPLETE,
    SPEC_MISSING,
    BilateralTolerance,
    BooleanCriterion,
    CompareTarget,
    Criterion,
    EnumCriterion,
    ExceptionType,
    FormulaCriterion,
    GradeBand,
    GradeCriterion,
    Interval,
    Judgment,
    JudgmentPolicy,
    Measurement,
    RangeCriterion,
    RuleStatus,
    Severity,
    SpecItem,
    SpecNotFoundError,
    StandardKind,
    UnilateralLower,
    UnilateralUpper,
)

#: 「未提供数值」哨兵。`value=None` 表示「原文在但解析不出数」，两者都要归 `RESULT_MISSING`。
_UNSET = object()


# --------------------------------------------------------------------------- #
# fixture 工厂（合成；字段名通用，不绑定任何真实检测项）                          #
# --------------------------------------------------------------------------- #


def policy(*, ratio: str = "0.20", precision: int = 28) -> JudgmentPolicy:
    """判定策略快照。单位表 / 维度表**由本用例显式注入**，domain 不内置换算表（§8）。

    本文件绝大多数用例在前置链**第 3 步（V1–V9）**就被拦下，压根走不到单位换算；
    `ratio` / `precision` 只作占位，留着是为了同一套工厂在需要时也能造出能走到终局的形态。
    """
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal(ratio),
        formula_precision=precision,
        unit_table={"mm": Decimal("1"), "cm": Decimal("10")},
        unit_dimensions={"mm": "L", "cm": "L"},
    )


def measurement(
    *,
    text: str = "25.0",
    value: object = _UNSET,
    qualifier: Qualifier = Qualifier.NONE,
    uncertainty: str | None = None,
    unit: str = "mm",
    variables: dict[str, Decimal] | None = None,
    numeric: bool = True,
) -> Measurement:
    """合成实测输入。默认形态是**点区间**（`qualifier=NONE` 且无不确定度）。

    `variables` 是 `FORMULA` 变量环境（§9.4，唯一入口）：`FORMULA` 在第 1 步只查
    `Measurement.variables` 非空，故 V8 用例必须给得出变量，否则会先被 `RESULT_MISSING`
    截胡，看不出 V8 是否真的生效。

    `numeric=False` 供**文本类**（`ENUM` / `BOOLEAN`）用：它们的比较对象只有 `raw_text`，
    不消费数值对象。这里刻意**不**执行 `Decimal(text)` —— 合成文本（如 `syn-token`）不是
    可解析数字，硬解析会让用例在 setup 阶段就抛 `decimal.InvalidOperation`，断言还没跑到
    就先变红，红的是工厂而不是被测规则。
    """
    if not numeric:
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
        variables={} if variables is None else variables,
    )


def spec(criterion: Criterion, *, standard: StandardKind = StandardKind.CUSTOMER) -> SpecItem:
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=standard,
        item_code="syn-code",
        item_name="SYNTHETIC criterion validity",
        unit="mm",
        is_ctq=False,
        compare_target=CompareTarget.MEASURED,
        criterion=criterion,
    )


def bilateral(nominal: str, upper: str, lower: str) -> BilateralTolerance:
    """双边公差。三项都是**幅值**（§4.5.1），负数即非法。"""
    return BilateralTolerance(
        nominal=Decimal(nominal), upper_deviation=Decimal(upper), lower_deviation=Decimal(lower)
    )


def closed_range(low: str, high: str) -> RangeCriterion:
    """`20~30` 形态：两端**闭合**（业务规则 §4，无比较符号的区间包含两端）。"""
    return RangeCriterion(low=Decimal(low), low_closed=True, high=Decimal(high), high_closed=True)


def enum_criterion(*allowed: str) -> EnumCriterion:
    return EnumCriterion(allowed=tuple(allowed))


def boolean_criterion(
    *,
    true_tokens: tuple[str, ...] = ("yes",),
    false_tokens: tuple[str, ...] = ("no",),
    expected: bool = True,
) -> BooleanCriterion:
    return BooleanCriterion(true_tokens=true_tokens, false_tokens=false_tokens, expected=expected)


def formula_criterion(
    expression: str, variables: tuple[str, ...], allowed: Interval | None = None
) -> FormulaCriterion:
    return FormulaCriterion(
        expression=expression,
        variables=variables,
        allowed=Interval() if allowed is None else allowed,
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

    相邻带共享端点（`10` / `20`）是**合法分界**；判「跨带」的是测值恰好落在分界上，
    那是**测量侧**的事，与这里的**标准侧** V6 无关。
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
    return GradeCriterion(bands=grade_bands() if bands is None else bands, allowed=tuple(allowed))


def assert_spec_incomplete(got: Judgment) -> None:
    """`NOT_JUDGED / SPEC_INCOMPLETE` 的四项断言兜底（§6 归属表 ⇒ `exception_type=None`）。

    抽成函数是为了让 V1–V9 的每条用例都只写一遍「四项」，把篇幅留给**为什么这样判**。
    """
    assert got.status is RuleStatus.NOT_JUDGED
    assert got.reason_code == SPEC_INCOMPLETE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# §4.5.1 / V1：负偏差是**幅值**不是有符号量（F4）                                #
# --------------------------------------------------------------------------- #


def test_v1_negative_upper_deviation_is_not_judged_and_names_the_field() -> None:
    """`upper_deviation < 0` ⇒ 标准自身矛盾，必须 **fail-closed**（§4.5.1）。"""
    got = evaluate(
        measurement(text="100.0"), spec(bilateral("100", "-0.2", "0.3")), policy=policy()
    )

    assert_spec_incomplete(got)
    # reason 必须点名是**哪个**字段为负：改标准的人只看这一句
    assert "upper_deviation" in got.reason
    assert "为负" in got.reason


def test_v1_negative_lower_deviation_is_not_judged_and_names_the_field() -> None:
    """`lower_deviation < 0` 与上一条同判。**不得**取绝对值继续算。"""
    got = evaluate(
        measurement(text="100.0"), spec(bilateral("100", "0.2", "-0.3")), policy=policy()
    )

    assert_spec_incomplete(got)
    assert "lower_deviation" in got.reason
    assert "为负" in got.reason


def test_v1_negative_deviation_is_never_abs_reshaped_into_a_verdict() -> None:
    """**反向守卫（§4.5.1）**：负偏差一旦被当成幅值继续解算，结论就会变。

    对照算术：`nominal=100`、`upper=-0.2`、`lower=0.3`。
    * 正确（fail-closed）：拦下，无结论；
    * 若取绝对值：允许区间变成 `[99.7, 100.2]`，读数 `100.0` 会**落进去 ⇒ PASS**；
    * 若按 signed-deviation 反解（`usl = nominal - upper`）：允许区间变成 `[100.2, 99.7]`，
      读数 `100.0` 会**落在外面 ⇒ FAIL**。

    两种退化都会产出「看似确定的结论」，本用例盯死的就是这个出口：**不许有结论**。
    """
    got = evaluate(
        measurement(text="100.0"), spec(bilateral("100", "-0.2", "0.3")), policy=policy()
    )

    assert got.status is not RuleStatus.PASS
    assert got.status is not RuleStatus.FAIL
    assert got.status is RuleStatus.NOT_JUDGED
    assert got.reason_code == SPEC_INCOMPLETE


def test_v1_zero_deviation_is_valid_and_does_not_trip_v1() -> None:
    """正反向守卫的另一端：`0.0` 不是负数，`100.0` 落在 `[100,100]` 上 ⇒ PASS。

    若把「`< 0`」误写成「`<= 0`」（§12.3 M14 的近亲变异），本用例立刻变红。
    """
    assert validate_criterion(bilateral("100", "0", "0")) is None
    got = evaluate(measurement(text="100.0"), spec(bilateral("100", "0", "0")), policy=policy())

    assert got.status is RuleStatus.PASS
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# V1-b：公差三要素缺失（照 `engine.validate_criterion` 已实现的行为）            #
# --------------------------------------------------------------------------- #


def test_v1b_missing_upper_deviation_is_spec_incomplete() -> None:
    """`upper_deviation=None` 不是「0」：缺要素 ⇒ 公差带解算不出 ⇒ `SPEC_INCOMPLETE`。

    这里**不**走「拿 `None` 当 0 继续算」：那样 `allowed_interval` 返 `None`、下游比较
    随即抛 `TypeError`——纯函数逃逸异常同样违反 fail-closed，故必须**在比较之前**拦下。
    """
    criterion = BilateralTolerance(
        nominal=Decimal("100"), upper_deviation=None, lower_deviation=Decimal("0.3")
    )
    got = evaluate(measurement(text="100.0"), spec(criterion), policy=policy())

    assert_spec_incomplete(got)
    assert "缺失" in got.reason
    assert "upper_deviation" in got.reason


def test_v1b_missing_all_three_elements_is_still_spec_incomplete() -> None:
    """三项全缺：V1-b 要把**所有**缺失字段列出来，而不是只报第一个。"""
    criterion = BilateralTolerance(nominal=None, upper_deviation=None, lower_deviation=None)
    got = evaluate(measurement(text="100.0"), spec(criterion), policy=policy())

    assert_spec_incomplete(got)
    assert "缺失" in got.reason
    for field in ("nominal", "upper_deviation", "lower_deviation"):
        assert field in got.reason


def test_v1b_missing_is_reported_before_non_finite() -> None:
    """短路顺序：`missing` 先于 `is_finite`。

    `nominal=None` 与 `upper_deviation=NaN` 同时存在时报「缺失」而不是「非有限」——
    「要素没填」比「填了个不是数的数」更根本。本用例把**已实现**的顺序钉死。
    """
    criterion = BilateralTolerance(
        nominal=None, upper_deviation=Decimal("NaN"), lower_deviation=Decimal("0.3")
    )

    assert validate_criterion(criterion) is not None
    defect = validate_criterion(criterion)
    assert defect is not None and "缺失" in defect
    got = evaluate(measurement(text="100.0"), spec(criterion), policy=policy())

    assert_spec_incomplete(got)


# --------------------------------------------------------------------------- #
# V2：任一 Decimal 非有限（NaN / Infinity）                                     #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "criterion",
    [
        BilateralTolerance(
            nominal=Decimal("NaN"), upper_deviation=Decimal("0.2"), lower_deviation=Decimal("0.2")
        ),
        BilateralTolerance(
            nominal=Decimal("100"),
            upper_deviation=Decimal("NaN"),
            lower_deviation=Decimal("0.2"),
        ),
        BilateralTolerance(
            nominal=Decimal("100"),
            upper_deviation=Decimal("0.2"),
            lower_deviation=Decimal("NaN"),
        ),
        BilateralTolerance(
            nominal=Decimal("Infinity"),
            upper_deviation=Decimal("0.2"),
            lower_deviation=Decimal("0.2"),
        ),
        UnilateralUpper(usl=Decimal("NaN")),
        UnilateralLower(lsl=Decimal("-Infinity")),
        RangeCriterion(low=Decimal("NaN"), low_closed=True, high=Decimal("30"), high_closed=True),
        RangeCriterion(
            low=Decimal("0"), low_closed=True, high=Decimal("Infinity"), high_closed=True
        ),
    ],
)
def test_v2_non_finite_spec_elements_are_spec_incomplete(criterion: Criterion) -> None:
    """§4.5.2 V2 明列的取值面：`nominal` / 两个偏差 / `usl` / `lsl` / `low` / `high`。

    非有限值一旦漏到比较里，`<` / `>` 全部返回 `False`，比较 silently 退化成恒假——
    属于「不报错但结论错」，所以必须在比较**之前**拦（§7 第 3 步）。
    """
    got = evaluate(measurement(text="25.0"), spec(criterion), policy=policy())

    assert_spec_incomplete(got)
    assert "非有限" in got.reason


def test_v2_non_finite_grade_band_low_is_spec_incomplete() -> None:
    """V2 明列 **grade band 边界**：带下界为 NaN ⇒ 标准结构非法。

    判别性要点（否则这条用例是假的）：`allowed` 必须**只写 `("A",)`**。若沿用默认
    `("A","B")` 而 `bands` 只有一条 `A`，V7 会抢在 V2 前面命中「`allowed` 含不存在的 B」
    ⇒ 不论 V2 有没有生效，拿到的都是 `NOT_JUDGED / SPEC_INCOMPLETE`，用例永远绿。
    所以还断言 `reason` 里有 `GradeBand.A.low` 与 `非有限`，把「是哪个规则拦的」钉住：
    换个规则拦下、`reason_code` 仍是同一个，这条照样分得出来。

    未打 V2 补丁时的**完整因果**（两个形状不同，故拆成两条）：`validate_criterion` 直接放行
    （返回 `None`），`NaN` 才一路走到 `qualifier._lower_span` 的 `a.low > b.low`，
    抛 `decimal.InvalidOperation` ——纯函数把异常丢给调用方，比「静默判错」更糟。
    但本用例的**捕获点是上面那一行 `assert validate_criterion(...) is not None`**（早于
    `evaluate`），所以剥掉补丁时看到的是 `assert None is not None`，**不是**
    `InvalidOperation`；那句逃逸形态只有在**直接调 `evaluate`** 时才复现得到。
    """
    bands = (band("A", Decimal("NaN"), high=Decimal("10")),)
    criterion = grade_criterion(bands=bands, allowed=("A",))

    assert validate_criterion(criterion) is not None
    got = evaluate(measurement(text="5.0"), spec(criterion), policy=policy())

    assert_spec_incomplete(got)
    assert "GradeBand.A.low" in got.reason
    assert "非有限" in got.reason


def test_v2_non_finite_grade_band_high_is_spec_incomplete() -> None:
    """V2 的另一形状：带上界为 `Infinity` ⇒ 标准结构非法（**不是**「无界」）。

    这一路是**静默错判**：区间代数不抛异常，`evaluate` 会一路走到 `PASS`，
    把「标准填了个非有限的界」判成「实测合格」——正是 §4.5.1 要 fail-closed 的形态。
    与上一用例同理，捕获点同样在 `assert validate_criterion(...) is not None` 那一行；
    剥掉补丁时先红在这儿，`PASS` 那条路径在 `evaluate` 内部，本用例走不到。
    """
    bands = (band("A", Decimal("0"), high=Decimal("Infinity")),)
    criterion = grade_criterion(bands=bands, allowed=("A",))

    assert validate_criterion(criterion) is not None
    got = evaluate(measurement(text="5.0"), spec(criterion), policy=policy())

    assert_spec_incomplete(got)
    assert "GradeBand.A.high" in got.reason
    assert "非有限" in got.reason


def test_v2_unbounded_side_is_none_and_stays_valid() -> None:
    """反例守卫：端点为 `None` 表示该侧**无界**（§4.5.2），不是非有限，不许拦。

    与上面两条成对：V2 只拦「**填了**一个非有限的值」，`None` 仍是合法的无界写法——
    否则无界带会被一并判非法，V2 就变成过度拦截了。
    """
    bands = (band("A", None, high=Decimal("10")), band("B", Decimal("10"), high=None))

    assert validate_criterion(grade_criterion(bands=bands, allowed=("A", "B"))) is None


def test_v2_non_finite_measurement_value_is_not_the_same_step() -> None:
    """边界说明：V2 管的是**标准**侧。实测值不可解析走第 1 步（`result_missing`），
    与本用例不同出口；这里钉死两者不共用 `SPEC_INCOMPLETE`，免得把 V2 的位置记错。
    """
    got = evaluate(
        measurement(text="", value=None), spec(closed_range("20", "30")), policy=policy()
    )

    assert got.status is RuleStatus.NOT_JUDGED
    assert got.reason_code == "result_missing"
    assert got.exception_type is ExceptionType.MISSING
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# V3：RangeCriterion.low > high（low == high 合法）                             #
# --------------------------------------------------------------------------- #


def test_v3_low_greater_than_high_is_spec_incomplete_not_empty_fail() -> None:
    """`low > high` 是**空集区间**，但那是**标准写反了**，不是「实测不合格」。"""
    got = evaluate(measurement(text="25.0"), spec(closed_range("30", "20")), policy=policy())

    assert_spec_incomplete(got)
    assert "V3" in got.reason


def test_v3_equal_low_and_high_is_valid_and_degenerates_to_a_point() -> None:
    """`low == high` **合法**（§4.5.2 V3 注，退化为点区间），`validate_criterion` 不许报错。"""
    assert validate_criterion(closed_range("25", "25")) is None
    got = evaluate(measurement(text="25.0"), spec(closed_range("25", "25")), policy=policy())

    assert got.status is RuleStatus.PASS
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# V4：EnumCriterion.allowed 为空                                                #
# --------------------------------------------------------------------------- #


def test_v4_empty_allowed_is_spec_incomplete_not_fail() -> None:
    """空允许集合 ⇒ 任何值都不满足，但这是**标准没写**，不是「测出来的不合格」。"""
    got = evaluate(
        measurement(text="syn-token", numeric=False), spec(enum_criterion()), policy=policy()
    )

    assert_spec_incomplete(got)
    assert "为空" in got.reason


def test_v4_non_empty_allowed_is_valid_not_spec_incomplete() -> None:
    """正控制：`allowed` 非空即合法；「命中 / 未命中」语义不归 V4 管。"""
    assert validate_criterion(enum_criterion("syn-a", "syn-b")) is None


# --------------------------------------------------------------------------- #
# V5：BooleanCriterion 的 true/false token **归一化后**相交                      #
# --------------------------------------------------------------------------- #


def test_v5_intersecting_tokens_after_casefold_is_spec_incomplete() -> None:
    """大小写折叠后相交（`yes` ≡ `YES`）⇒ 该布尔标准自相矛盾，无法判定。

    `evaluate_boolean` 先认 true 再认 false，两个 token 都认 ⇒ 同一文本得两种结论。
    """
    criterion = boolean_criterion(true_tokens=("yes",), false_tokens=("YES",))

    assert validate_criterion(criterion) is not None
    got = evaluate(measurement(text="yes", numeric=False), spec(criterion), policy=policy())

    assert_spec_incomplete(got)
    assert "归一化后相交" in got.reason


def test_v5_intersecting_tokens_after_normalization_is_spec_incomplete() -> None:
    """归一化为「NFKC → strip → casefold」三步（§9.5），全角也躲不掉：`ＹＥＳ` ⇒ `yes`。"""
    criterion = boolean_criterion(true_tokens=("yes",), false_tokens=("ＹＥＳ",))
    got = evaluate(measurement(text="yes", numeric=False), spec(criterion), policy=policy())

    assert_spec_incomplete(got)


def test_v5_disjoint_tokens_are_valid_not_spec_incomplete() -> None:
    """正控制：`true` / `false` 互斥 ⇒ 合法，V5 不误伤。"""
    assert validate_criterion(boolean_criterion()) is None


# --------------------------------------------------------------------------- #
# V6：GradeCriterion.bands 为空 / 带间重叠                                      #
# --------------------------------------------------------------------------- #


def test_v6_empty_bands_is_spec_incomplete_not_fail() -> None:
    """`bands` 为空（V6）= 标准没写等级带，不是「什么带都不合格」。"""
    got = evaluate(measurement(text="5.0"), spec(grade_criterion(bands=())), policy=policy())

    assert_spec_incomplete(got)


def test_v6_overlapping_bands_are_spec_incomplete_standard_side_defect() -> None:
    """**F5 对照之一（标准侧）**：`bands` 自身真重叠（A `[0,10]` 与 Z `[0,30]`）。

    同一个测值 `5.0` 同时落在两条带里 ⇒ **标准没写清分界**。处置是**改标准**，不是
    「人工确认一下」，所以 `status` 只能是 `NOT_JUDGED`。与
    `test_f5_measured_interval_straddling_bands_is_indeterminate_*` 必须**不同判**。
    """
    bands = (
        band("A", Decimal("0"), high=Decimal("10")),
        band("B", Decimal("10"), high=Decimal("20")),
        band("Z", Decimal("0"), high=Decimal("30")),
    )
    got = evaluate(measurement(text="5.0"), spec(grade_criterion(bands=bands)), policy=policy())

    assert_spec_incomplete(got)
    assert "重叠" in got.reason


def test_v6_adjacent_bands_sharing_an_endpoint_are_not_overlapping() -> None:
    """共享端点是**分界**不是重叠：默认三带结构合法（V6 只对开区间判重叠）。"""
    assert validate_criterion(grade_criterion()) is None
    got = evaluate(measurement(text="5.0"), spec(grade_criterion()), policy=policy())

    assert got.status is RuleStatus.PASS
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# V7：GradeCriterion.allowed 为空 / 含 bands 中不存在的等级                      #
# --------------------------------------------------------------------------- #


def test_v7_empty_allowed_is_spec_incomplete() -> None:
    """`allowed` 为空（V7）：空集合不是「什么等级都能过」。"""
    got = evaluate(measurement(text="5.0"), spec(grade_criterion(allowed=())), policy=policy())

    assert_spec_incomplete(got)


def test_v7_allowed_with_unknown_grade_is_spec_incomplete() -> None:
    """`allowed` 含 `bands` 里没有的等级（V7）：改标准，不是改判定。"""
    got = evaluate(
        measurement(text="5.0"), spec(grade_criterion(allowed=("A", "ZZ"))), policy=policy()
    )

    assert_spec_incomplete(got)
    assert "ZZ" in got.reason


def test_v7_allowed_subset_of_bands_is_valid() -> None:
    """正控制：`allowed ⊆ grades(bands)` 即合法，V7 不误伤。"""
    assert validate_criterion(grade_criterion(allowed=("C",))) is None


# --------------------------------------------------------------------------- #
# V8：FormulaCriterion.expression / variables 为空                             #
# --------------------------------------------------------------------------- #


def test_v8_empty_expression_is_spec_incomplete() -> None:
    """`expression` 为空（V8）：声明了「要判」却没写算式，第 4 步之前就该拦。

    用例必须带 `variables`：第 1 步对 `FORMULA` 只查变量环境非空，缺了它会被
    `RESULT_MISSING` 截胡，就看不见 V8 是否真的生效。
    """
    criterion = formula_criterion("", ("syn-a",))
    measurement_input = measurement(text="1.0", variables={"syn-a": Decimal("5")})

    assert validate_criterion(criterion) is not None
    got = evaluate(measurement_input, spec(criterion), policy=policy())

    assert_spec_incomplete(got)
    assert "expression" in got.reason


def test_v8_empty_variables_is_spec_incomplete() -> None:
    """`variables` 为空（V8）：写了算式却没说它要什么变量，等于没声明输入面。"""
    criterion = formula_criterion("syn-a + syn-b", ())
    measurement_input = measurement(text="1.0", variables={"syn-a": Decimal("5")})

    assert validate_criterion(criterion) is not None
    got = evaluate(measurement_input, spec(criterion), policy=policy())

    assert_spec_incomplete(got)
    assert "variables" in got.reason


def test_v8_declared_expression_and_variables_are_valid() -> None:
    """正控制：算式与变量声明都在 ⇒ V8 放行；后面才是表达式**语法**
    （`FORMULA_INVALID_EXPRESSION`，§4.5.2 注，不归 V8）。"""
    criterion = formula_criterion("syn-a + syn-b", ("syn-a", "syn-b"))

    assert validate_criterion(criterion) is None


# --------------------------------------------------------------------------- #
# V9：单侧公差缺 usl / lsl                                                      #
# --------------------------------------------------------------------------- #


def test_v9_missing_usl_is_spec_incomplete_not_unbounded() -> None:
    """`UnilateralUpper.usl=None`（V9）是**标准没填**，不是「没有上限」。"""
    got = evaluate(measurement(text="25.0"), spec(UnilateralUpper(usl=None)), policy=policy())

    assert_spec_incomplete(got)
    assert "usl" in got.reason


def test_v9_missing_lsl_is_spec_incomplete_not_unbounded() -> None:
    """`UnilateralLower.lsl=None`（V9）同上。"""
    got = evaluate(measurement(text="25.0"), spec(UnilateralLower(lsl=None)), policy=policy())

    assert_spec_incomplete(got)
    assert "lsl" in got.reason


def test_v9_zero_limit_is_valid_not_missing() -> None:
    """正控制：`usl=Decimal("0")` 是**填了 0**，与 `None` 是两回事（V9 只拦 `None`）。"""
    assert validate_criterion(UnilateralUpper(usl=Decimal("0"))) is None


# --------------------------------------------------------------------------- #
# F5 核心区分：标准侧 vs 测量侧，二者不得同判                                    #
# --------------------------------------------------------------------------- #


def test_f5_measured_interval_straddling_bands_is_indeterminate_not_spec_incomplete() -> None:
    """**F5 对照之二（测量侧）**：`10.0 ± 1` 展开出的实测区间 `[9,11]` 跨 A/B 两带。

    两带本身**完全合法**（共享端点 `10` 是分界，V6 不响）。结论 `INDETERMINATE /
    GRADE_BAND_AMBIGUOUS` —— **测不准，要人工确认**，标准一个字都不用改。与
    `test_v6_overlapping_bands_are_spec_incomplete_standard_side_defect` 对照：
    那个要改标准，这个要人工复核，**不许同判**。
    """
    got = evaluate(
        measurement(text="10.0", uncertainty="1.0"), spec(grade_criterion()), policy=policy()
    )

    assert got.status is RuleStatus.INDETERMINATE
    assert got.reason_code == GRADE_BAND_AMBIGUOUS
    assert got.exception_type is None  # INDETERMINATE 无异常分类（§6 归属表）
    assert got.severity is Severity.INFO


def test_f5_spec_side_overlap_and_measurement_side_straddle_never_share_a_verdict() -> None:
    """「不得同判」的**直接证明**：同一条测值路径上，两种成因必须落到两个不同 `status`。

    两个用例各取自己那一侧的成因，再断言 `status` 不相等——只要实现把 V6 与跨带折成
    一个出口（§12.3 M16），这一条立即变红。
    """
    overlapping_bands = (
        band("A", Decimal("0"), high=Decimal("10")),
        band("Z", Decimal("0"), high=Decimal("30")),
    )
    spec_side = evaluate(
        measurement(text="5.0"), spec(grade_criterion(bands=overlapping_bands)), policy=policy()
    )
    measurement_side = evaluate(
        measurement(text="10.0", uncertainty="1.0"), spec(grade_criterion()), policy=policy()
    )

    assert spec_side.reason_code == SPEC_INCOMPLETE
    assert measurement_side.reason_code == GRADE_BAND_AMBIGUOUS
    assert spec_side.status is not measurement_side.status
    assert spec_side.status is RuleStatus.NOT_JUDGED
    assert measurement_side.status is RuleStatus.INDETERMINATE
    # INDETERMINATE 与「其余 NOT_JUDGED」都用 `exception_type=None`，故只能靠 status 分
    assert spec_side.exception_type is None
    assert measurement_side.exception_type is None


# --------------------------------------------------------------------------- #
# §7.2：缺标准必须 raise SpecNotFoundError（F10）                               #
# --------------------------------------------------------------------------- #


def test_zero_matching_specs_raise_spec_not_found() -> None:
    """0 条命中 ⇒ **阻断**，不产出 `Judgment`（§7.2 第一行）。"""
    with pytest.raises(SpecNotFoundError):
        evaluate_or_raise(
            measurement(text="25.0"),
            [spec(closed_range("20", "30"))],
            item_code="syn-absent",
            standard_kind=StandardKind.CUSTOMER,
            policy=policy(),
        )


def test_multiple_matching_specs_also_raise_instead_of_picking_the_first() -> None:
    """> 1 条命中 ⇒ 同样 raise：同一 (检测项, 标准来源) 多条 `SpecItem` 是数据损坏，
    不能「取第一条」蒙过去（§7.2 第二行）。"""
    with pytest.raises(SpecNotFoundError):
        evaluate_or_raise(
            measurement(text="25.0"),
            [spec(closed_range("20", "30")), spec(closed_range("21", "31"))],
            item_code="syn-code",
            standard_kind=StandardKind.CUSTOMER,
            policy=policy(),
        )


def test_single_matching_spec_is_evaluated_not_raised() -> None:
    """唯一的正常路径：唯一命中 ⇒ 交给 `evaluate`（§7.2 第三行）。"""
    got = evaluate_or_raise(
        measurement(text="25.0"),
        [spec(closed_range("20", "30"))],
        item_code="syn-code",
        standard_kind=StandardKind.CUSTOMER,
        policy=policy(),
    )

    assert got.status is RuleStatus.PASS
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_spec_present_but_incomplete_returns_not_judged_and_does_not_raise() -> None:
    """**互斥路径**：`SpecItem` 存在但内容不完整 ⇒ 正常返回 `NOT_JUDGED / SPEC_INCOMPLETE`。

    与「缺标准」是**两件事**：一个是「没有标准」（raise），一个是「标准不全」（返回值）。
    两条路径写在**同一个** `evaluate_or_raise` 里，正是为了让这条互斥关系可测。
    """
    got = evaluate_or_raise(
        measurement(text="25.0"),
        [spec(closed_range("30", "20"))],  # low > high ⇒ V3：标准存在但不完整
        item_code="syn-code",
        standard_kind=StandardKind.CUSTOMER,
        policy=policy(),
    )

    assert_spec_incomplete(got)


def test_spec_not_found_carries_spec_missing_as_an_exception_attribute() -> None:
    """`SPEC_MISSING` 是**异常的属性**，不是 `Judgment.reason_code` 的取值（§7.2 末段）。

    两者不再共用一列，避免「同一个 code 既表示阻断又表示结论」的二义；本用例把这条定位
    钉死：异常上**在**、判定结论里**不在**。
    """
    with pytest.raises(SpecNotFoundError) as excinfo:
        evaluate_or_raise(
            measurement(text="25.0"),
            [],
            item_code="syn-absent",
            standard_kind=StandardKind.INTERNAL,
            policy=policy(),
        )

    assert excinfo.value.reason_code == SPEC_MISSING
    assert excinfo.value.item_code == "syn-absent"
    assert excinfo.value.standard_kind is StandardKind.INTERNAL
    assert excinfo.value.spec_version is None
    # 定位的另一半：`SPEC_MISSING` 不是任何 `Judgment.reason_code`
    got = evaluate(measurement(text="25.0"), spec(closed_range("20", "30")), policy=policy())
    assert got.status is RuleStatus.PASS
    assert got.reason_code != SPEC_MISSING


def test_evaluate_itself_has_no_standard_lookup_parameter() -> None:
    """§7.2：`evaluate` **不**处理缺标准（那是 raise 路径），故它没有「标准清单」入参。

    签名只收一个**已经选中**的 `spec`；「有没有标准」与「选哪个版本」是先后两步收敛，
    不合并成一次。本用例断言的是参数名与 `policy` 的 keyword-only（§7.1 D-4）。
    """
    params = inspect.signature(evaluate).parameters
    assert list(params) == ["measurement", "spec", "policy"]
    assert params["policy"].kind is inspect.Parameter.KEYWORD_ONLY
    assert "specs" not in params


def test_evaluate_never_emits_spec_missing_as_a_verdict() -> None:
    """`SPEC_MISSING` 不出现在判定结论列上：它只能伴随 raise 出现。"""
    got = evaluate(measurement(text="25.0"), spec(bilateral("100", "-0.2", "0.3")), policy=policy())

    assert_spec_incomplete(got)
    assert got.reason_code != SPEC_MISSING
