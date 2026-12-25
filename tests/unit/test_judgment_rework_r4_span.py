"""M4-a1 第四轮独立返修（rw-r4）：跨输入对象的指数跨度常驻回归用例。

本文件只抓一条缺陷：精度画像分别在 measurement / spec / policy 内计算跨度后取最大值，
但判定内核已经存在跨对象减法。`_bounds_of` 计算 `measured.low - nominal`，
`minor_band_severity` 计算 `value - usl` 或 `lsl - value`；对象各自跨度不大时，跨对象
操作数仍可能分居指数轴两端，现有精度不足以保留有效差值。

用例按「先补断言、确认旧实现失败」落地。修复前实测：`test_sp_1`、`test_sp_2`、
`test_sp_3` 为红，三个方向的审计列都把小量差值舍掉；`test_sp_4`、`test_sp_5` 为
**守卫型**用例，修复前即绿，分别钉住 `MINOR` 与 `MAJOR` 的严重度边界。

严重度路径的实测审查结论：临时脚本 `/tmp/m4a1_r4_span_review.py` 在 `prec=200` 下枚举
nominal 与 deviation 各 5 个指数档（-40、-20、0、20、40）、上下两个越界方向、
4 个超出比例（0.05、0.20、0.21、1.00），共 200 组 `(nominal, deviation, value)`；
其中 100 组满足 `MINOR`。对每组 `MINOR`，比较 `value.adjusted()` 与 spec 操作数的
`[min_exponent, max_adjusted]`，最大距离为 2 个数量级，距离超过 2 的反例为 0。
这与约束 `over <= 0.20 * deviation` 一致：能进入 `MINOR` 的 value 被 spec 数值范围夹住，
跨对象并集跨度不会显著超出 spec 自身跨度。因此严重度分类没有暴露另一条独立跨度缺口；
`test_sp_4` / `test_sp_5` 作为守卫保留，证明扩大审计列精度不会改坏严重度边界。

全部 fixture 为合成数字，不含真实业务阈值；判定一律经 `engine.evaluate` 走完整前置链，
不绕过前置链直接调用 evaluator。

断言约定（与 `test_judgment_rework_r2_precision.py` 同系列一致）：

* 枚举一律用 `is` 比较枚举对象，不比字符串；
* 每条用例同时断言 `status` 与 `reason_code`，严重度用例再断言异常分类与严重度；
* 所有算术期望值均在 `localcontext()` 的 `prec=200` 下独立计算，避免期望值自身被舍入；
* 不接受「不是预期值就算复现」的宽松判断，断言写的是精确期望值本身。
"""

from decimal import Decimal, localcontext

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment import engine
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    RESULT_MISSING,
    BilateralTolerance,
    CompareTarget,
    Criterion,
    ExceptionType,
    JudgmentPolicy,
    Measurement,
    RuleStatus,
    Severity,
    SpecItem,
    StandardKind,
)

#: 全文件共用的策略快照：单位表显式注入（domain 不内置换算表）。
POLICY = JudgmentPolicy(
    minor_band_width_ratio=Decimal("0.20"),
    formula_precision=28,
    unit_table={"mm": Decimal("1"), "cm": Decimal("10")},
    unit_dimensions={"mm": "length", "cm": "length"},
)


def spec(criterion: Criterion, *, unit: str | None = "mm") -> SpecItem:
    """合成标准项；本文件的数值用例均使用默认单位。"""
    return SpecItem(
        spec_item_id="s1",
        spec_version="v1",
        standard_kind=StandardKind.CUSTOMER,
        item_code="i1",
        item_name="合成项",
        unit=unit,
        is_ctq=False,
        compare_target=CompareTarget.MEASURED,
        criterion=criterion,
    )


def test_sp_1_deviation_keeps_the_effective_difference_across_objects() -> None:
    """审计偏离必须保留 `1e-40 - 1e40` 的有效差值。

    修复前实测：`deviation` 是
    `-10000000000000000000000000000000000000000.000000`，数值上等于 `-1e40`；
    低位的 `1e-40` 已被抹平。正确值须逐位等于 200 位上下文独立算出的差。
    """
    value = Decimal("1e-40")
    nominal = Decimal("1e40")
    with localcontext() as ctx:
        ctx.prec = 200
        want = value - nominal

    measurement = Measurement(
        field_name="f",
        raw_text=str(value),
        numeric=NumericValue(
            value=value,
            unit="mm",
            raw_text=str(value),
            qualifier=Qualifier.NONE,
        ),
    )
    criterion = BilateralTolerance(
        nominal=nominal,
        upper_deviation=Decimal("0"),
        lower_deviation=Decimal("0"),
    )
    got = engine.evaluate(measurement, spec(criterion), policy=POLICY)

    assert got.status is RuleStatus.FAIL
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.deviation == want
    assert got.deviation != Decimal("-1e40")
    assert got.nominal == nominal


def test_sp_2_deviation_cross_object_second_magnitude() -> None:
    """换一组指数跨度，防止修法只覆盖 `1e-40` 与 `1e40` 的特例。

    修复前实测：`deviation` 是 `-100000000000000000000.0000000`，数值上等于
    `-1e20`；正确值还必须保留来自 measurement 的 `1e-60`。
    """
    value = Decimal("1e-60")
    nominal = Decimal("1e20")
    with localcontext() as ctx:
        ctx.prec = 200
        want = value - nominal

    measurement = Measurement(
        field_name="f",
        raw_text=str(value),
        numeric=NumericValue(
            value=value,
            unit="mm",
            raw_text=str(value),
            qualifier=Qualifier.NONE,
        ),
    )
    criterion = BilateralTolerance(
        nominal=nominal,
        upper_deviation=Decimal("0"),
        lower_deviation=Decimal("0"),
    )
    got = engine.evaluate(measurement, spec(criterion), policy=POLICY)

    assert got.status is RuleStatus.FAIL
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.deviation == want
    assert got.deviation != Decimal("-1e20")
    assert got.nominal == nominal


def test_sp_3_deviation_on_the_other_side_of_the_nominal() -> None:
    """测量值在名义值上方时，跨对象减法也必须保留低位。

    本条不是守卫型。修复前实测同样为红：`deviation` 是
    `10000000000000000000000000000000000000000.000000`，数值上等于 `1e40`；
    说明相减方向反转没有避开截断，正确值必须保留被减去的 `1e-40`。
    """
    value = Decimal("1e40")
    nominal = Decimal("1e-40")
    with localcontext() as ctx:
        ctx.prec = 200
        want = value - nominal

    measurement = Measurement(
        field_name="f",
        raw_text=str(value),
        numeric=NumericValue(
            value=value,
            unit="mm",
            raw_text=str(value),
            qualifier=Qualifier.NONE,
        ),
    )
    criterion = BilateralTolerance(
        nominal=nominal,
        upper_deviation=Decimal("0"),
        lower_deviation=Decimal("0"),
    )
    got = engine.evaluate(measurement, spec(criterion), policy=POLICY)

    assert got.status is RuleStatus.FAIL
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.deviation == want
    assert got.deviation != Decimal("1e40")
    assert got.nominal == nominal


def test_sp_4_severity_minor_band_cross_object_subtraction_is_exact() -> None:
    """严重度路径的跨对象减法须稳定判出 `MINOR`。

    本条是守卫型，修复前实测即绿。测量字面量自身已同时承载 `1e20` 与 `1.1e-20`，
    其 42 位系数让当前单对象跨度推导足以保留 `value - usl = 1e-21`；扩大跨对象精度后
    不得把恰在 0.20 比例以内的超出量改判为 `MAJOR`。
    """
    nominal = Decimal("1e20")
    deviation = Decimal("1e-20")
    value = Decimal("100000000000000000000.000000000000000000011")
    assert len(value.as_tuple().digits) == 42
    with localcontext() as ctx:
        ctx.prec = 200
        want_usl = nominal + deviation
        want_over = value - want_usl
        want_ratio = want_over / deviation
    assert want_ratio <= POLICY.minor_band_width_ratio

    measurement = Measurement(
        field_name="f",
        raw_text=str(value),
        numeric=NumericValue(
            value=value,
            unit="mm",
            raw_text=str(value),
            qualifier=Qualifier.NONE,
        ),
    )
    criterion = BilateralTolerance(
        nominal=nominal,
        upper_deviation=deviation,
        lower_deviation=deviation,
    )
    got = engine.evaluate(measurement, spec(criterion), policy=POLICY)

    assert got.status is RuleStatus.FAIL
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MINOR_DEVIATION
    assert got.severity is Severity.MINOR
    assert got.usl == want_usl


def test_sp_5_severity_major_when_the_excursion_exceeds_the_ratio() -> None:
    """超出量大于比例阈值时必须保持 `MAJOR`，与 `test_sp_4` 构成对照。

    本条是守卫型，修复前实测即绿。测量值令 `value - usl = 3e-21`，即偏差幅值的
    0.30，大于策略的 0.20；扩大精度不能顺手放宽严重度边界。
    """
    nominal = Decimal("1e20")
    deviation = Decimal("1e-20")
    value = Decimal("100000000000000000000.000000000000000000013")
    assert len(value.as_tuple().digits) == 42
    with localcontext() as ctx:
        ctx.prec = 200
        want_usl = nominal + deviation
        want_over = value - want_usl
        want_ratio = want_over / deviation
    assert want_ratio > POLICY.minor_band_width_ratio

    measurement = Measurement(
        field_name="f",
        raw_text=str(value),
        numeric=NumericValue(
            value=value,
            unit="mm",
            raw_text=str(value),
            qualifier=Qualifier.NONE,
        ),
    )
    criterion = BilateralTolerance(
        nominal=nominal,
        upper_deviation=deviation,
        lower_deviation=deviation,
    )
    got = engine.evaluate(measurement, spec(criterion), policy=POLICY)

    assert got.status is RuleStatus.FAIL
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR
    assert got.usl == want_usl


def test_sp_6_no_finite_operand_anywhere_falls_back_to_the_floor_precision() -> None:
    """三个输入对象**都没有**有限 `Decimal` 时，跨度推导必须退化到下限而不是崩掉。

    本条的存在理由（不是凑覆盖率）：`_widen_budgets` 的并集分支要先拿到两端的
    ``max_adjusted`` / ``min_exponent``，而这两项在「对象内没有任何有限数」时是
    `None` —— 该分支必须有**显式**的退化出口，否则 `None - None` 会在精度推导里
    抛 `TypeError`，把一个「本来该走前置链第 1 步」的判定变成内核逃逸异常。

    构造：measurement 没有 `numeric`、spec 是三项全 `None` 的 `BilateralTolerance`、
    policy 的 `minor_band_width_ratio` 取 `NaN`（唯一能让 policy 侧也没有有限数的取法）。
    三者都没有有限操作数 ⇒ 跨度画像为空 ⇒ `prec` 落在 :data:`KERNEL_PRECISION` 下限。

    结论由**前置链第 1 步**给出（`RESULT_MISSING`）：没有任何数值可判，
    不是精度问题，也不是标准结构问题。本条同时钉住「不让精度推导抢先表演」。

    本条是**守卫型**：修复前后都为绿 —— 修复前并集分支尚不存在、
    修复后该分支的退化出口必须仍然正确。
    """
    policy = JudgmentPolicy(
        minor_band_width_ratio=Decimal("NaN"),
        formula_precision=28,
        unit_table=None,
        unit_dimensions=None,
    )
    item = spec(BilateralTolerance(nominal=None, upper_deviation=None, lower_deviation=None))
    measurement = Measurement(field_name="f", raw_text="", numeric=None)

    got = engine.evaluate(measurement, item, policy=policy)
    assert got.status is RuleStatus.NOT_JUDGED
    assert got.reason_code == RESULT_MISSING
    # 退化档位就是 KERNEL_PRECISION 下限：本次没有需要推导的操作数
    budgets = (
        engine._audit_input_precision(measurement, "measurement"),
        engine._audit_input_precision(item, "spec"),
        engine._audit_input_precision(policy, "policy"),
    )
    cross = engine._subtracts_across_objects(item.criterion)
    assert engine._widen_budgets(*budgets, cross_objects=cross) == engine._PrecisionBudget()
