"""M4-a1 第四轮独立返修（rw-r4）：**单位换算走「先除后乘」**导致严格边界误判。

常驻回归用例。本文件只抓一条缺陷，八条用例各抓一个面，外加一条守卫型用例。

缺陷机制（本轮要修的东西）：

* `src/domain/judgment/engine.py` 的 `_unit_factor(source, target, policy)` 用
  `convert(Decimal("1"), source, target)` 取换算因子。当换算因子是**非终止小数**
  （本文件取 `1/3`）时，`Decimal("1") / Decimal("3")` 在当前上下文精度下必然被舍入成
  `0.3333333333333333333333333333` —— 舍入发生在**因子**上。
* 随后 `engine._rescale(measured, factor)` 把这个已被舍过的因子乘回被测值：
  `3 × 0.3333333333333333333333333333 = 0.9999999999999999999999999999`。
* 而 `src/domain/extraction/units.py` 的 `convert(value, source, target, ...)`
  本身走 `value * factors[source] / factors[target]`（**先乘后除**），
  `convert(Decimal("3"), "a", "b")` 在 `{"a": 1, "b": 3}` 下**精确等于 1**。

于是同一对单位出现了两个不同的答案：直接换算得 1，走「因子」路径得 0.999…。
差别不是「精度次优」，而是**比较本身错了** —— 严格边界 `< 1` 上，一个**恰好等于 1**
的被测值被算成小于 1，于是本该 `FAIL` 的越界读数被判成 `PASS`（假放行）；
对称地，闭合边界 `≥ 1` 上同一个数被算成小于 1，本该 `PASS` 的被判成 `FAIL`（假拒收）。

**旧实现（修复前）的错误行为**：因子先在除法上丢位，乘回去后严格边界两侧的结论
方向整体朝「更合格」偏一格（`uf_1` / `uf_3` / `uf_5` 假放行，`uf_4` / `uf_8` 假拒收，
`uf_7` 的半无限区间下端点被向下舍出、凭空造出一段假的重叠 ⇒ `INDETERMINATE`）。

**正确行为**：`3 a = 1 b` 是**精确**换算，换算后的被测值必须逐位等于 `1`；
严格边界落在边界上就是不满足，闭合边界落在边界上就是满足。

`test_uf_9` 是**守卫型**用例：用一张换算**本来就精确**的表（`1 a = 2 b`），
证明本轮修法没有把「本来精确的换算」改宽或改窄 —— 它修复前后都应通过。

断言约定（与 `test_judgment_rework_r2_precision.py` 同系列一致）：

* 枚举一律用 `is` 比较枚举**对象**，不比字符串（本项目枚举转字符串带类名前缀，
  字符串比较会恒真，把正确实现误判成缺陷）；
* 每条用例同时打 `status`、`reason_code`，数值类再加 `measured` / `measured_interval`；
* 不接受「不是预期值就算复现」的宽松判断 —— 断言写的是**期望值本身**；
* 判定一律经 `engine.evaluate` 走完整前置链，不绕过前置链直接调 evaluator；
* 全部 fixture 为**合成**数字与合成单位名（`a` / `b`），不含任何真实业务阈值。
"""

from decimal import Decimal, localcontext

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment.engine import evaluate
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    BilateralTolerance,
    CompareTarget,
    Criterion,
    Interval,
    JudgmentPolicy,
    Measurement,
    RuleStatus,
    SpecItem,
    StandardKind,
    UnilateralLower,
    UnilateralUpper,
)

#: 全文件共用的策略快照。合成单位 `a` / `b`，换算方向 a→b：`3 a = 1 b`（精确）。
#: 因子 `1/3` 是**非终止小数**，正是本轮缺陷的落点。
POLICY = JudgmentPolicy(
    minor_band_width_ratio=Decimal("0.20"),
    formula_precision=28,
    unit_table={"a": Decimal("1"), "b": Decimal("3")},
    unit_dimensions={"a": "length", "b": "length"},
)

#: 守卫型用例专用策略：换算**本来就精确**（`1 a = 2 b`），因子 `2/1` 是终止小数。
POLICY_EXACT = JudgmentPolicy(
    minor_band_width_ratio=Decimal("0.20"),
    formula_precision=28,
    unit_table={"a": Decimal("2"), "b": Decimal("1")},
    unit_dimensions={"a": "length", "b": "length"},
)


def spec(criterion: Criterion, *, unit: str | None = "b") -> SpecItem:
    """合成标准项；标准侧单位默认 `b`（被测值以 `a` 给出，换算方向 a→b）。"""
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


def measured(
    value: str,
    *,
    qualifier: Qualifier = Qualifier.NONE,
    uncertainty: Decimal | None = None,
) -> Measurement:
    """合成测量项；测量侧单位固定为 `a`。"""
    numeric = NumericValue(
        value=Decimal(value),
        unit="a",
        raw_text=value,
        qualifier=qualifier,
        uncertainty=uncertainty,
    )
    return Measurement(field_name="f", raw_text=value, numeric=numeric)


def test_uf_1_strict_upper_boundary_must_fail() -> None:
    """严格上限 `< 1 b`：换算后**恰好等于** 1 ⇒ 必须 `FAIL`，不是 `PASS`。

    读数 `3 a`，精确换算 `3 a = 1 b`。上限 `usl=1` 且 `closed=False`（允许集合
    `(-∞, 1)`）时，`1 ∈ (-∞, 1)` 为假 ⇒ 实测区间与允许集合**不相交** ⇒ `FAIL`。

    旧实现：因子 `convert(1, "a", "b")` 先把 `1/3` 舍成
    `0.3333333333333333333333333333`，乘回读数得
    `0.9999999999999999999999999999` ⇒ `[0.99…, 0.99…] ⊆ (-∞, 1)` ⇒
    `PASS / reason_code=None`（**假放行**）。

    正确行为：`FAIL / customer_limit_violated`，`measured` 必须精确等于 `1`。
    """
    got = evaluate(
        measured("3"), spec(UnilateralUpper(usl=Decimal("1"), closed=False)), policy=POLICY
    )
    assert got.status is RuleStatus.FAIL
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.measured == Decimal("1")


def test_uf_2_closed_upper_boundary_keeps_the_exact_value() -> None:
    """闭合上限 `≤ 1 b`：换算后恰好等于 1 ⇒ `PASS`，且值必须**逐位是 1**。

    与 :func:`test_uf_1` 只差一个开闭标志：允许集合 `(-∞, 1]` 含 1 ⇒
    `[1, 1] ⊆ (-∞, 1]` ⇒ `PASS / reason_code=None`。

    本条抓的是**数值面**（`uf_1` 抓的是结论面）：旧实现的 `measured` 是
    `0.9999999999999999999999999999`（28 个 9），即使结论侥幸仍是 `PASS`，
    审计列上「当时按什么数判的」也已经被改过 —— 一个恰好压线的读数被记成
    差一点点才压线，看不出它是**精确**落在边界上的。
    """
    got = evaluate(
        measured("3"), spec(UnilateralUpper(usl=Decimal("1"), closed=True)), policy=POLICY
    )
    assert got.status is RuleStatus.PASS
    assert got.reason_code is None
    # 值必须是精确的 1，不是被因子舍入拖下来的 0.999…（不是「约等于」）。
    assert got.measured == Decimal("1")


def test_uf_3_strict_lower_boundary_must_fail() -> None:
    """严格下限 `> 1 b` 的对称一臂：换算后恰好等于 1 ⇒ 必须 `FAIL`。

    允许集合 `(1, +∞)`；`1 ∈ (1, +∞)` 为假 ⇒ 不相交 ⇒ `FAIL`。

    旧实现实测：`FAIL / customer_limit_violated` —— 结论方向**侥幸没反**，但判据是错的：
    `measured = 0.9999999999999999999999999999`，它是因为「**小于** 1」才落在
    `(1, +∞)` 之外，而事实是它**恰好等于 1**。审计列上这一格记的是 0.99…，
    与 `uf_1` 记的同一个 0.99… 同源，看上去像两个不同的数。
    本条要的是「因为恰好等于 1 而不满足」，不是「因为小于 1 而不满足」。
    """
    got = evaluate(
        measured("3"), spec(UnilateralLower(lsl=Decimal("1"), closed=False)), policy=POLICY
    )
    assert got.status is RuleStatus.FAIL
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.measured == Decimal("1")


def test_uf_4_closed_lower_boundary_must_pass() -> None:
    """闭合下限 `≥ 1 b`：换算后恰好等于 1 ⇒ `PASS`（修复前是**假拒收**）。

    允许集合 `[1, +∞)`；`1 ∈ [1, +∞)` 为真 ⇒ `[1,1] ⊆ [1, +∞)` ⇒ `PASS`。

    旧实现实测：`measured = 0.9999999999999999999999999999 < 1` ⇒
    `[0.99…, 0.99…] ∩ [1, +∞) = ∅` ⇒ `FAIL / customer_limit_violated` ——
    一个**精确落在边界上**的合格读数被判成越界（假拒收）。这是与 `uf_1` 相反
    方向的同一处舍入，合起来才说明「结论被朝两个相反方向推」。
    """
    got = evaluate(
        measured("3"), spec(UnilateralLower(lsl=Decimal("1"), closed=True)), policy=POLICY
    )
    assert got.status is RuleStatus.PASS
    assert got.reason_code is None
    assert got.measured == Decimal("1")


def test_uf_5_negative_reading_on_a_strict_lower_boundary() -> None:
    """负读数形态：`-3 a = -1 b` 落在严格下限 `> -1 b` 上 ⇒ `FAIL`。

    旧实现实测：`PASS / measured = -0.9999999999999999999999999999`（假放行）。
    舍入方向在负数侧同样是「朝 0 缩」，于是 `-0.99… > -1` 成立 ⇒ 判 `PASS`；
    精确换算下 `-1 > -1` 为假 ⇒ 必须 `FAIL`。

    本条的作用是防止「只在正数侧改符号 / 只对正读数修」这一类补丁蒙过去：
    因子舍入的误差方向随被测值符号翻转，两侧都要钉。
    """
    got = evaluate(
        measured("-3"), spec(UnilateralLower(lsl=Decimal("-1"), closed=False)), policy=POLICY
    )
    assert got.status is RuleStatus.FAIL
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.measured == Decimal("-1")


def test_uf_6_uncertainty_expanded_interval_converts_exactly() -> None:
    """不确定度展开出的**区间端面**同样必须精确换算：`[3,3] a ⇒ [1,1] b`。

    `uncertainty=Decimal("0")` 时 `interval_of` 走 `uncertainty == 0` 分支，展开成
    **点区间** `[3, 3]`（与 `uncertainty=None` 同形），且 `uncertainty_block_code`
    只在 `uncertainty < 0` 时才回 `UNCERTAINTY_INVALID` —— 0 不是负数，因此这条
    形态不会被前置链拦成 `UNCERTAINTY_INVALID`，判定照常走到集合比较。
    （选 0 而不是某个极小正数的理由：非零宽度会把 `[1,1] b` 撑开成跨边界的区间，
    允许集合 `(-∞, 1)` 上它就从「不相交 ⇒ FAIL」变成「部分重叠 ⇒ INDETERMINATE」，
    本条要钉的**精确换算**这一件事反而测不到了。）

    旧实现：区间两端各自乘上被舍过的因子 ⇒ `[0.99…, 0.99…] ⊆ (-∞, 1)` ⇒ `PASS`。

    正确行为：区间精确换算成 `[1, 1]`（两端闭合），与 `(-∞, 1)` 的更紧上界是
    `[1,1]` 侧闭、允许侧开 ⇒ 空集 ⇒ `FAIL / customer_limit_violated`。
    """
    got = evaluate(
        measured("3", uncertainty=Decimal("0")),
        spec(UnilateralUpper(usl=Decimal("1"), closed=False)),
        policy=POLICY,
    )
    assert got.status is RuleStatus.FAIL
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.measured_interval == Interval(
        low=Decimal("1"), low_closed=True, high=Decimal("1"), high_closed=True
    )


def test_uf_7_qualifier_expanded_ray_converts_exactly() -> None:
    """限定符展开出的**半无限射线**同样必须精确换算：`[3, +∞) a ⇒ [1, +∞) b`。

    `Qualifier.GE`（`≥`）展开 `[3, +∞)`。精确换算后是 `[1, +∞)`，与允许集合
    `(-∞, 1)` 的更紧下界 `1`（闭）、更紧上界 `1`（开）⇒ 单点且一侧开 ⇒ **空集**
    ⇒ 不相交 ⇒ `FAIL`。

    旧实现实测：`INDETERMINATE`。原因正是射线下端点被向下舍到
    `0.9999999999999999999999999999`，于是 `[0.99…, +∞)` 与 `(-∞, 1)` 多出一段
    `[0.99…, 1)` 的**假重叠**，既不是子集也不不相交 ⇒ `INDETERMINATE`。
    一个「明确越界」的读数被降级成「不确定」—— 假放行的另一种脸：它不直接说合格，
    但把结论推给了人工复核，而实际事实是明确的。

    正确行为：`FAIL / customer_limit_violated`，换算后区间下端点精确为 `1` 且闭合。
    """
    got = evaluate(
        measured("3", qualifier=Qualifier.GE),
        spec(UnilateralUpper(usl=Decimal("1"), closed=False)),
        policy=POLICY,
    )
    assert got.status is RuleStatus.FAIL
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.measured_interval is not None
    assert got.measured_interval.low == Decimal("1")
    assert got.measured_interval.low_closed is True
    assert got.measured_interval.high is None


def test_uf_8_bilateral_tolerance_at_the_exact_converted_point() -> None:
    """双边公差在**零偏差**处：允许集合恰好是点 `[1,1] b` ⇒ 换算后等于 1 就 `PASS`。

    `BilateralTolerance(nominal=1, upper_deviation=0, lower_deviation=0)` 的允许集合是
    `[1, 1]`：`usl = nominal + upper_deviation = 1`、`lsl = nominal - lower_deviation = 1`。
    精确换算 `[1,1] ⊆ [1,1]` ⇒ `PASS`（自反性）。

    旧实现实测：`FAIL / measured = 0.9999999999999999999999999999`（假拒收）：
    点区间 `[0.99…, 0.99…]` 与 `[1,1]` 不相交 ⇒ `FAIL`。零偏差是最窄的一格，
    因子上丢的那一位直接把「恰好命中」变成「明确越界」。
    """
    got = evaluate(
        measured("3"),
        spec(
            BilateralTolerance(
                nominal=Decimal("1"),
                upper_deviation=Decimal("0"),
                lower_deviation=Decimal("0"),
            )
        ),
        policy=POLICY,
    )
    assert got.status is RuleStatus.PASS
    assert got.reason_code is None
    assert got.measured == Decimal("1")


def test_uf_9_exact_conversion_is_left_untouched() -> None:
    """**守卫型**用例（修复前后都应通过）：本来就精确的换算不得被改宽或改窄。

    换一张表：`1 a = 2 b`（因子 `2/1` 是终止小数，除法不丢位）。读数 `3 a` ⇒
    精确 `6 b`：

    * 上限 `usl=6`、`closed=False`（`(-∞, 6)`）：`6 ∈ (-∞, 6)` 为假 ⇒ `FAIL`；
    * 上限 `usl=6`、`closed=True`（`(-∞, 6]`）：`6 ∈ (-∞, 6]` 为真 ⇒ `PASS`。

    这两格是「换算本来就精确」时的**真实事实**。修法若把换算整体改宽（例如一律
    加容差）会把第一格改成 `PASS`；若改窄（例如一律收紧）会把第二格改成 `FAIL`。
    本条把两侧都钉住，证明本轮只动「非终止因子」那一条路径。
    """
    strict = evaluate(
        measured("3"),
        spec(UnilateralUpper(usl=Decimal("6"), closed=False)),
        policy=POLICY_EXACT,
    )
    assert strict.status is RuleStatus.FAIL
    assert strict.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert strict.measured == Decimal("6")

    closed = evaluate(
        measured("3"),
        spec(UnilateralUpper(usl=Decimal("6"), closed=True)),
        policy=POLICY_EXACT,
    )
    assert closed.status is RuleStatus.PASS
    assert closed.reason_code is None
    assert closed.measured == Decimal("6")


def test_uf_10_non_terminating_conversion_must_widen_outward() -> None:
    """换算**除不尽**时，区间必须朝**外侧**外扩，把精确值包在里面。

    前九条钉的是「能整除时换算必须精确」（`3 a = 1 b`）。本条钉的是**另一半**：
    除不尽时（`1 a = 1/3 b`）内核给不出精确值，只能给一个区间 —— 而这个区间
    **必须包含**精确值：`low` 取 `ROUND_FLOOR`、`high` 取 `ROUND_CEILING` ⇒
    `floor(exact) ≤ exact ≤ ceil(exact)`，**可能取值集合只变大、不缩小**。

    这条轴在第四轮第一遍反向变异里**没有任何用例抓得到**
    （变异 S28：把下端点改成 `ROUND_CEILING` ⇒ 当时全量 1453 条仍全绿），
    本条与 :func:`test_uf_11` 是为它补的。断言 `low < exact < high`
    **同时守卫两侧方向**：

    * `low` 若改成 `ROUND_CEILING`（朝内）⇒ `low < exact` 立刻不成立；
    * `high` 若改成 `ROUND_FLOOR`（朝内）⇒ `exact < high` 立刻不成立。

    **实测形状**（不是推导出来的，是跑出来的）：本次判定的 `prec` 由输入推导为
    **60**（`spec.criterion.usl` 写了 28 位 ⇒ `span = 28`、
    `widest_digits = 28` ⇒ `max(28, 28 + 28 + 4) = 60`），所以换算出来的区间端点
    是 **60 位**、不是 28 位：

        low  = 0.333333333333333333333333333333333333333333333333333333333333
        high = 0.333333333333333333333333333333333333333333333333333333333334

    而标准端点 `usl` 是 28 位的 `0.3333333333333333333333333334`，
    它比 60 位的 `high` **大**（第 28 位：usl 是 4，high 还是 3）
    ⇒ 整个外扩后的区间仍严格落在 `(-∞, usl)` 内 ⇒ **`PASS`**。

    这与精确事实一致：精确 `1/3 = 0.3333…`（无限个 3）**严格小于**
    28 位的 `0.3333333333333333333333333334` ⇒ 这次判定本来就合格。
    「外扩」没有把它改成保守结论，是因为外扩量（1 ulp @ 60 位）
    小于 `usl` 与精确值之间的间隙 —— **外扩只在间隙被吃光时才退成不确定**，
    这正是「保守但不改结论」的应有形状。

    （本条上一版曾按「prec 恒为 28」推导出 `INDETERMINATE`，**是错的**：
    `prec` 自第三轮起由输入推导，不是常数。已按实测更正。）
    """
    usl = Decimal("0.3333333333333333333333333334")
    with localcontext() as ctx:
        ctx.prec = 200  # 精确值在远超内核档位上算，期望值自己不能被舍入
        exact = Decimal("1") / Decimal("3")
    # 精确事实：这次判定本来就合格（外扩不得把它改成不合格）
    assert exact < usl

    got = evaluate(measured("1"), spec(UnilateralUpper(usl=usl, closed=False)), policy=POLICY)
    assert got.measured_interval is not None
    low = got.measured_interval.low
    high = got.measured_interval.high
    assert low is not None and high is not None
    # 区间必须**包住**精确值 —— 这是「不缩小可能取值集合」的可断言形式
    assert low < exact < high
    # 因而不可能再是一个点区间（`measured` 只在 low == high 时给出）
    assert low != high
    assert got.measured is None
    # 外扩不改变这次的结论：精确值合格 ⇒ 外扩后仍合格
    assert got.status is RuleStatus.PASS
    assert got.reason_code is None


def test_uf_11_negative_endpoint_widens_outward_too() -> None:
    """负端点**同样**朝外外扩：`ROUND_FLOOR` / `ROUND_CEILING` 是朝 `±∞` 舍入。

    这一条守卫的是「按符号分支写反」那类实现：若代码写成
    「正数用 FLOOR/CEILING、负数反过来」，负端点就会**朝内**外扩，
    把精确值排除在区间外 —— 与 :func:`test_uf_10` 是同一个病在负半轴的那一半。

    实测形状：读数 `-1 a` ⇒

        low  = -0.333333333333333333333333333333333333333333333333333333333334
        high = -0.333333333333333333333333333333333333333333333333333333333333

    即 `low` 拿到**绝对值更大**的那一侧（朝 `-∞`），`high` 拿到绝对值更小的那一侧；
    精确 `-1/3` 严格落在两者之间。
    """
    with localcontext() as ctx:
        ctx.prec = 200
        exact = Decimal("-1") / Decimal("3")

    got = evaluate(
        measured("-1"),
        spec(UnilateralUpper(usl=Decimal("0"), closed=False)),
        policy=POLICY,
    )
    assert got.measured_interval is not None
    low = got.measured_interval.low
    high = got.measured_interval.high
    assert low is not None and high is not None
    assert low < exact < high
    assert low != high
    assert got.measured is None
    # 精确 -1/3 < 0 ⇒ 允许集合 (-∞, 0) 包含整个外扩后的区间
    assert got.status is RuleStatus.PASS
    assert got.reason_code is None
