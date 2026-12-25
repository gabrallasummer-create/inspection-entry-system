"""M4-a1 第二轮独立返修（rw-r2）：**D-D**（空集区间没被拦）常驻回归用例。

**D-D**：`engine._validate_criterion_impl` 的 V3 只拦 `low > high`，把 `low == high`
但**并非两端都闭**的区间（数学空集 ∅）当成合法标准放过去。于是「标准写坏了」被报成
「实测不合格」：

    FORMULA 的 `allowed = Interval(low=1, low_closed=False, high=1, high_closed=True)`
    —— 即 `(1, 1]`，数学上是**空集** —— 配读数 `x = 0.5`，旧实现给出
    `FAIL / customer_limit_violated / 实测区间 [0.5, 0.5] 与允许集合 [(1, 1] 完全不相交`。
    一个空集允许集合对**任何**实测区间都不相交，所以这个出口必然把每一个读数都判 FAIL：
    它报的不是「这次测量不合格」，而是「这份标准的允许集合里一个数都没有」。

正确行为：`low == high` 且**至少一侧开** ⇒ 标准结构非法（V3）⇒
`NOT_JUDGED / SPEC_INCOMPLETE`。而 `low == high` 且**两端都闭**（`[1, 1]`，一个合法的点
区间）**必须继续允许** —— 已有用例钉住了它的正常判定语义，V3 的单点逻辑不能动。

`RangeCriterion` 与 `FormulaCriterion.allowed` 是同一处漏洞的两个出口：复核方点名的是
FORMULA，但 `RangeCriterion` 走的是同一段 V3 代码、同一个空集语义，**必须一起补**，
否则绕开 FORMULA 换一个 RANGE 就能复现。两条都覆盖在下面。

断言约定（与 `test_judgment_rework_p1.py` 同系列一致）：

* 枚举一律用 `is` 比较枚举**对象**，不比字符串；
* 四个端点开闭组合全部跑一遍，不接受「抽查一个就算数」；
* `[1, 1]` 那一格断言的是**没有被 V3 拦掉**（合法判定），不是断言某个具体结论 ——
  规定只要求「不被 V3 拦」，具体结论由 evaluator 按其语义给出（本文件 fixture 下为 `PASS`）。
"""

from decimal import Decimal

import pytest

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment.engine import evaluate, validate_criterion
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    GRADE_BAND_AMBIGUOUS,
    SPEC_INCOMPLETE,
    CompareTarget,
    Criterion,
    FormulaCriterion,
    GradeBand,
    GradeCriterion,
    Interval,
    JudgmentPolicy,
    Measurement,
    RangeCriterion,
    RuleStatus,
    SpecItem,
    StandardKind,
)

#: 全文件共用的策略快照。
POLICY = JudgmentPolicy(
    minor_band_width_ratio=Decimal("0.20"),
    formula_precision=28,
    unit_table={"mm": Decimal("1"), "cm": Decimal("10")},
    unit_dimensions={"mm": "length", "cm": "length"},
)

#: 允许集合的**两端点相等**取值（空集 / 点区间的分水岭）。
ENDPOINT = Decimal("1")

#: 读数刻意取 `0.5`（≠ 端点）：只有它才能把「标准空集」与「实测真不合格」分开 ——
#: 若读数取 1，`(1, 1]` 与 `[1, 1]` 对旧实现都会给出 FAIL，两组结论一样，看不出漏洞。
READING = Decimal("0.5")

#: 四个端点开闭组合。`empty=True` 表示几何上是**空集**（low == high 且至少一侧开）；
#: `empty=False` 是两端都闭的合法点区间 `[1, 1]`。
#: 元组顺序刻意排成 (开, 开) / (开, 闭) / (闭, 开) / (闭, 闭)，最后一项是合法形态。
_ENDPOINT_COMBINATIONS: tuple[tuple[bool, bool, bool], ...] = (
    (False, False, True),
    (False, True, True),
    (True, False, True),
    (True, True, False),
)


def _ids(low_closed: bool, high_closed: bool, is_empty: bool) -> str:
    """参数化用例的可读 id：`低开/高闭-空集` 或 `低闭/高闭-点区间`。"""
    kind = "空集" if is_empty else "点区间"
    return f"低{'闭' if low_closed else '开'}/高{'闭' if high_closed else '开'}-{kind}"


def spec(criterion: Criterion, *, unit: str | None = "mm") -> SpecItem:
    """合成标准项；`unit=None` 用于跳过单位换算的用例（FORMULA 等）。"""
    return SpecItem(
        spec_item_id="s1",
        spec_version="v1",
        standard_kind=StandardKind.CUSTOMER,
        item_code="i1",
        item_name="长度",
        unit=unit,
        is_ctq=False,
        compare_target=CompareTarget.MEASURED,
        criterion=criterion,
    )


@pytest.mark.parametrize(
    ("low_closed", "high_closed", "is_empty"),
    _ENDPOINT_COMBINATIONS,
    ids=[_ids(low, high, empty) for low, high, empty in _ENDPOINT_COMBINATIONS],
)
def test_dd_1_formula_allowed_empty_interval_is_rejected(
    low_closed: bool, high_closed: bool, is_empty: bool
) -> None:
    """D-D（FORMULA 出口）：`allowed` 是空集时，必须报「标准不完整」而不是「实测不合格」。

    旧实现：V3 只查 `low > high`，`(1, 1]` 照常通过校验；`evaluate` 走到
    `classify(measured=[0.5, 0.5], allowed=(1, 1])` ⇒ `is_disjoint` 为真
    ⇒ `FAIL / customer_limit_violated`。这个出口对**任意**实测区间都不相交，
    必然把每个读数都判 FAIL —— 「标准里一个数都没有」被报成「这件产品不合格」。

    正确行为：空集集合是**标准结构非法**（V3），必须在产出结论之前拦下 ⇒
    `NOT_JUDGED / SPEC_INCOMPLETE`；两端都闭的 `[1, 1]`（合法点区间）不受影响。
    """
    criterion = FormulaCriterion(
        expression="x",
        variables=("x",),
        allowed=Interval(
            low=ENDPOINT, low_closed=low_closed, high=ENDPOINT, high_closed=high_closed
        ),
    )
    # 空集那一格用 `0.5`（≠ 端点，才能把「标准空集」与「实测真不合格」分开）；
    # 合法点区间那一格读数取 `1`（落在点上），否则两格都会是 FAIL，看不出区别。
    reading = READING if is_empty else ENDPOINT
    measurement = Measurement(field_name="f", raw_text=str(reading), variables={"x": reading})
    item = spec(criterion, unit=None)
    got = evaluate(measurement, item, policy=POLICY)

    if is_empty:
        assert got.status is RuleStatus.NOT_JUDGED
        assert got.reason_code == SPEC_INCOMPLETE
    else:
        # 端点相等且两端都闭 = 合法点区间，V3 不得拦；本 fixture 下 evaluator 给出 PASS。
        assert got.status is RuleStatus.PASS
        assert got.reason_code is None


@pytest.mark.parametrize(
    ("low_closed", "high_closed", "is_empty"),
    _ENDPOINT_COMBINATIONS,
    ids=[_ids(low, high, empty) for low, high, empty in _ENDPOINT_COMBINATIONS],
)
def test_dd_2_range_criterion_empty_interval_is_rejected(
    low_closed: bool, high_closed: bool, is_empty: bool
) -> None:
    """D-D（RANGE 出口）：`RangeCriterion` 走同一段 V3，空集必须与 FORMULA 同判。

    复核方点名的是 FORMULA，但 `RangeCriterion` 是完全同类的漏洞：它把空集允许集合
    交给 `evaluate_numeric`，后者对任何读数都判 `FAIL / customer_limit_violated`。
    只补 FORMULA 等于留了一个等价入口 —— 换一个判定类型就能复现同一条缺陷。

    正确行为：与 :func:`test_dd_1` 一致，空集 ⇒ `NOT_JUDGED / SPEC_INCOMPLETE`，
    两端都闭的 `[1, 1]` 仍是合法判定。
    """
    criterion = RangeCriterion(
        low=ENDPOINT, low_closed=low_closed, high=ENDPOINT, high_closed=high_closed
    )
    numeric = NumericValue(
        value=READING, unit="mm", raw_text=str(READING), qualifier=Qualifier.NONE
    )
    measurement = Measurement(field_name="f", raw_text=str(READING), numeric=numeric)
    got = evaluate(measurement, spec(criterion), policy=POLICY)

    if is_empty:
        assert got.status is RuleStatus.NOT_JUDGED
        assert got.reason_code == SPEC_INCOMPLETE
    else:
        # 合法点区间：`[1, 1]` 对 `0.5` 仍应给出**判定**（本 fixture 下 FAIL ——
        # 这才是对的：标准合法、读数确实落在外面；它必须区别于「标准空集」。
        # 这里不断言具体结论，只钉住它没被 V3 挪进 SPEC_INCOMPLETE。
        assert got.status is RuleStatus.FAIL
        assert got.reason_code == CUSTOMER_LIMIT_VIOLATED


@pytest.mark.parametrize(
    ("low_closed", "high_closed", "is_empty"),
    _ENDPOINT_COMBINATIONS,
    ids=[_ids(low, high, empty) for low, high, empty in _ENDPOINT_COMBINATIONS],
)
def test_dd_3_empty_interval_must_not_be_reported_as_customer_limit_violated(
    low_closed: bool, high_closed: bool, is_empty: bool
) -> None:
    """D-D 的**定性**守卫：空集允许集合**永远不得**落成 `customer_limit_violated`。

    这是四条用例里最硬的一条：`customer_limit_violated` 的语义是「实测超出客户极限」，
    前提是允许集合**非空**、实测真落在它外面。空集允许集合下报这个码，等于把
    「标准里一个数都没有」说成「产品超差」—— 前者的处置是改标准，后者的处置是判退。

    正确行为：空集（至少一侧开）⇒ `reason_code != CUSTOMER_LIMIT_VIOLATED`，
    实际出口是 `SPEC_INCOMPLETE`；两端都闭的 `[1, 1]` 不是空集，本条不适用（放行）。
    """
    if not is_empty:
        pytest.skip("两端都闭的 [1, 1] 是合法点区间，不是空集")

    criterion = RangeCriterion(
        low=ENDPOINT, low_closed=low_closed, high=ENDPOINT, high_closed=high_closed
    )
    numeric = NumericValue(
        value=READING, unit="mm", raw_text=str(READING), qualifier=Qualifier.NONE
    )
    measurement = Measurement(field_name="f", raw_text=str(READING), numeric=numeric)
    got = evaluate(measurement, spec(criterion), policy=POLICY)

    assert got.reason_code != CUSTOMER_LIMIT_VIOLATED


def test_dd_4_closed_point_interval_keeps_its_own_verdict_semantics() -> None:
    """D-D 的**对照组**：`[1, 1]` 修完之后必须**照常工作**，不能被 V3 一起吞掉。

    本轮最容易犯的错是把 V3 写成「`low >= high` 一律拦」—— 那会顺手删掉合法的退化为
    点区间的标准（`[1, 1]` 表示「就准 1 这一个数」），而这条语义既有用例钉着。

    正确行为：读数恰好 `1` ⇒ `PASS / reason_code=None`；读数 `0.5` ⇒ 仍然是一个
    判定结论（落在外面 ⇒ `FAIL / customer_limit_violated`），**不是** `SPEC_INCOMPLETE`。
    两条都走通，才能说明 V3 只拦空集、没改坏点区间。
    """
    criterion = RangeCriterion(low=Decimal("1"), high=Decimal("1"))
    at_endpoint = Measurement(
        field_name="f",
        raw_text="1",
        numeric=NumericValue(value=Decimal("1"), unit="mm", raw_text="1", qualifier=Qualifier.NONE),
    )
    got = evaluate(at_endpoint, spec(criterion), policy=POLICY)
    assert got.status is RuleStatus.PASS
    assert got.reason_code is None

    outside = Measurement(
        field_name="f",
        raw_text="0.5",
        numeric=NumericValue(value=READING, unit="mm", raw_text="0.5", qualifier=Qualifier.NONE),
    )
    got_outside = evaluate(outside, spec(criterion), policy=POLICY)
    assert got_outside.status is RuleStatus.FAIL
    assert got_outside.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got_outside.reason_code is not SPEC_INCOMPLETE


# --------------------------------------------------------------------------- #
# 第三轮（补充返修）：GradeBand 的结构校验                                       #
# --------------------------------------------------------------------------- #
#
# 第二轮把 FORMULA / RangeCriterion 的空集拦住了，但**等级带**走的是另一段代码
# （`_validate_criterion_impl` 的 GradeCriterion 分支只查 V2 非有限、V6 重叠、V7 允许等级），
# 于是同一个病在 GRADE 上留了一个出口：倒置带与等端点非双闭的空集带都能通过校验，
# 随后 `evaluate_grade` 把「没有任何读数能落进去」报成「本次测量落在全部带之外」⇒
# `FAIL / customer_limit_violated` —— 标准写坏了被记成实测不合格。


def _grade_measurement(reading: Decimal) -> Measurement:
    return Measurement(
        field_name="f",
        raw_text=str(reading),
        numeric=NumericValue(
            value=reading, unit="mm", raw_text=str(reading), qualifier=Qualifier.NONE
        ),
    )


def test_gb_1_inverted_band_is_spec_incomplete() -> None:
    """倒置等级带（`low > high`）必须被标准校验拦下。

    当前实现：`validate_criterion` 对 GradeBand 不查上下界顺序 ⇒ 返回 `None` ⇒
    `evaluate_grade` 找不到任何包含读数的带 ⇒ `FAIL / customer_limit_violated /
    实测区间 [5, 5] 落在全部 1 个等级带之外`。

    正确行为：`NOT_JUDGED / spec_incomplete`（这份标准的带里一个数都放不进去）。
    """
    criterion = GradeCriterion(
        bands=(GradeBand(grade="A", low=Decimal("10"), high=Decimal("0")),),
        allowed=("A",),
    )
    got = evaluate(_grade_measurement(Decimal("5")), spec(criterion), policy=POLICY)
    assert got.status is RuleStatus.NOT_JUDGED
    assert got.reason_code == SPEC_INCOMPLETE


@pytest.mark.parametrize(
    ("low_closed", "high_closed"),
    [(False, True), (True, False), (False, False)],
    ids=["(1,1]", "[1,1)", "(1,1)"],
)
def test_gb_2_equal_endpoint_band_must_be_doubly_closed(
    low_closed: bool,
    high_closed: bool,
) -> None:
    """等端点且**并非两端都闭** ⇒ 空集带，与区间侧的空集同口径，必须拦。

    三种开闭组合逐条跑（不接受抽查一个）：`(1,1]`、`[1,1)`、`(1,1)` 里都没有任何实数。
    当前实现三者都返回 `None`（放过去）。
    """
    criterion = GradeCriterion(
        bands=(
            GradeBand(
                grade="A",
                low=Decimal("1"),
                low_closed=low_closed,
                high=Decimal("1"),
                high_closed=high_closed,
            ),
        ),
        allowed=("A",),
    )
    got = evaluate(_grade_measurement(Decimal("1")), spec(criterion), policy=POLICY)
    assert got.status is RuleStatus.NOT_JUDGED
    assert got.reason_code == SPEC_INCOMPLETE


def test_gb_3_legal_point_band_is_not_rejected() -> None:
    """两端都闭的 `[1,1]` 是合法点带，**不得**被本轮的校验拦掉。

    这是与任务二配套的反向守卫：拦空集不能顺手把点带一起吞了。
    """
    criterion = GradeCriterion(
        bands=(GradeBand(grade="A", low=Decimal("1"), high=Decimal("1")),),
        allowed=("A",),
    )
    assert validate_criterion(criterion) is None
    got = evaluate(_grade_measurement(Decimal("1")), spec(criterion), policy=POLICY)
    assert got.status is RuleStatus.PASS
    assert got.reason_code is None


@pytest.mark.parametrize(
    "band",
    [
        GradeBand(grade="A", low=Decimal("0")),  # [0, +∞)
        GradeBand(grade="A", high=Decimal("10")),  # (-∞, 10]
        GradeBand(grade="A"),  # (-∞, +∞)
    ],
    ids=["[0,+∞)", "(-∞,10]", "(-∞,+∞)"],
)
def test_gb_4_unbounded_bands_are_not_rejected(band: GradeBand) -> None:
    """无界带（`low=None` / `high=None`）是合法标准，端点缺失不是「0」，不得被拦。

    本轮只查「两端都在」时的顺序与空集，单侧无界一律放行。
    """
    criterion = GradeCriterion(bands=(band,), allowed=(band.grade,))
    assert validate_criterion(criterion) is None


def test_gb_5_shared_endpoint_still_counts_as_a_boundary_not_an_overlap() -> None:
    """既有裁定不得被本轮改动破坏：只共享端点**不算** V6 重叠。

    `A[0,10]` 与 `B[10,20]` 的校验结果必须仍是合法；而读数**恰好**落在共享端点 10 上
    ⇒ 两个带都包含它 ⇒ `INDETERMINATE / grade_band_ambiguous`（不是 `spec_incomplete`）。
    本条同时钉住「本轮新增的结构校验没有误伤共享端点」。
    """
    criterion = GradeCriterion(
        bands=(
            GradeBand(grade="A", low=Decimal("0"), high=Decimal("10")),
            GradeBand(grade="B", low=Decimal("10"), high=Decimal("20")),
        ),
        allowed=("A", "B"),
    )
    assert validate_criterion(criterion) is None
    got = evaluate(_grade_measurement(Decimal("10")), spec(criterion), policy=POLICY)
    assert got.status is RuleStatus.INDETERMINATE
    assert got.reason_code == GRADE_BAND_AMBIGUOUS
    assert got.reason_code is not SPEC_INCOMPLETE


def test_gb_6_empty_band_not_in_the_first_position_is_still_caught() -> None:
    """空集带**不在首位**时也必须被拦 —— 堵住「循环只跑第一条带」这类写法。

    `test_gb_1` / `test_gb_2` 都是**单带**用例，一个只校验 `bands[0]` 的实现同样能过；
    本条把坏带放到第二条、前面垫一条合法带，把这条轴钉住。同时它也顺带证明
    V3 的扫描不是「找到第一条坏的就停」之外的漏检 —— 合法带不会被误报。
    """
    criterion = GradeCriterion(
        bands=(
            GradeBand(grade="A", low=Decimal("0"), high=Decimal("100")),
            GradeBand(grade="B", low=Decimal("10"), high=Decimal("0")),
        ),
        allowed=("A", "B"),
    )
    got = evaluate(_grade_measurement(Decimal("5")), spec(criterion), policy=POLICY)
    assert got.status is RuleStatus.NOT_JUDGED
    assert got.reason_code == SPEC_INCOMPLETE
