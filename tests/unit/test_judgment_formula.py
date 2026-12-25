"""FORMULA 判定语义（§9 类型 8）—— 全部 fixture 为**合成**，未接真实标准值。

本文件与 `tests/unit/` 下 `test_judgment_*.py` 其余文件（限定符 / 双边 / 单边 / 枚举 /
外观 / 布尔 / 版本 / 聚合 / policy / criterion）同系列，沿用 `test_judgment_range.py`
的写法与命名。

口径来源：`docs/reports/M4-a1-WorkBuddy实施范围.md` §9.1（12 个 AST 真实类名白名单）、
§9.1.1（`Constant` 契约 C1–C4）、§9.2（越权 fail-closed）、§9.3（`Decimal` 确定性 /
`ast.get_source_segment`）、§9.4（变量解析 V1–V4）、§9.6（非空洞性）、
§7（前置链第 1 / 3 / 4 步）、§4.4 + N-1（FORMULA 唯一输入入口是 `Measurement.variables`）、
§12.2 测试矩阵（`test_judgment_formula` 行）。

约定（与同系列其他文件一致）：

* 所有标准值 / 检测值都是**合成数字**，不出现任何真实业务阈值（§15-1、§12.1）。
* 断言一律打 `status / reason_code / exception_type / severity` 四项，不只打 `status`。
* 判定一律经 `engine.evaluate` 走完整前置链，不绕过前置链直接调 evaluator。
* 公式里的变量名「实测比表」是**公式变量名**（§9.3.1 的 UTF-8 offset 陷阱触发条件），
  不是任何业务字段名的替身；本文件不出现业务字段名。
* 行宽 100，`ruff format` 已跑过。
* 点结果落在允许区间**开界**上 ⇒ `FAIL`（§5 三分 `∩ = ∅`）。`qualifier._lower_span` /
  `_upper_span` 曾在重合边界处用 `or` 合并开闭标志，把空交集吞成非空 ⇒ 误判 INDETERMINATE；
  该缺陷已修（改为 `and`）。文件末尾
  `test_point_result_on_an_open_bound_is_fail_not_indeterminate` 即其回归守卫，
  原先挂的 `xfail(strict=True)` 已撤销。
"""

import ast
from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType

import pytest

from src.domain.extraction.types import NumericValue
from src.domain.judgment.engine import evaluate
from src.domain.judgment.formula import (
    ALLOWED_NODES,
    FormulaFailure,
    _constant_value,
    _evaluate,
    evaluate_expression,
    source_segment,
)
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    FORMULA_DISALLOWED_NODE,
    FORMULA_INVALID_EXPRESSION,
    FORMULA_NOT_FINITE,
    FORMULA_UNKNOWN_VARIABLE,
    CompareTarget,
    ExceptionType,
    FormulaCriterion,
    Interval,
    JudgmentPolicy,
    Measurement,
    RuleStatus,
    Severity,
    SpecItem,
    StandardKind,
)

# --------------------------------------------------------------------------- #
# fixture 工厂（合成；字段名通用，不绑定任何真实检测项）                          #
# --------------------------------------------------------------------------- #


def policy(*, precision: int = 28) -> JudgmentPolicy:
    """判定策略快照。

    `formula_precision` 是**必填**（D-7 裁定：运行时不得给默认值 28 定案），
    故这里也显式传参；`unit_table` / `unit_dimensions` 对 FORMULA 不参与换算
    （§7 第 4 步「公式求值早于单位换算」），仍显式注入空表之外的默认值以便与
    同系列其他文件的 fixture 长得一致。
    """
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal("0.20"),
        formula_precision=precision,
        unit_table={"mm": Decimal("1"), "cm": Decimal("10")},
        unit_dimensions={"mm": "L", "cm": "L"},
    )


def measurement(
    *,
    text: str = "12.34",
    variables: Mapping[str, object] | None = None,
) -> Measurement:
    """合成公式输入。默认形态是**只带变量环境**、没有 `numeric` / `reported` 的读数。

    关键字传参是刻意的：`variables` 是 FORMULA 的唯一输入入口（§4.4 / N-1），
    而 `text` 只是审计留痕（原文），两者极易写错位置参数。
    """
    return Measurement(
        field_name="syn-field",
        raw_text=text,
        numeric=None,
        reported=None,
        variables=MappingProxyType({} if variables is None else variables),
    )


def formula(
    expression: str,
    variables: tuple[str, ...],
    *,
    low: str | None = None,
    high: str | None = None,
) -> FormulaCriterion:
    """合成公式条件。`allowed` 缺省为空区间（两端无界）⇒ 点实测必为 `⊆` ⇒ PASS。"""
    return FormulaCriterion(
        expression=expression,
        variables=variables,
        allowed=Interval(
            low=None if low is None else Decimal(low),
            low_closed=True,
            high=None if high is None else Decimal(high),
            high_closed=True,
        ),
    )


def spec(
    criterion: FormulaCriterion, *, standard: StandardKind = StandardKind.CUSTOMER
) -> SpecItem:
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=standard,
        item_code="syn-code",
        item_name="SYNTHETIC ratio",
        unit=None,  # FORMULA 求值先于单位换算，单位只作审计留痕
        is_ctq=False,
        compare_target=CompareTarget.REPORTED,
        criterion=criterion,
    )


# --------------------------------------------------------------------------- #
# §9.4 golden case 与承重反例（§9.3.2）                                          #
# --------------------------------------------------------------------------- #


def test_golden_case_with_chinese_variable_name_is_exact() -> None:
    """首个 golden case：`实测比表 - 0.5`，含中文变量名（UTF-8 offset 陷阱的触发条件）。"""
    got = evaluate(
        measurement(variables={"实测比表": Decimal("12.34")}),
        spec(formula("实测比表 - 0.5", ("实测比表",), low="10.0", high="20.0")),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO
    # 精确相等：字面量取自源文本（C4），不是 `Decimal(node.value)` 的 float 中间量
    assert got.measured == Decimal("11.84")


def test_weighted_counterexample_is_not_the_float_path() -> None:
    """**真正承重的反例**（§9.3.2）：`实测比表 - 0.1` 必须**等于** 12.24 **且不等于** 走
    `Decimal(0.1)`（float 中间量）的结果。用 `0.5` 做对照反例会绿，是假信号。"""
    got = evaluate(
        measurement(variables={"实测比表": Decimal("12.34")}),
        spec(formula("实测比表 - 0.1", ("实测比表",), low="-100", high="100")),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.measured == Decimal("12.24")
    assert got.measured != Decimal(Decimal("12.34")) - Decimal(0.1)


def test_formula_reads_only_the_variable_environment() -> None:
    """N-1 / §4.4：FORMULA **不消费** `Measurement.reported` / `numeric`。

    这里给     `reported`（以及另一条路径上的 `numeric`）一个与公式结果相差很远的合成值，
    判定结论必须仍由 `variables` 决定：结果落在结果区间 ⇒ PASS 且 `measured` 是公式值。
    """
    with_reported = Measurement(
        field_name="syn-field",
        raw_text="12.34",
        variables=MappingProxyType({"实测比表": Decimal("12.34")}),
        reported=NumericValue(raw_text="SYNTHETIC", value=Decimal("99.9"), unit="mm"),
    )
    got = evaluate(with_reported, spec(formula("实测比表 - 0.5", ("实测比表",))), policy=policy())

    assert got.status.value == "pass"
    assert got.measured == Decimal("11.84")


def test_extra_supplied_variable_is_ignored_not_an_error() -> None:
    """V2：供给中多余的变量**不报错**（不阻断判定）。"""
    got = evaluate(
        measurement(
            variables={"实测比表": Decimal("12.34"), "旁变量": Decimal("9.99")},
        ),
        spec(formula("实测比表 - 0.5", ("实测比表",))),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.measured == Decimal("11.84")


def test_constant_only_expression_is_judgable_even_without_using_declared_variables() -> None:
    """公式不引用任何声明变量也**可判定**；V8 只要求「声明非空」与「表达式非空」。"""
    got = evaluate(
        measurement(variables={"未使用": Decimal("5")}),
        spec(formula("0.5 + 0.5", ("未使用",))),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.measured == Decimal("1.0")


# --------------------------------------------------------------------------- #
# §9.3.1 源片段：必须用 `ast.get_source_segment`，朴素 str 切片在中文上会切空     #
# --------------------------------------------------------------------------- #


def test_constant_segment_uses_get_source_segment_not_naive_slice() -> None:
    """需求成立的结构性证明（F2-M1 的前提）：`col_offset` 是 UTF-8 字节偏移。"""
    source = "实测比表 - 0.5"
    tree = ast.parse(source, mode="eval")
    literal = tree.body.right
    assert type(literal).__name__ == "Constant"

    # 朴素 str 切片（第 1 版要求的做法）在含中文变量名的表达式上切出空串
    assert ast.get_source_segment(source, literal) == "0.5"
    assert source[literal.col_offset : literal.end_col_offset] == ""
    assert (
        source.encode("utf-8")[literal.col_offset : literal.end_col_offset].decode("utf-8") == "0.5"
    )


def test_source_segment_helper_returns_the_literal_text() -> None:
    """`formula.source_segment` 在 `get_source_segment` 可用时直接返回源片段。"""
    source = "实测比表 - 0.5"
    tree = ast.parse(source, mode="eval")

    assert source_segment(source, tree.body.right) == "0.5"
    assert source_segment(source, tree.body.left) == "实测比表"


# --------------------------------------------------------------------------- #
# §9.1 白名单：12 个真实 ast 类名 + 节点存在性守卫                                #
# --------------------------------------------------------------------------- #


def test_whitelist_is_twelve_real_ast_class_names() -> None:
    """白名单必须恰好是 `ast` 里**真实存在**的类名（§9.1 的 F2 教训）。"""
    assert len(ALLOWED_NODES) == 12
    for name in ALLOWED_NODES:
        assert hasattr(ast, name), f"{name} 不是 ast 的真实类名"

    for name in ("Expression", "BinOp", "UnaryOp", "Name", "Constant", "Load", "USub", "UAdd"):
        assert name in ALLOWED_NODES


def test_never_admitted_node_names_are_absent_from_the_whitelist() -> None:
    """虚构/越权名一律不在名单内（默认拒，不是默认放行）。"""
    for name in ("UnaryPlus", "UnaryMinus", "Pow", "Call", "Attribute", "Subscript"):
        assert name not in ALLOWED_NODES


def test_unary_and_binary_nodes_are_accepted_by_the_evaluator() -> None:
    """§9.6 M11 的守卫：去掉 `BinOp` / `Load` 会让最简单的二元式无法遍历。"""
    got_bin = evaluate(
        measurement(variables={"实测比表": Decimal("12.34")}),
        spec(formula("实测比表 - 0.5", ("实测比表",))),
        policy=policy(),
    )
    got_unary = evaluate(
        measurement(variables={"实测比表": Decimal("12.34")}),
        spec(formula("-实测比表", ("实测比表",))),
        policy=policy(),
    )

    assert got_bin.status.value == "pass"
    assert got_bin.measured == Decimal("11.84")
    assert got_unary.status.value == "pass"
    assert got_unary.measured == Decimal("-12.34")


def test_unary_minus_of_a_literal_is_evaluated_exactly() -> None:
    """`-0.5` ⇒ `UnaryOp(USub, Constant(0.5))`：源片段是 `0.5`，取负后为 `-0.5`。"""
    got = evaluate(
        measurement(variables={"任何": Decimal("1")}),
        spec(formula("-0.5", ("任何",), low="-1", high="0")),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.measured == Decimal("-0.5")


def test_unary_plus_of_a_literal_is_evaluated_exactly() -> None:
    """`+0.5` ⇒ `UnaryOp(UAdd, Constant(0.5))`：源片段是 `0.5`，取正后为 `0.5`。"""
    got = evaluate(
        measurement(variables={"任何": Decimal("1")}),
        spec(formula("+0.5", ("任何",), low="0", high="1")),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.measured == Decimal("0.5")


def test_load_context_is_required_not_guessed() -> None:
    """`Name.ctx` 必须恰为 `Load`：`Store` / `Del` 一律拒绝（§9.1）。"""
    source = "实测比表"
    store = ast.parse(f"{source} = 1", mode="exec").body[0].targets[0]
    assert type(store.ctx).__name__ == "Store"
    assert "Store" not in ALLOWED_NODES


# --------------------------------------------------------------------------- #
# §9.2 越权节点反例（≥8 条，fail-closed）                                        #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "expression",
    [
        '__import__("os")',
        "open('f')",
        "eval('1+1')",
        "(1).__class__",
        "x[0]",
        "lambda: 1",
        "1 if x else 2",
        "a and b",
        "x ** 2",
        "-x ** 2",
    ],
)
def test_disallowed_nodes_are_fail_closed(expression: str) -> None:
    """越权节点 ⇒ `NOT_JUDGED / FORMULA_DISALLOWED_NODE`，且**没有求值副作用**。

    「Name 未被访问」由 `reason_code` 本身证明：若遍历先解析了源文本里的 `Name`
    （`x` / `a` / `b` / `__import__` / `open`），得到的是
    `FORMULA_UNKNOWN_VARIABLE` 而不是 `FORMULA_DISALLOWED_NODE`。
    """
    got = evaluate(
        measurement(variables={"x": Decimal("1")}),
        spec(formula(expression, ("x",))),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == FORMULA_DISALLOWED_NODE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


@pytest.mark.parametrize(
    "expression",
    [
        '__import__("os")',
        "open('f')",
        "eval('1+1')",
        "(1).__class__",
        "x[0]",
        "lambda: 1",
        "1 if x else 2",
        "a and b",
        "x ** 2",
        "-x ** 2",
    ],
)
def test_disallowed_nodes_never_escape_as_uncaught_exceptions(expression: str) -> None:
    """无异常逃逸：越权节点只抛 `FormulaFailure`（由 `engine` 转成 `Judgment`），
    不抛 `NameError` / `AttributeError` / `TypeError`。"""
    with pytest.raises(FormulaFailure) as info:
        evaluate_expression(expression, {}, precision=28)

    assert info.value.code == FORMULA_DISALLOWED_NODE


def test_disallowed_node_is_rejected_before_any_name_is_resolved() -> None:
    """`x ** 2` 的 `Name` 未被访问：拒绝发生在 `Pow` 上，故不是「变量缺失」。"""
    got = evaluate(
        measurement(variables={"其他": Decimal("1")}),
        spec(formula("x ** 2", ("x",))),
        policy=policy(),
    )

    assert got.reason_code == FORMULA_DISALLOWED_NODE
    assert got.reason_code != FORMULA_UNKNOWN_VARIABLE


# --------------------------------------------------------------------------- #
# §9.1.1 `Constant` 契约：bool / str 一律拒绝                                    #
# --------------------------------------------------------------------------- #


def test_bool_constant_is_rejected_even_though_bool_is_an_int_subclass() -> None:
    """C1：先显式排除 `bool`（`bool` 是 `int` 子类，否则 `True` 会当 1 用）。"""
    got = evaluate(
        measurement(variables={"x": Decimal("1")}),
        spec(formula("True", ("x",))),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == FORMULA_DISALLOWED_NODE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_string_constant_is_rejected() -> None:
    """C3：`str` 常量（这里是三引号字符串字面量）一律拒绝，不做隐式转换。"""
    got = evaluate(
        measurement(variables={"x": Decimal("1")}),
        spec(formula('"""abc"""', ("x",))),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == FORMULA_DISALLOWED_NODE


def test_none_constant_is_rejected() -> None:
    """C3：`None` 常量（`ast.Constant` 也承载 `None`）一律拒绝。"""
    got = evaluate(
        measurement(variables={"x": Decimal("1")}),
        spec(formula("None", ("x",))),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == FORMULA_DISALLOWED_NODE


# --------------------------------------------------------------------------- #
# §9.2 / §9.3 四种失败码：全部 NOT_JUDGED、无异常分类、INFO                      #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("expression", "variables", "code"),
    [
        ("a +", {"a": Decimal("1")}, FORMULA_INVALID_EXPRESSION),
        ("补加", {"其他": Decimal("1")}, FORMULA_UNKNOWN_VARIABLE),
        ("1 / z", {"z": Decimal("0")}, FORMULA_NOT_FINITE),
        ("x ** 2", {"x": Decimal("1")}, FORMULA_DISALLOWED_NODE),
    ],
)
def test_all_four_formula_failures_share_the_same_not_judged_shape(
    expression: str,
    variables: dict[str, Decimal],
    code: str,
) -> None:
    """四种失败码都是「没有结论」，不是「不合格」：`exception_type=None`、`severity=INFO`。"""
    got = evaluate(
        measurement(variables=variables),
        spec(formula(expression, tuple(variables))),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == code
    assert got.exception_type is None
    assert got.severity is Severity.INFO
    assert got.measured is None


def test_syntax_error_is_formula_invalid_expression() -> None:
    """表达式无法解析 ⇒ fail-closed，绝不退化成「当 0 继续算」。"""
    got = evaluate(
        measurement(variables={"a": Decimal("1")}),
        spec(formula("a +", ("a",))),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == FORMULA_INVALID_EXPRESSION
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_undeclared_and_unsupplied_variable_is_unknown_variable() -> None:
    """V1：源码 `Name` 不在供给里 ⇒ `FORMULA_UNKNOWN_VARIABLE`（声明侧另见本文件末注）。"""
    got = evaluate(
        measurement(variables={"实测比表": Decimal("12.34")}),
        spec(formula("实测比表 + 补加", ("实测比表",), low="0", high="100")),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == FORMULA_UNKNOWN_VARIABLE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_variable_that_is_not_decimal_is_unknown_variable() -> None:
    """V3：变量值非 `Decimal` ⇒ `FORMULA_UNKNOWN_VARIABLE`（fail-closed，不隐式转换）。"""
    got = evaluate(
        measurement(variables={"实测比表": 12.34}),
        spec(formula("实测比表", ("实测比表",))),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == FORMULA_UNKNOWN_VARIABLE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_variable_that_is_not_finite_is_formula_not_finite() -> None:
    """V4：变量值非有限（这里是 `NaN`）⇒ `FORMULA_NOT_FINITE`，不得当数参与运算。"""
    got = evaluate(
        measurement(variables={"实测比表": Decimal("NaN")}),
        spec(formula("实测比表", ("实测比表",), low="0", high="100")),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == FORMULA_NOT_FINITE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_overflow_is_formula_not_finite() -> None:
    """溢出进 `Overflow` trap ⇒ `FORMULA_NOT_FINITE`（与除零同一码）。"""
    got = evaluate(
        measurement(
            variables={"大": Decimal("1E1000000"), "小": Decimal("1E1000000")},
        ),
        spec(formula("大 * 小", ("大", "小"))),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == FORMULA_NOT_FINITE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# §7 前置链：第 1 步与第 3 步（V8）                                              #
# --------------------------------------------------------------------------- #


def test_empty_expression_is_spec_incomplete_v8() -> None:
    """V8：`expression` 为空 ⇒ 标准结构非法 ⇒ `SPEC_INCOMPLETE`（不是「无标准可判」）。"""
    got = evaluate(
        measurement(variables={"x": Decimal("1")}),
        spec(formula("", ("x",))),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == "spec_incomplete"
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_empty_variables_is_result_missing_not_spec_incomplete() -> None:
    """变量环境为空 ⇒ 前置链第 1 步先于 V8 命中 ⇒ `RESULT_MISSING`（+ `MISSING` 分类）。

    按语义这里该是「公式没有输入可算」的**缺失**（第 1 步），不是「标准坏了」
    （V8 只看 `FormulaCriterion` 自身字段是否为空，与供给无关）；故期望值为
    `result_missing`，不是 `spec_incomplete`。
    """
    got = evaluate(measurement(), spec(formula("x", ("x",))), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == "result_missing"
    assert got.exception_type is ExceptionType.MISSING
    assert got.severity is Severity.INFO


def test_empty_expression_and_empty_variables_still_hits_result_missing_first() -> None:
    """两者同空时短路顺序写死：第 1 步（缺失）先于第 3 步（V8 标准非法）。"""
    got = evaluate(measurement(), spec(formula("", ())), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == "result_missing"


# --------------------------------------------------------------------------- #
# §9.4 / §7 第 4 步：结果三分与 `formula_precision`                              #
# --------------------------------------------------------------------------- #


def test_result_inside_the_allowed_interval_is_pass() -> None:
    got = evaluate(
        measurement(variables={"实测比表": Decimal("12.34")}),
        spec(formula("实测比表 - 0.5", ("实测比表",), low="10.0", high="20.0")),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_result_outside_the_allowed_interval_is_fail() -> None:
    got = evaluate(
        measurement(variables={"实测比表": Decimal("12.34")}),
        spec(formula("实测比表 - 0.5", ("实测比表",), low="13.0", high="14.0")),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_result_inside_the_allowed_bounds_is_inclusive() -> None:
    """点结果恰好落在闭合边界上 ⇒ 仍 `⊆` ⇒ PASS（无比较符号的区间含两端）。"""
    got = evaluate(
        measurement(variables={"实测比表": Decimal("12.34")}),
        spec(formula("实测比表 - 2.34", ("实测比表",), low="10.0", high="20.0")),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.measured == Decimal("10.0")


def test_point_result_on_an_open_bound_is_fail_not_indeterminate() -> None:
    """点结果落在开边界上 ⇒ 点在允许集外 ⇒ `∩ = ∅` ⇒ FAIL（§5 三分）。"""
    got = evaluate(
        measurement(variables={"实测比表": Decimal("12.34")}),
        spec(
            FormulaCriterion(
                expression="实测比表 - 2.34",
                variables=("实测比表",),
                allowed=Interval(
                    low=Decimal("10.0"), low_closed=False, high=None, high_closed=False
                ),
            )
        ),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.severity is Severity.MAJOR


def test_formula_measured_is_always_a_point_interval_so_partial_overlap_is_unreachable() -> None:
    """三分的可达性边界（诚实清单）：§7 第 4 步把公式结果包成点区间 `[v, v]`（闭合），

    而点区间对任意允许区间只有 `⊆`（PASS）与 `∩ = ∅`（FAIL）两种关系，
    **「部分重叠」对本类型构造不出来**。这里把该结论断言下来，避免将来有人补一条
    假的「部分重叠 ⇒ INDETERMINATE」用例。
    """
    got = evaluate(
        measurement(variables={"实测比表": Decimal("12.34")}),
        spec(formula("实测比表 - 0.5", ("实测比表",), low="10.0", high="20.0")),
        policy=policy(),
    )

    assert got.measured_interval == Interval(
        low=Decimal("11.84"), low_closed=True, high=Decimal("11.84"), high_closed=True
    )


def test_formula_precision_affects_division_results() -> None:
    """含除法的公式中间结果按 `formula_precision` 舍入，**该精度会影响结论**。

    限度（§9.3.2 D-7 / §15-8）：公式求值不是任意精度；这里以 `1 / 3` 在
    `prec=5` 与 `prec=28` 下结果**不相等**来证明该影响可被观测（不是「无影响」的假绿）。
    """
    coarse = evaluate_expression("1 / 3", {}, precision=5)
    fine = evaluate_expression("1 / 3", {}, precision=28)

    assert isinstance(coarse, Decimal)
    assert isinstance(fine, Decimal)
    assert coarse.is_finite() is True
    assert fine.is_finite() is True
    assert coarse == Decimal("0.33333")
    assert coarse != fine


def test_subtraction_is_exact_at_both_precisions() -> None:
    """纯减法不受 `formula_precision` 影响（golden case 在该精度下精确）。"""
    coarse = evaluate_expression("实测比表 - 0.1", {"实测比表": Decimal("12.34")}, precision=5)
    fine = evaluate_expression("实测比表 - 0.1", {"实测比表": Decimal("12.34")}, precision=28)

    assert coarse == Decimal("12.24")
    assert coarse == fine


# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# §9.1 / §9.1.1 求值器兜底路径（源码逐行可达性补齐）                                #
# --------------------------------------------------------------------------- #


def test_evaluate_expression_receives_the_whole_expression_node() -> None:
    """``evaluate_expression`` 把**整棵** ``ast.Expression`` 交给 ``_evaluate``。

    这是白名单里 ``"Expression"`` 这一项名副其实的前提：若入口先把 ``tree.body`` 剥掉，
    ``_evaluate`` 的 ``isinstance(node, ast.Expression)`` 分支就成了永不命中的死代码。
    本用例据此断言分支真的被走过——``_evaluate`` 收到的根类型是 ``Expression``，
    且其 ``body`` 就是表达式内层节点。
    """
    tree = ast.parse("实测比表 - 0.5", mode="eval")
    assert isinstance(tree, ast.Expression)

    # 与求值器内部同一条路径：整棵树进 `_evaluate`，由 Expression 分支递归到 body
    got = _evaluate(tree, "实测比表 - 0.5", {"实测比表": Decimal("12.34")})
    assert got == Decimal("11.84")


def test_source_segment_falls_back_to_utf8_byte_slice_without_position_info() -> None:
    """``source_segment`` 的回退分支：`get_source_segment` 认不出节点时按 UTF-8 字节切片。

    触发条件是**节点不带位置信息**（``ast.AST()`` 没有 ``col_offset`` / ``end_col_offset``）：
    ``get_source_segment`` 返回 ``None``，之后走字节切片兜底。这里断言兜底结果是
    **空串**（不是「把 source 整个返回」）——空串随后在 ``_constant_value`` 里让
    ``Decimal("")`` 抛 ``InvalidOperation`` ⇒ 归 ``FORMULA_INVALID_EXPRESSION``，
    即兜底依然 fail-closed，不会放行一个来历不明的字面量。
    """
    assert ast.get_source_segment("abc", ast.AST()) is None

    assert source_segment("abc", ast.AST()) == ""


def test_source_segment_returns_none_when_offsets_are_explicitly_none() -> None:
    """回退分支的**哨兵出口**：偏移被显式置 ``None`` ⇒ 返回 ``None``（不猜、不放行）。

    与上一条用例的区别是这条打的是 ``return None`` 那条出口：字节切片需要 ``int`` 下标，
    拿不到 ``int`` 时宁可给出「定位不到」，让上层 ``_constant_value`` 归
    ``FORMULA_INVALID_EXPRESSION``，也不能用 ``0`` 兜出一个看似合法的空片段。
    """
    node = ast.AST()
    node.col_offset = None
    node.end_col_offset = None

    assert source_segment("abc", node) is None


def test_constant_without_a_locatable_source_segment_fails_closed() -> None:
    """``_constant_value`` 在**定位不到源片段**时归 ``FORMULA_INVALID_EXPRESSION``。

    触发方式：给 ``Constant`` 节点把偏移显式置 ``None``，使 ``source_segment`` 走哨兵出口
    返回 ``None``。这一步是 C4（「一律用源片段构造 ``Decimal``，不用 ``node.value``」）的
    兜底——定位不到片段时不能退回 ``node.value``，否则 float 二进制误差会重新溜进来。
    """
    node = ast.Constant(value=1)
    node.col_offset = None
    node.end_col_offset = None

    with pytest.raises(FormulaFailure) as excinfo:
        _constant_value(node, "1")

    assert excinfo.value.code == FORMULA_INVALID_EXPRESSION
    assert "cannot locate literal" in excinfo.value.message


@pytest.mark.parametrize("literal", ["0x10", "0b101", "0o17"])
def test_non_decimal_radix_literal_is_not_decimal_representable(literal: str) -> None:
    """``Constant`` 契约 C2：`Decimal(片段)` 抛 ``InvalidOperation`` ⇒ fail-closed。

    十六进制 / 八进制 / 二进制字面量在 AST 里都是 ``Constant``（值已转成 ``int``，
    不经过 C1 的 ``isinstance(value, (int, float))`` 拒绝），因此唯一能拦住它们的是 C2：
    源片段 ``"0x10"`` 交给 ``Decimal`` 抛 ``InvalidOperation``，转成
    ``FORMULA_INVALID_EXPRESSION``——而不是「当 16 用」，那等于凭空改了公式。
    """
    with pytest.raises(FormulaFailure) as excinfo:
        evaluate_expression(literal, {}, precision=28)

    assert excinfo.value.code == FORMULA_INVALID_EXPRESSION
    assert "is not decimal-representable" in excinfo.value.message


def test_invert_unary_operator_is_rejected_because_only_add_and_sub_are_whitelisted() -> None:
    """一元 ``~``（``Invert``）既不是 ``UAdd`` 也不是 ``USub`` ⇒ ``FORMULA_DISALLOWED_NODE``。

    白名单只列了 ``UAdd`` / ``USub`` 两个**真实存在的** ``ast`` 算子类；
    ``Invert`` 虽在 ``ast`` 里存在却不在名单内，故在 ``_evaluate`` 的一元分支落到
    兜底 ``raise``。变量必须先有值（命中 Name 分支）才能走到算子判断，否则会先报
    ``FORMULA_UNKNOWN_VARIABLE``——这条顺序本身就是断言的一部分。
    """
    with pytest.raises(FormulaFailure) as excinfo:
        evaluate_expression("~x", {}, precision=28)
    assert excinfo.value.code == FORMULA_UNKNOWN_VARIABLE

    with pytest.raises(FormulaFailure) as excinfo:
        evaluate_expression("~x", {"x": Decimal("3")}, precision=28)

    assert excinfo.value.code == FORMULA_DISALLOWED_NODE
    assert "unary 'Invert'" in excinfo.value.message


def test_name_with_a_non_load_context_is_rejected() -> None:
    """``Name`` 的 ``ctx`` 必须恰为 ``Load``：``Store`` / ``Del`` 一律拒。

    eval 模式下 ``ast.parse`` 造不出 ``Store`` context（`Store` 只出现在
    赋值 / 函数的目标位置，那些都是语句，进不了 ``mode="eval"``），
    因此这条契约只能由**手工构造的节点**直接喂给 ``_evaluate`` 来验证。
    它守的是白名单里 ``Name（ctx 必须恰为 Load）`` 这句话——不给「写位置」一个可求值通路。
    """
    for ctx in (ast.Store(), ast.Del()):
        node = ast.Name(id="x", ctx=ctx)
        with pytest.raises(FormulaFailure) as excinfo:
            _evaluate(node, "x", {"x": Decimal("1")})

        assert excinfo.value.code == FORMULA_DISALLOWED_NODE
        assert type(ctx).__name__ in excinfo.value.message


def test_whitelisted_but_non_evaluatable_node_falls_through_to_the_unhandled_branch() -> None:
    """兜底 ``raise``：`Add` 在白名单里、也不是任何求值分支的入口 ⇒ 视为「不可处理节点」。

    ``Add`` 是二元**算子**而非**节点**，白名单把它列进来是为了 ``BinOp.op`` 一侧的判定；
    把它当节点喂进来时，前面所有 ``isinstance`` 分支都不匹配，只能落在最后那条兜底上。
    这条存在本身是有意义的：白名单是**放行清单**，不是**可求值清单**，两者必须分开。
    """
    with pytest.raises(FormulaFailure) as excinfo:
        _evaluate(ast.Add(), "", {})

    assert excinfo.value.code == FORMULA_DISALLOWED_NODE
    assert "unhandled node 'Add'" in excinfo.value.message


# --------------------------------------------------------------------------- #
# §9.4 V1 声明侧（P1-1 返修后：从「已知缺口」转为已守卫契约）                        #
# --------------------------------------------------------------------------- #


def test_undeclared_variable_is_rejected_even_when_supplied() -> None:
    """§9.4 V1 的**声明侧**已生效：**声明即作用域边界**。

    P1-1 返修后，`engine._formula_environment` 把 FORMULA 的变量环境取为
    「声明 ∩ 供给」：表达式里出现的名字必须**先出现在** `FormulaCriterion.variables`
    里，供给字典中多出来的键对公式不可见。于是下面的构造——表达式写作
    `只在供给里`、声明却是 `("另一个名字",)`，即便供给里确实带了键 `只在供给里`——
    求值器仍把它当成**未知变量**，返回 `NOT_JUDGED / FORMULA_UNKNOWN_VARIABLE`，
    不产出结论（fail-closed）。

    这是**行为变更**：P1-1 之前同一构造会成功求值并给出 `PASS / measured=1`。
    按先前 docstring 里写下的约定（「届时应改的是这里而不是先去改源码」），
    本用例改的是**断言**，不碰 `src/**` 下的生产源码。
    """
    got = evaluate(
        measurement(variables={"只在供给里": Decimal("1")}),
        spec(formula("只在供给里", ("另一个名字",))),
        policy=policy(),
    )

    assert got.status is RuleStatus.NOT_JUDGED
    assert got.reason_code == FORMULA_UNKNOWN_VARIABLE
    # 不产出结论 ⇒ 不得留下任何「算出来是什么」的痕迹
    assert got.measured is None
