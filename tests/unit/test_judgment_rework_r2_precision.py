"""M4-a1 第二轮独立返修（rw-r2）：**D-A**（内核精度截断）/ **D-C**（可变 `DefaultContext`）

常驻回归用例。

本文件只抓两条缺陷，一条用例抓一条，docstring 写明：旧实现的错误行为、正确行为是什么。
用例按「先补断言、确认旧实现失败」的顺序落地 —— 修复前本文件应当**红**（缺陷复现），
修复后全绿；其中 `test_dc_3` / `test_da_4` 是**守卫型**用例（修复前即通过/预期激活），
用来证明这一轮的修法没有把既有约束顺手改宽。

全部 fixture 为**合成**数字，不含任何真实业务阈值；判定一律经 `engine.evaluate`
走完整前置链，不绕过前置链直接调 evaluator。

两条缺陷的复现口径（与
`docs/reports/evidence/logs/m4/23-m4a1-round2-baseline-and-four-defect-reproduction.txt` 一致）：

* **D-A**：`engine.KERNEL_PRECISION` 把进入判定算术的**输入有效数字**在算术那一刻舍掉。
  读数 `1.0000000000000000000000000001`（29 位有效数字）、标准 `UnilateralUpper(usl=1)`
  ⇒ 旧实现 `PASS / measured=1.000000000000000000000000000 / reason_code=None`；
  未舍入时 `1.0000000000000000000000000001 > 1` 为 `True`，正确结论必须是
  `FAIL / customer_limit_violated`，且 `measured` **必须逐位保留** 29 位输入。
  这是**舍入把结论方向改了**（假放行），不是精度次优。
* **D-C**：`formula.py` 把上下文的 `Emin` / `Emax` 写成运行时读 `decimal.DefaultContext`。
  `DefaultContext` 是模块级**可变**对象，调用方一句 `DefaultContext.Emax = 2` 就能把
  纯函数的算术边界搬走：`evaluate_expression("1e20+1")` 的输出从
  `100000000000000000001` 退成 `FormulaFailure(formula_not_finite: …)`。
  纯函数的输出被调用方全局状态决定。

断言约定（与 `test_judgment_rework_p1.py` 同系列一致）：

* 枚举一律用 `is` 比较枚举**对象**，不比字符串（本项目枚举转字符串带类名前缀，
  字符串比较会恒真，把正确实现误判成缺陷）；
* 每条用例同时打 `status` 与 `reason_code`，数值类再加 `measured` / `measured_interval` 等值；
* 不接受「不是预期值就算复现」的宽松判断 —— 断言写的是**期望值本身**。
"""

import decimal
from decimal import Decimal, localcontext

import pytest

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment import engine, formula
from src.domain.judgment.engine import evaluate
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    FORMULA_NOT_FINITE,
    QUALIFIER_INDETERMINATE,
    CompareTarget,
    Criterion,
    FormulaCriterion,
    Interval,
    JudgmentPolicy,
    Measurement,
    RuleStatus,
    SpecItem,
    StandardKind,
    UnilateralUpper,
)

#: 输入精度上限异常是**本轮修复**才引入的符号。修复前 `getattr` 取不到，本条用例以
#: 「断言失败」而不是 `ImportError` 的形式呈现「该异常尚不存在」，这样新文件的其余用例
#: 仍然能被逐条跑到（证据里失败原因才是可读的）。
_INPUT_PRECISION_ERROR = getattr(engine, "InputPrecisionError", None)

#: 全文件共用的策略快照：单位表显式注入（domain 不内置换算表）。
POLICY = JudgmentPolicy(
    minor_band_width_ratio=Decimal("0.20"),
    formula_precision=28,
    unit_table={"mm": Decimal("1"), "cm": Decimal("10")},
    unit_dimensions={"mm": "length", "cm": "length"},
)

#: D-A 的读数：1 后面跟 28 个 0 再跟一个 1 ⇒ **29 位有效数字**，比 KERNEL_PRECISION 多一位。
LONG_READING = Decimal("1.0000000000000000000000000001")

#: D-C 的 Emin 用例专用策略。`formula_precision` 取 32 是为了让**被测现象本身**
#: 不被「精度截断」抢先表演：本条被测的是 `Emin` 把小量抬指数（`Etiny = Emin - (prec-1)`），
#: 若 `prec` 本身就小于结果位数，结果先被精度舍掉，两条路径的差别就分不清是谁造成的。
POLICY_TINY = JudgmentPolicy(
    minor_band_width_ratio=Decimal("0.20"),
    formula_precision=32,
    unit_table={"mm": Decimal("1"), "cm": Decimal("10")},
    unit_dimensions={"mm": "length", "cm": "length"},
)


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


def test_da_1_kernel_must_not_round_away_the_tail_significant_digit() -> None:
    """D-A：内核把**输入的有效数字**舍掉，把一次明确超差判成 `PASS`。

    旧实现：`KERNEL_PRECISION = 28` 的上下文里做 `interval.low * factor`
    （`engine._rescale`）与 `interval_of` 的 `point ± uncertainty`，输入的第 29 位
    在算术那一刻就被舍掉 —— `1.0000000000000000000000000001` 乘 1 后变成
    `1.000000000000000000000000000`，与 `usl = 1` **严格相等**，于是
    `is_subset` 成立 ⇒ `PASS / measured=1.000000000000000000000000000 / reason_code=None`。

    正确行为：输入一个有效数字都不丢（`1.0000000000000000000000000001 > 1`），
    实测区间 `[1.0000000000000000000000000001, …]` 与允许集合 `(-∞, 1]` **完全不相交**
    ⇒ `FAIL / customer_limit_violated`，且 `measured` 必须逐位等于输入本身。
    """
    criterion = UnilateralUpper(usl=Decimal("1"))
    numeric = NumericValue(
        value=LONG_READING, unit="mm", raw_text=str(LONG_READING), qualifier=Qualifier.NONE
    )
    measurement = Measurement(field_name="f", raw_text=str(LONG_READING), numeric=numeric)
    got = evaluate(measurement, spec(criterion), policy=POLICY)
    assert got.status is RuleStatus.FAIL
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    # 输出必须保留输入全部有效数字 —— 不是被舍成 28 位的 1.000000000000000000000000000
    assert got.measured == LONG_READING
    assert got.measured_interval == Interval(
        low=LONG_READING, low_closed=True, high=LONG_READING, high_closed=True
    )


def test_da_2_unit_conversion_must_not_round_away_the_tail_significant_digit() -> None:
    """D-A 的**跨单位**形态：`src/domain/extraction/units.py` 的 `convert()` 同样必须保位。

    本条与 :func:`test_da_1` 抓的是同一个病，但落在**另一处算术**上：
    `convert()` 走 `value * factors[left] / factors[right]`（units.py:152），
    乘除都按**当前上下文**的 `prec` 舍入；而换算发生在
    :func:`~src.domain.judgment.engine.evaluate` 钉好的上下文里，
    旧实现那一份上下文的 `prec` 是写死的 `KERNEL_PRECISION = 28`。

    旧实现（改动前实测）：读数 `1.0000000000000000000000000001` 由 cm 换算到 mm，
    精确结果应是 30 位有效数字 `10.000000000000000000000000001`，但被舍成 28 位
    `10.00000000000000000000000000` —— 第 29 位（`1`）在换算那一刻丢了。
    注意**本形态的 `status` 本来就是 `FAIL`**（28 位的 10 仍远大于 `usl = 1`），
    与 :func:`test_da_1` 的假放行不是同一张脸；这条抓的是**同上位的位丢失**：
    一个明确越界的读数，输出里的 `measured` 也已经被内核舍过，
    审计列一旦不可逐位还原就查不出「当时到底按什么数判的」。

    正确行为：换算在判定内核钉好的同一条上下文里完成，30 位结果一位不丢 ⇒
    `FAIL / customer_limit_violated`，`measured` 逐位保留换算后的 30 位值。
    """
    criterion = UnilateralUpper(usl=Decimal("1"))
    numeric = NumericValue(
        value=LONG_READING, unit="cm", raw_text=str(LONG_READING), qualifier=Qualifier.NONE
    )
    measurement = Measurement(field_name="f", raw_text=str(LONG_READING), numeric=numeric)
    got = evaluate(measurement, spec(criterion, unit="mm"), policy=POLICY)
    assert got.status is RuleStatus.FAIL
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.measured == Decimal("10.000000000000000000000000001")


def test_da_3_caller_precision_must_not_change_the_verdict() -> None:
    """D-A 的**边界**守卫：同一入参在 `getcontext().prec = 2` 的调用方上下文下结论不变。

    P1-4 已修掉「调用方 `prec` 改结论」这一半（内核自带 `deterministic_context`），
    但内核自己写死的 `KERNEL_PRECISION = 28` 仍是**固定常数** —— 它既不随输入位数放大。
    本条把「输入位数超过 28」这个 P1-4 没覆盖到的口子钉住：调用方把全局 `prec` 压到 2
    （此时任何未钉死精度的算术都会立刻失位），内核仍必须给出与默认上下文**完全一致**
    的结论，且仍是 `FAIL`。

    正确行为：`prec = 2` 与默认 `prec` 两次调用的 `status` / `reason_code` / `measured`
    三者完全相同；用例内用 `try/finally` 还原上下文，不污染其他用例。
    """
    criterion = UnilateralUpper(usl=Decimal("1"))
    numeric = NumericValue(
        value=LONG_READING, unit="mm", raw_text=str(LONG_READING), qualifier=Qualifier.NONE
    )
    measurement = Measurement(field_name="f", raw_text=str(LONG_READING), numeric=numeric)
    item = spec(criterion)

    original_prec = decimal.getcontext().prec
    try:
        decimal.getcontext().prec = 2
        narrow = evaluate(measurement, item, policy=POLICY)
    finally:
        decimal.getcontext().prec = original_prec

    assert narrow.status is RuleStatus.FAIL
    assert narrow.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert narrow.measured == LONG_READING

    with_default = evaluate(measurement, item, policy=POLICY)
    assert with_default.status is narrow.status
    assert with_default.reason_code == narrow.reason_code
    assert with_default.measured == narrow.measured


def test_da_4_inputs_past_the_precision_bound_must_be_blocked_not_silently_rounded() -> None:
    """D-A 的**声明式边界**：超过 `INPUT_PRECISION_BOUND` 的输入必须明确阻断，不许静默舍入。

    本轮修法是「由操作数推导计算精度」+「声明式上限 `INPUT_PRECISION_BOUND`」。
    上限的意义不是挡住算不完，而是让**算不完这件事显式发生**（fail-closed）：
    一个 61 位有效数字的读数落在 28 位内核里只会安静地少几位，审计上看不出来，
    结论方向却可能反过来 —— 与 D-A 本身是同一个病。

    正确行为：`evaluate` 在产出任何结论**之前** raise `InputPrecisionError`，
    异常消息指名「哪个输入、多少位、上限多少」；本条同时核对 `engine` 确实导出了
    这个异常（修复前它不存在，本条以断言失败呈现）。
    """
    assert _INPUT_PRECISION_ERROR is not None, "engine 尚未声明输入精度上限异常"

    criterion = UnilateralUpper(usl=Decimal("1"))
    # 61 位有效数字：比 INPUT_PRECISION_BOUND(60) 多一位。
    too_long = Decimal("1." + "0" * 59 + "1")
    assert len(too_long.as_tuple().digits) == 61
    numeric = NumericValue(
        value=too_long, unit="mm", raw_text=str(too_long), qualifier=Qualifier.NONE
    )
    measurement = Measurement(field_name="f", raw_text=str(too_long), numeric=numeric)

    try:
        evaluate(measurement, spec(criterion), policy=POLICY)
    except _INPUT_PRECISION_ERROR as exc:  # type: ignore[misc]
        # 阻断必须指名「哪个输入、多少位、上限多少」，否则这条路径对使用者不可操作。
        assert exc.digits == 61
        assert "value" in exc.field
        assert "61" in str(exc)
        assert "60" in str(exc)
    else:
        raise AssertionError("超过输入精度上限的读数被静默放行，未阻断")


def test_dc_1_mutation_of_default_context_emax_must_not_move_the_formula_verdict() -> None:
    """D-C：`DefaultContext.Emax` 被外部改写后，`FORMULA` 的结论漂移。

    旧实现：`formula.deterministic_context` 里 `ctx.Emax = DefaultContext.Emax` 是
    **运行时读模块级可变对象**。调用方一句 `decimal.DefaultContext.Emax = 2`（多见于
    「为了让别的计算不溢出而临时放宽/收紧全局」）之后，同一个纯函数调用
    `evaluate_expression("1e20+1")` 由 `100000000000000000001` 退成
    `FormulaFailure(formula_not_finite: non-finite result for '1e20+1')`。

    正确行为：算术边界写死成 `DefaultContext` **那份被声明的默认值**（`Emax = 999999`）。
    `try/finally` 还原 `DefaultContext.Emax`，断言两种全局状态下结论**完全不漂移**：
    `PASS`、`reason_code=None`、`measured == 100000000000000000001`。
    """
    criterion = FormulaCriterion(
        expression="1e20+1",
        variables=("x",),
        allowed=Interval(low=Decimal("0"), high=Decimal("100000000000000000001")),
    )
    measurement = Measurement(field_name="f", raw_text="1e20+1", variables={"x": Decimal("0")})
    item = spec(criterion, unit=None)

    original_emax = decimal.DefaultContext.Emax
    try:
        decimal.DefaultContext.Emax = 2
        mutated = evaluate(measurement, item, policy=POLICY)
    finally:
        decimal.DefaultContext.Emax = original_emax

    assert mutated.status is RuleStatus.PASS
    assert mutated.reason_code is None
    assert mutated.measured == Decimal("100000000000000000001")

    restored = evaluate(measurement, item, policy=POLICY)
    assert restored.status is mutated.status
    assert restored.reason_code == mutated.reason_code
    assert restored.measured == mutated.measured


def test_dc_2_mutation_of_default_context_emin_must_not_move_the_formula_verdict() -> None:
    """D-C 的**对称**一臂：`Emin` 同样不得运行时读 `DefaultContext`。

    Emax 那一臂让 `1e20+1` 从「算出 100000000000000000001」退成 `formula_not_finite`；
    Emin 这一臂是另一个方向 —— 把 `Emin` 抬到 `0`（`DefaultContext.Emin` 的取值上界）
    后 `Etiny = Emin - (prec - 1) = -31`，于是 `1e-100` 这种**远低于 Etiny** 的运算
    结果被强行抬指数到 `0E-31`（即 0）：一个 `1E-100` 的小量被算成 0。
    与上一条合起来才说明「边界两个方向都被钉死」，不只是 `Emax` 一个字段。

    表达式刻意带一个算术节点 `+0`：纯字面量 `1e-100` 由 `Decimal(源片段)` 直接构造、
    不走上下文算术，抬不抬 `Emin` 结果都一样 —— 「小量被抬指数」只发生在**运算结果**上
    （实测 `prec=32` 下 `Decimal('1E-100') + Decimal('0')` 在 `Emin=-999999` 得 `1E-100`、
    在 `Emin=0` 得 `0E-31`）。用例必须落在真正会走上下文算术的那一格上，否则它是空转的。

    正确行为：`DefaultContext.Emin = 0` 与还原后的两次调用给出**同一个**
    `measured = 1E-100`，且 `PASS / reason_code=None`。
    """
    criterion = FormulaCriterion(
        expression="1e-100+0",
        variables=("x",),
        allowed=Interval(low=Decimal("0"), high=Decimal("1")),
    )
    measurement = Measurement(field_name="f", raw_text="1e-100", variables={"x": Decimal("0")})
    item = spec(criterion, unit=None)

    original_emin = decimal.DefaultContext.Emin
    try:
        decimal.DefaultContext.Emin = 0
        mutated = evaluate(measurement, item, policy=POLICY_TINY)
    finally:
        decimal.DefaultContext.Emin = original_emin

    assert mutated.status is RuleStatus.PASS
    assert mutated.reason_code is None
    assert mutated.measured == Decimal("1E-100")

    restored = evaluate(measurement, item, policy=POLICY_TINY)
    assert restored.status is mutated.status
    assert restored.reason_code == mutated.reason_code
    assert restored.measured == mutated.measured


def test_dc_3_pinned_bound_is_the_declared_default_not_the_widest_possible() -> None:
    """D-C 的**反向**守卫：钉死边界**不能**顺手改成 `MIN_EMIN` / `MAX_EMAX`。

    `deterministic_context` 原注释已经写明：取 `MIN_EMIN` / `MAX_EMAX`（±1e999999999999999999）
    会让「溢出」永远不可达，`FORMULA_NOT_FINITE` 的溢出分支随之失效、`Emax` 变成摆设。
    本轮把 `DefaultContext` 的读取换成字面常量时，最容易顺手「修得更宽」的方向正是这个。

    正确行为：钉死的边界是 `DefaultContext` **被声明的那份默认值**（-999999 / 999999），
    且它必须是**有限而有用**的 —— 用 `1e999999999 + 1`（指数远超 999999）证明钉死的
    `Emax` 真的在拦溢出：若它变成 `MAX_EMAX`，这条路径会算出 `1e999999999` 而不报
    `FORMULA_NOT_FINITE`，`FORMULA_NOT_FINITE` 的溢出分支就成了死码。
    """
    assert formula.PINNED_EMIN == -999999
    assert formula.PINNED_EMAX == 999999

    # 钉死成 MAX_EMAX 时，表达式里任何有限量都不会溢出 ⇒ 本条会转蓝。
    original_emax = decimal.DefaultContext.Emax
    try:
        decimal.DefaultContext.Emax = 2
        assert formula.PINNED_EMAX == 999999, "钉死的 Emax 又变成运行时读了可变对象"
    finally:
        decimal.DefaultContext.Emax = original_emax

    criterion = FormulaCriterion(
        expression="1e999999999+1",
        variables=("x",),
        allowed=Interval(low=Decimal("0"), high=Decimal("1")),
    )
    measurement = Measurement(
        field_name="f", raw_text="1e999999999+1", variables={"x": Decimal("0")}
    )
    got = evaluate(measurement, spec(criterion, unit=None), policy=POLICY)
    assert got.status is RuleStatus.NOT_JUDGED
    assert got.reason_code == FORMULA_NOT_FINITE


def test_da_5_kernel_precision_carries_the_factor_digits() -> None:
    """`_kernel_precision` 取 `2 × 最宽输入` 的**验收用例**（本条为补覆盖空缺而加）。

    为什么需要这一条：`_kernel_precision` 的 `2 ×` 在 28 号变异里被改成 `1 ×`（变异
    S9）后**所有用例仍然全绿** —— 不是修法错了，而是既有用例的 `unit_table` 因子
    只有 1–2 位，`2 ×` 多留的那截位数**从未被走到**。于是 `2 ×` 当时只有 docstring
    里的文档依据、**没有用例验收**，属于「有声明无验收」的空缺。

    构造：读数与换算因子**各自 25 位有效数字**。`units.convert` 走
    `value * factors[source] / factors[target]`，乘积位数上界是两操作数位数之和
    （≈49），远超固定档位 28：
    * `2 × 25 + GUARD` ⇒ prec ≈ 54 ⇒ 乘积完整保留；
    * `1 × 25 + GUARD` ⇒ prec ≈ 29 ⇒ 乘积被截到 29 位，换算结果少约 20 位。

    症状与 D-A 是**同一个病**（舍入把数值改掉、且改完无人察觉），只是位置在单位换算里。

    正确行为：`measured` 必须等于**未舍入的精确乘积**。
    """
    value = Decimal("1.2345678901234567890123456")
    factor = Decimal("9.8765432109876543210987654")
    with localcontext() as ctx:
        ctx.prec = 200  # 期望值在远超内核档位的精度上算，避免期望值自己被舍入
        expected = value * factor
    # 自证本用例确实越过了固定档位：乘积位数必须多于 KERNEL_PRECISION
    assert len(expected.as_tuple().digits) > engine.KERNEL_PRECISION

    numeric = NumericValue(
        value=value,
        unit="qq",  # 合成单位，因子刻意取 25 位
        raw_text=str(value),
        qualifier=Qualifier.NONE,
        uncertainty=None,
    )
    measurement = Measurement(field_name="f", raw_text=str(value), numeric=numeric)
    policy = JudgmentPolicy(
        minor_band_width_ratio=Decimal("0.20"),
        formula_precision=28,
        unit_table={"mm": Decimal("1"), "qq": factor},
        unit_dimensions={"mm": "length", "qq": "length"},
    )
    got = evaluate(
        measurement,
        spec(UnilateralUpper(usl=Decimal("1e30"))),  # unit 默认 "mm"：qq → mm
        policy=policy,
    )
    assert got.status is RuleStatus.PASS
    assert got.measured == expected


# --------------------------------------------------------------------------- #
# 第三轮（补充返修）：D-A 的**指数跨度**漏洞                                     #
# --------------------------------------------------------------------------- #
#
# 第二轮把「系数位数」纳入了精度推导，但漏掉了**加减法的指数对齐**：
# `1 ± 1e-40` 里两个操作数的系数都只有 1 位，`2 × 1 + 4` 推导出 prec=28，而
# `1 - 1e-40` 需要 **41 位**才能不丢（小数点的对齐跨度就是 40 位）。于是区间被
# 舍回 `[1, 1]`，落进 `(-∞, 1]` ⇒ `PASS` —— 不确定度被静默吞掉，结论方向还错了。
#
# 这类反例的共同形状是：**系数位数相同、指数不同**。下面的两条都取这个形状。


def test_da_6_uncertainty_far_below_the_reading_is_not_swallowed() -> None:
    """`1 ± 1e-40 mm` 对闭合上限 `1 mm` ⇒ 必须是 `INDETERMINATE`，不是 `PASS`。

    当前实现：`_kernel_precision` 只看系数位数（两个操作数都是 1 位）⇒ prec 落在
    下限 28 ⇒ `1 - 1e-40` 被舍回 `1` ⇒ 区间塌成 `[1.000000000000000000000000000,
    1.000000000000000000000000000]` ⊆ `(-∞, 1]` ⇒ `PASS / reason_code=None`。
    不确定度**被吞掉**：区间两端相等，看不出这次测量其实跨过了上限。

    正确行为：精确区间 `[1-1e-40, 1+1e-40]` 跨过 `usl=1` ⇒ 既不是子集也不是不相交
    ⇒ `INDETERMINATE / qualifier_indeterminate`，且 `measured_interval` 必须保留
    `±1e-40`（不确定度不丢失）。
    """
    value = Decimal("1")
    uncertainty = Decimal("1e-40")
    with localcontext() as ctx:
        ctx.prec = 200  # 期望值在远超内核档位的精度上算，避免期望值自己被舍入
        want_low = value - uncertainty
        want_high = value + uncertainty

    measurement = Measurement(
        field_name="f",
        raw_text="1±1e-40",
        numeric=NumericValue(
            value=value,
            unit="mm",
            raw_text="1±1e-40",
            qualifier=Qualifier.NONE,
            uncertainty=uncertainty,
        ),
    )
    got = evaluate(measurement, spec(UnilateralUpper(usl=Decimal("1"))), policy=POLICY)
    assert got.status is RuleStatus.INDETERMINATE
    assert got.reason_code == QUALIFIER_INDETERMINATE
    assert got.measured_interval == Interval(
        low=want_low, low_closed=True, high=want_high, high_closed=True
    )
    # 不确定度不得被吞掉：区间不能塌成一个点
    assert got.measured_interval.low != got.measured_interval.high


def test_da_7_same_digit_count_but_far_apart_exponents() -> None:
    """同一类反例换一个量级再钉一次：系数位数相同、**指数相距 40**。

    `1e-20 ± 1e-60`：两个操作数系数仍是 1 位，但需要 41 位才不丢。
    本条的存在是为了防止「把 `1 ± 1e-40` 当成一个特例硬编码过去」—— 漏的是
    **指数跨度**这个维度，不是 `1` 这个取值。
    """
    value = Decimal("1e-20")
    uncertainty = Decimal("1e-60")
    with localcontext() as ctx:
        ctx.prec = 200
        want_low = value - uncertainty
        want_high = value + uncertainty

    measurement = Measurement(
        field_name="f",
        raw_text="1e-20±1e-60",
        numeric=NumericValue(
            value=value,
            unit="mm",
            raw_text="1e-20±1e-60",
            qualifier=Qualifier.NONE,
            uncertainty=uncertainty,
        ),
    )
    got = evaluate(measurement, spec(UnilateralUpper(usl=Decimal("1e-20"))), policy=POLICY)
    assert got.status is RuleStatus.INDETERMINATE
    assert got.reason_code == QUALIFIER_INDETERMINATE
    assert got.measured_interval == Interval(
        low=want_low, low_closed=True, high=want_high, high_closed=True
    )
    assert got.measured_interval.low != got.measured_interval.high


def test_da_8_exponent_span_beyond_the_kernel_ceiling_is_blocked() -> None:
    """跨度超出内核声明的处理能力 ⇒ **阻断**，不许算出一个看起来确定的结论。

    `1 ± 1e-5000` 需要约 5001 位的对齐精度，超过 `MAX_KERNEL_PRECISION`（1000）。
    这种输入必须 raise `InputPrecisionError`，而不是在默认档位下悄悄把不确定度抹平
    后给出一个 `PASS`。
    """
    measurement = Measurement(
        field_name="f",
        raw_text="1±1e-5000",
        numeric=NumericValue(
            value=Decimal("1"),
            unit="mm",
            raw_text="1±1e-5000",
            qualifier=Qualifier.NONE,
            uncertainty=Decimal("1e-5000"),
        ),
    )
    with pytest.raises(engine.InputPrecisionError):
        evaluate(measurement, spec(UnilateralUpper(usl=Decimal("1"))), policy=POLICY)
