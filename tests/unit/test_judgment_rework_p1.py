"""M4-a1 独立返修：独立复核方 7 条 **P1** 缺陷的常驻回归用例。

每条用例只抓**一条**缺陷，docstring 写明三件事：抓的是 P1-几、旧实现的错误行为、
正确行为应是什么。用例按「先补断言、确认旧实现失败」的顺序落地：本文件在缺陷修复
**之前**应当全红（或与预期不符），修复后应当全绿。

全部 fixture 为**合成**数字，不含任何真实业务阈值；判定一律经 `engine.evaluate`
走完整前置链，不绕过前置链直接调 evaluator。

断言约定（与 `test_judgment_*.py` 同系列一致，且更严）：

* 枚举一律用 `is` 比较枚举**对象**，不比字符串（`str(got.status)` / `.value` 一律不用）；
* 每条用例同时打 `status` 与 `reason_code`，数值类再加区间等值断言；
* 不接受「不是预期值就算复现」的宽松判断 —— 断言写的是**期望值本身**。
"""

import decimal
from decimal import Decimal

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment.engine import evaluate, rollup_batch, rollup_record
from src.domain.judgment.types import (
    DUPLICATE_RECORD,
    FORMULA_UNKNOWN_VARIABLE,
    GRADE_BAND_AMBIGUOUS,
    QUALIFIER_INDETERMINATE,
    SPEC_INCOMPLETE,
    BilateralTolerance,
    CompareTarget,
    Criterion,
    FormulaCriterion,
    GradeBand,
    GradeCriterion,
    Interval,
    Judgment,
    JudgmentPolicy,
    Measurement,
    QualityStatus,
    RangeCriterion,
    RuleStatus,
    SpecItem,
    StandardKind,
    WorkflowStatus,
    policy_digest,
)

#: 全文件共用的策略快照：单位表显式注入（domain 不内置换算表）。
POLICY = JudgmentPolicy(
    minor_band_width_ratio=Decimal("0.20"),
    formula_precision=28,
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


def test_p1_1_formula_must_not_read_undeclared_variables() -> None:
    """P1-1：FORMULA 读取了未在 `variables` 声明里登记的变量。

    旧实现：`engine.evaluate` 把 `Measurement.variables` 整份交给求值器，
    于是表达式 `secret` 虽不在声明 `("x",)` 内，仍能取到调用方塞进来的值 2，
    落进允许区间 [0,10] ⇒ 返回 `PASS / measured=2`。声明形同虚设，
    变量环境里的任何键都可能被公式偷偷消费。

    正确行为：表达式里出现**声明之外**的变量名 ⇒ `NOT_JUDGED /
    FORMULA_UNKNOWN_VARIABLE`，不产出结论（fail-closed）。
    """
    criterion = FormulaCriterion(
        expression="secret",
        variables=("x",),
        allowed=Interval(low=Decimal("0"), high=Decimal("10")),
    )
    measurement = Measurement(
        field_name="f",
        raw_text="2",
        variables={"x": Decimal("2"), "secret": Decimal("2")},
    )
    got = evaluate(measurement, spec(criterion, unit=None), policy=POLICY)
    assert got.status is RuleStatus.NOT_JUDGED
    assert got.reason_code == FORMULA_UNKNOWN_VARIABLE


def test_p1_2_zero_reading_uncertainty_is_rescaled_across_units() -> None:
    """P1-2：读数为 0 且带不确定度时，跨单位缩放被整段跳过。

    旧实现：engine 里 `if conversion.value is not None and read_value != 0` 用
    「读数是否为 0」当作「缩放因子无定义」的判据，于是 `0 cm ± 1 cm` 换算到 mm 时
    区间保持 `[-1, 1]`，落进 [-2,2] ⇒ 判 `PASS`。但 0 是所有单位制的公共原点，
    缩放因子在 0 处**有定义**（就是同一个因子 10），真正随读数缩放的只有
    「用 `converted/read` 反推因子」这一种取法。

    正确行为：区间应整体按 1 cm = 10 mm 缩放到 `[-10, 10]`，与 [-2,2] 只是部分
    相交 ⇒ `INDETERMINATE / QUALIFIER_INDETERMINATE`，转人工确认。
    """
    criterion = RangeCriterion(low=Decimal("-2"), high=Decimal("2"))
    numeric = NumericValue(
        value=Decimal("0"),
        unit="cm",
        raw_text="0±1",
        qualifier=Qualifier.NONE,
        uncertainty=Decimal("1"),
    )
    measurement = Measurement(field_name="f", raw_text="0±1", numeric=numeric)
    got = evaluate(measurement, spec(criterion, unit="mm"), policy=POLICY)
    assert got.status is RuleStatus.INDETERMINATE
    assert got.reason_code == QUALIFIER_INDETERMINATE
    assert got.measured_interval == Interval(
        low=Decimal("-10"), high=Decimal("10"), low_closed=True, high_closed=True
    )


def test_p1_3_policy_digest_distinguishes_none_from_empty_tables() -> None:
    """P1-3：`policy_digest` 把「未给表」与「给了空表」编成同一个串。

    旧实现：`_render_params_digest` 对 `unit_table is None` 与 `unit_table == {}`
    都渲染成 `unit_table=`，两者 digest 相同（都是 `31a30662...`）。但它们是
    **两种事实**：`None` = 调用方没给换算表（domain 内所有单位都不可校验），
    `{}` = 调用方明确声明「没有任何已知单位」。共用身份会让 rejudge 把两套
    语义不同的策略当成同一套，历史结论对不上当时的参数。

    正确行为：两者 digest 必须**不同**。
    """
    missing = JudgmentPolicy(Decimal("0.20"), 28, None, None)
    empty = JudgmentPolicy(Decimal("0.20"), 28, {}, {})
    assert policy_digest(missing) != policy_digest(empty)


def test_p1_3_policy_digest_is_key_order_stable() -> None:
    """P1-3 的**反向**守卫：修「None ≠ 空表」时不得把「键序无关」一起修掉。

    既有不变量（P3）：键序变化而内容相同 ⇒ digest 不变。两个非空 policy 的单位表
    与维度表键序相反，digest 必须**相等**。本条在旧实现上应当通过；它若变红，
    说明 P1-3 的修法改坏了规范化串。
    """
    first = JudgmentPolicy(
        Decimal("0.20"),
        28,
        {"cm": Decimal("10"), "mm": Decimal("1")},
        {"cm": "length", "mm": "length"},
    )
    second = JudgmentPolicy(
        Decimal("0.20"),
        28,
        {"mm": Decimal("1"), "cm": Decimal("10")},
        {"mm": "length", "cm": "length"},
    )
    assert policy_digest(first) == policy_digest(second)


def test_p1_4_caller_decimal_context_must_not_change_the_verdict() -> None:
    """P1-4：判定结论被**调用方**的 `decimal` 上下文精度改写。

    旧实现：`_rescale` 用当前全局上下文做乘法（`interval.low * factor`），
    `allowed_interval` 的 `nominal ± deviation` 同样受全局 `prec` 影响。
    调用方把 `getcontext().prec` 设成 2 时，`10.06` 被舍成 `10`、公差带被舍成
    `[10, 10]` ⇒ 一个明确超差的值判成 `PASS`。纯函数的结果竟由调用方的线程全局
    状态决定，同一入参两次调用给出两种结论。

    正确行为：判定内核必须自带精度（或不做会舍位的运算），`prec=2` 与默认
    `prec` 两次调用的 `status` 与 `measured` **完全一致**，且这里仍是
    `FAIL`（10.06 明确超出 10±0.05）。用例内用 `try/finally` 还原上下文，
    不污染其他用例。
    """
    criterion = BilateralTolerance(
        nominal=Decimal("10"),
        upper_deviation=Decimal("0.05"),
        lower_deviation=Decimal("0.05"),
    )
    numeric = NumericValue(
        value=Decimal("10.06"), unit="mm", raw_text="10.06", qualifier=Qualifier.NONE
    )
    measurement = Measurement(field_name="f", raw_text="10.06", numeric=numeric)
    item = spec(criterion, unit="mm")

    original_prec = decimal.getcontext().prec
    try:
        decimal.getcontext().prec = 2
        narrow = evaluate(measurement, item, policy=POLICY)
    finally:
        decimal.getcontext().prec = original_prec

    assert narrow.status is RuleStatus.FAIL
    assert narrow.measured == Decimal("10.06")
    assert narrow.measured_interval == Interval(
        low=Decimal("10.06"), high=Decimal("10.06"), low_closed=True, high_closed=True
    )

    with_default = evaluate(measurement, item, policy=POLICY)
    assert with_default.status is narrow.status
    assert with_default.measured == narrow.measured


def test_p1_5_formula_allowed_interval_gets_structural_validation() -> None:
    """P1-5：`FormulaCriterion.allowed` 完全没有结构校验。

    旧实现：`validate_criterion` 的 `FormulaCriterion` 分支只查 expression 与
    variables 非空，**不查 `allowed`**。于是

    * `allowed.low = NaN` ⇒ 求值成功（x=1），走到区间比较，`Decimal` 对 NaN 的
      比较直接抛 `InvalidOperation`，异常逃出纯函数（违反 fail-closed）；
    * `allowed = [10, 1]`（空区间）⇒ 既非子集也不相交，被判 `FAIL /
      customer_limit_violated` —— 把「标准写坏了」报成「实测不合格」。

    正确行为：两种形态都是**标准结构非法** ⇒ 返回 `Judgment`、
    `NOT_JUDGED / SPEC_INCOMPLETE`，绝不逃逸异常。
    """
    nan_allowed = FormulaCriterion(
        expression="x",
        variables=("x",),
        allowed=Interval(low=Decimal("NaN"), high=Decimal("1")),
    )
    measurement = Measurement(field_name="f", raw_text="", variables={"x": Decimal("1")})
    got = evaluate(measurement, spec(nan_allowed, unit=None), policy=POLICY)
    assert isinstance(got, Judgment)
    assert got.status is RuleStatus.NOT_JUDGED
    assert got.reason_code == SPEC_INCOMPLETE

    empty_allowed = FormulaCriterion(
        expression="x",
        variables=("x",),
        allowed=Interval(low=Decimal("10"), high=Decimal("1")),
    )
    got_empty = evaluate(measurement, spec(empty_allowed, unit=None), policy=POLICY)
    assert isinstance(got_empty, Judgment)
    assert got_empty.status is RuleStatus.NOT_JUDGED
    assert got_empty.reason_code == SPEC_INCOMPLETE


def test_p1_6_grade_band_partial_overlap_is_ambiguous() -> None:
    """P1-6：等级带只要**部分相交**就算命中，直接判 PASS。

    旧实现：`evaluate_grade` 用 `overlaps(measured, span)` 收集命中的带。
    `9 ± 2` 展开成 `[7, 11]`，与 A 带 `[0, 10]` 只是部分相交（11 越出带外），
    却仍被算作「命中 A」⇒ `PASS`。等级判定的语义是**定级**：区间跨出带外意味着
    这一件可能根本不是 A 级，不能给确定结论。

    正确行为：部分相交 ⇒ `INDETERMINATE / GRADE_BAND_AMBIGUOUS`。
    对照组（点区间 `[8, 8]` 完整落在 A 带内）必须**仍是 `PASS`** —— 修这条
    不得连正常定级路径一起改坏。
    """
    criterion = GradeCriterion(
        bands=(
            GradeBand(
                grade="A",
                low=Decimal("0"),
                low_closed=True,
                high=Decimal("10"),
                high_closed=True,
            ),
        ),
        allowed=("A",),
    )
    straddling = NumericValue(
        value=Decimal("9"),
        unit="mm",
        raw_text="9±2",
        qualifier=Qualifier.NONE,
        uncertainty=Decimal("2"),
    )
    got = evaluate(
        Measurement(field_name="f", raw_text="9±2", numeric=straddling),
        spec(criterion, unit="mm"),
        policy=POLICY,
    )
    assert got.status is RuleStatus.INDETERMINATE
    assert got.reason_code == GRADE_BAND_AMBIGUOUS
    assert got.measured_interval == Interval(
        low=Decimal("7"), high=Decimal("11"), low_closed=True, high_closed=True
    )

    inside = NumericValue(
        value=Decimal("8"),
        unit="mm",
        raw_text="8",
        qualifier=Qualifier.NONE,
        uncertainty=Decimal("0"),
    )
    control = evaluate(
        Measurement(field_name="f", raw_text="8", numeric=inside),
        spec(criterion, unit="mm"),
        policy=POLICY,
    )
    assert control.status is RuleStatus.PASS
    assert control.reason_code is None
    assert control.measured_interval == Interval(
        low=Decimal("8"), high=Decimal("8"), low_closed=True, high_closed=True
    )


def test_p1_7_duplicate_reason_survives_batch_rollup() -> None:
    """P1-7：`duplicate` 的原因在**批次层**被丢掉。

    旧实现：`rollup_record(duplicate=True)` 正确给出 `FAIL / PENDING_REVIEW /
    duplicate_record`，但 `rollup_batch` 曾走一条**按记录内各项重算**原因的辅助路径
    （该函数已在修复中删除），它**只看 record 里各项 `Judgment` 的 status**：重复记录里
    那一项是 `PASS`，于是批次层回填 `reason_code=None / reason="全部判定合格"`。
    一条明确标了「重复录入、转人工复核」的记录，在批次汇总里变成一个说不清原因的合格批。

    正确行为：批次层必须沿用记录层的原因 —— `quality_status = FAIL`、
    `workflow_status = PENDING_REVIEW`、`reason_code = duplicate_record`、
    `reason = "重复录入，转人工复核"`。
    """
    criterion = BilateralTolerance(
        nominal=Decimal("10"),
        upper_deviation=Decimal("1"),
        lower_deviation=Decimal("1"),
    )
    numeric = NumericValue(value=Decimal("10"), unit="mm", raw_text="10", qualifier=Qualifier.NONE)
    judgment = evaluate(
        Measurement(field_name="f", raw_text="10", numeric=numeric),
        spec(criterion, unit="mm"),
        policy=POLICY,
    )
    assert judgment.status is RuleStatus.PASS

    record = rollup_record((judgment,), duplicate=True)
    assert record.quality_status is QualityStatus.FAIL
    assert record.reason_code == DUPLICATE_RECORD

    batch = rollup_batch((record,))
    assert batch.quality_status is QualityStatus.FAIL
    assert batch.workflow_status is WorkflowStatus.PENDING_REVIEW
    assert batch.reason_code == DUPLICATE_RECORD
    assert batch.reason == "重复录入，转人工复核"
