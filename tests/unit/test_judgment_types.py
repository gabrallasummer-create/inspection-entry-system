"""`src.domain.judgment.types` 数据契约 —— 全部 fixture 为**合成**，未接真实标准值。

本文件与 `tests/unit/test_judgment_range.py` 同一份样式样板：文件头先列口径来源节号、
工厂函数集中在文件前段、每条判定断言打 `status / reason_code / exception_type / severity`
四项而不只打 `status`、行宽 100。

口径来源：`docs/reports/M4-a1-WorkBuddy实施范围.md`

* §4.5.2 —— criterion 是 8 个 dataclass 的**闭合联合**，`criterion_type` 无兜底默认；
* §4.7 —— `RuleStatus.PASS ⇔ exception_type is ExceptionType.OK`；
* §4.7.1 —— P1 身份由内容派生、P2b policy 不含 version / label 字段；
* §6 —— `reason_code` 的封闭导出 `REASON_CODES` 与归属表；
* §9.5 —— ENUM / BOOLEAN 共用同一份文本归一化。

约定（与同系列其他文件一致）：

* 所有标准值 / 检测值都是**合成假数**，字段名与 item 名统一带 `syn-` / `SYNTHETIC` 前缀。
* 断言一律打 `status / reason_code / exception_type / severity` 四项，不只打 `status`。
* 判定一律经 `engine.evaluate` 走完整前置链，不绕过前置链直接调 evaluator。
"""

from collections.abc import Mapping
from dataclasses import FrozenInstanceError
from decimal import Decimal
from enum import Enum
from types import MappingProxyType

import pytest

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment import types as judgment_types
from src.domain.judgment.engine import evaluate, evaluate_or_raise
from src.domain.judgment.evaluators import (
    exception_profile,
    is_point_interval,
    not_judged_exception,
    point_value,
)
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    DUPLICATE_RECORD,
    FORMULA_DISALLOWED_NODE,
    FORMULA_INVALID_EXPRESSION,
    FORMULA_NOT_FINITE,
    FORMULA_UNKNOWN_VARIABLE,
    GRADE_BAND_AMBIGUOUS,
    INTERNAL_LIMIT_VIOLATED,
    QUALIFIER_INDETERMINATE,
    QUALIFIER_WITH_UNCERTAINTY,
    REASON_CODES,
    RESULT_MISSING,
    SPEC_INCOMPLETE,
    SPEC_MISSING,
    SPEC_VERSION_AMBIGUOUS,
    UNCERTAINTY_INVALID,
    UNIT_DIMENSION_CONFLICT,
    UNIT_UNKNOWN,
    UNTRUSTED_VALUE_CODE,
    VALUE_UNRECOGNIZED,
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
    JudgmentType,
    Measurement,
    RangeCriterion,
    RuleStatus,
    Severity,
    SpecItem,
    SpecNotFoundError,
    StandardKind,
    UnilateralLower,
    UnilateralUpper,
    criterion_type,
    normalize_token,
    policy_digest,
)

#: 「未提供数值」哨兵。`value=None` 表示「原文在但解析不出数」，两者都归 `RESULT_MISSING`。
_UNSET = object()

#: 合成单位表：单位换算由用例显式注入，domain 不内置换算表（§8）。
_UNIT_TABLE: Mapping[str, Decimal] = {"mm": Decimal("1"), "kg": Decimal("1")}
_UNIT_DIMENSIONS: Mapping[str, str] = {"mm": "L", "kg": "M"}

#: 20 个 reason_code 常量与取值的逐条核对表（顺序必须与 `REASON_CODES` 一致）。
_REASON_CONSTANTS: tuple[tuple[str, str], ...] = (
    ("RESULT_MISSING", RESULT_MISSING),
    ("SPEC_MISSING", SPEC_MISSING),
    ("SPEC_INCOMPLETE", SPEC_INCOMPLETE),
    ("SPEC_VERSION_NOT_FOUND", "spec_version_not_found"),
    ("SPEC_VERSION_AMBIGUOUS", SPEC_VERSION_AMBIGUOUS),
    ("QUALIFIER_INDETERMINATE", QUALIFIER_INDETERMINATE),
    ("CUSTOMER_LIMIT_VIOLATED", CUSTOMER_LIMIT_VIOLATED),
    ("INTERNAL_LIMIT_VIOLATED", INTERNAL_LIMIT_VIOLATED),
    ("UNIT_UNKNOWN", UNIT_UNKNOWN),
    ("UNIT_DIMENSION_CONFLICT", UNIT_DIMENSION_CONFLICT),
    ("UNTRUSTED_VALUE_CODE", UNTRUSTED_VALUE_CODE),
    ("VALUE_UNRECOGNIZED", VALUE_UNRECOGNIZED),
    ("GRADE_BAND_AMBIGUOUS", GRADE_BAND_AMBIGUOUS),
    ("FORMULA_INVALID_EXPRESSION", FORMULA_INVALID_EXPRESSION),
    ("FORMULA_DISALLOWED_NODE", FORMULA_DISALLOWED_NODE),
    ("FORMULA_UNKNOWN_VARIABLE", FORMULA_UNKNOWN_VARIABLE),
    ("FORMULA_NOT_FINITE", FORMULA_NOT_FINITE),
    ("DUPLICATE_RECORD", DUPLICATE_RECORD),
    ("UNCERTAINTY_INVALID", UNCERTAINTY_INVALID),
    ("QUALIFIER_WITH_UNCERTAINTY", QUALIFIER_WITH_UNCERTAINTY),
)

#: `not_judged_exception` 只给这三个码分类（§6 归属表）。
#: 第三个码取 `ExceptionType.SPEC_NOT_FOUND` 的取值（它是异常分类，不是 reason_code 常量）。
_CLASSIFIED_NOT_JUDGED: frozenset[str] = frozenset(
    {RESULT_MISSING, UNTRUSTED_VALUE_CODE, ExceptionType.SPEC_NOT_FOUND.value}
)


# --------------------------------------------------------------------------- #
# fixture 工厂（合成；字段名通用，不绑定任何真实检测项）                          #
# --------------------------------------------------------------------------- #


def policy() -> JudgmentPolicy:
    """判定策略快照。合成值，单位表 / 维度表由本用例显式注入（§8）。"""
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal("0.20"),
        formula_precision=28,
        unit_table=_UNIT_TABLE,
        unit_dimensions=_UNIT_DIMENSIONS,
    )


def measurement(
    *,
    text: str = "25.0",
    value: object = _UNSET,
    qualifier: Qualifier = Qualifier.NONE,
    uncertainty: str | None = None,
    uncertainty_invalid: bool = False,
    unit: str = "mm",
    needs_review: bool = False,
    variables: Mapping[str, Decimal] | None = None,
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
            uncertainty_invalid=uncertainty_invalid,
        ),
        needs_review=needs_review,
        variables={} if variables is None else variables,
    )


def spec(
    criterion: Criterion,
    *,
    is_ctq: bool = False,
    standard: StandardKind = StandardKind.CUSTOMER,
    unit: str = "mm",
) -> SpecItem:
    """合成标准项。"""
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=standard,
        item_code="syn-code",
        item_name="SYNTHETIC sample",
        unit=unit,
        is_ctq=is_ctq,
        compare_target=CompareTarget.MEASURED,
        criterion=criterion,
    )


def closed_range(low: str, high: str) -> RangeCriterion:
    """`20~30` 形态：两端**闭合**（业务规则 §4，无比较符号的区间包含两端）。"""
    return RangeCriterion(low=Decimal(low), low_closed=True, high=Decimal(high), high_closed=True)


def bilateral(nominal: str, upper: str, lower: str) -> BilateralTolerance:
    """点名义值 + 双边偏差（偏差是**非负幅值**，§4.5.2 V1）。"""
    return BilateralTolerance(
        nominal=Decimal(nominal), upper_deviation=Decimal(upper), lower_deviation=Decimal(lower)
    )


def touching_bands() -> tuple[GradeBand, ...]:
    """两级相邻带：`[0,10]` 与 `[10,20]` 只共享端点 ⇒ V6 不拦，但测值落在 10 上会跨两带。"""
    return (
        GradeBand(grade="SYNTHETIC-A", low=Decimal("0"), high=Decimal("10")),
        GradeBand(grade="SYNTHETIC-B", low=Decimal("10"), high=Decimal("20")),
    )


def variable_env(name: str, value: str = "1") -> Mapping[str, Decimal]:
    """FORMULA 变量环境（唯一入口，N-1）：公式**不消费** `Measurement.numeric`。"""
    return MappingProxyType({name: Decimal(value)})


def formula_measure(expression: str) -> Measurement:
    """给一个公式准备「有变量环境但数值对象缺失」的实测输入。"""
    return Measurement(
        field_name="syn-field",
        raw_text=expression,
        numeric=NumericValue(raw_text=expression, value=None, unit="mm"),
        variables=variable_env("y"),
    )


# --------------------------------------------------------------------------- #
# §4.5.2 / 冻结性 / slots                                                      #
# --------------------------------------------------------------------------- #


def test_interval_is_frozen() -> None:
    with pytest.raises(FrozenInstanceError):
        Interval().low = Decimal("0")


def test_grade_band_is_frozen() -> None:
    band = GradeBand(grade="SYNTHETIC-A")
    with pytest.raises(FrozenInstanceError):
        band.grade = "SYNTHETIC-B"


def test_measurement_is_frozen() -> None:
    with pytest.raises(FrozenInstanceError):
        measurement().raw_text = "2.5E1"


def test_spec_item_is_frozen() -> None:
    with pytest.raises(FrozenInstanceError):
        spec(closed_range("20", "30")).is_ctq = True


def test_judgment_is_frozen() -> None:
    got = evaluate(measurement(text="25.0"), spec(closed_range("20", "30")), policy=policy())
    with pytest.raises(FrozenInstanceError):
        got.status = RuleStatus.FAIL


def test_judgment_policy_is_frozen() -> None:
    with pytest.raises(FrozenInstanceError):
        policy().formula_precision = 30


def test_frozen_violation_is_attribute_error_subclass() -> None:
    """`FrozenInstanceError` 是 `AttributeError` 子类 ⇒ 冻结与 slots 两条守卫可归一类断言。"""
    assert issubclass(FrozenInstanceError, AttributeError)


def test_interval_is_slotted() -> None:
    """`slots=True` ⇒ 类上只有声明过的槽，未声明的名字挂不上去。

    实测抛 `TypeError`：frozen + slots 的 `__setattr__` 对未声明名字落到 `super().__setattr__`，
    在当前 CPython 下以 `TypeError: super(type, obj) ...` 报出（不是 `AttributeError`）。
    「挂不上新属性」这个语义才是要钉的，异常类型只是 dataclass 生成代码的表现。
    """
    assert set(Interval.__slots__) == {"low", "low_closed", "high", "high_closed"}
    with pytest.raises(TypeError):
        Interval().not_declared = "x"


def test_measurement_is_slotted() -> None:
    assert set(Measurement.__slots__) == {
        "field_name",
        "raw_text",
        "numeric",
        "reported",
        "variables",
        "needs_review",
        "review_reasons",
    }
    with pytest.raises(TypeError):
        measurement().not_declared = "x"


def test_judgment_is_slotted() -> None:
    got = evaluate(measurement(text="25.0"), spec(closed_range("20", "30")), policy=policy())
    assert set(Judgment.__slots__) == {
        "spec_item_id",
        "spec_version",
        "policy_version",
        "standard_kind",
        "compare_target",
        "judgment_type",
        "is_ctq",
        "status",
        "measured",
        "measured_interval",
        "allowed_interval",
        "nominal",
        "deviation",
        "usl",
        "lsl",
        "exception_type",
        "severity",
        "reason_code",
        "reason",
    }
    with pytest.raises(TypeError):
        got.not_declared = "x"


def test_slotted_instance_has_no_instance_dict() -> None:
    """`slots=True` 的实例不背 `__dict__`；能随便写属性就说明退化成了普通类。"""
    with pytest.raises(AttributeError):
        _ = Interval().__dict__


# --------------------------------------------------------------------------- #
# §4.5.2：闭合联合 —— criterion_type 全覆盖且无兜底                             #
# --------------------------------------------------------------------------- #


def test_judgment_type_has_exactly_eight_members() -> None:
    assert len(list(JudgmentType)) == 8
    assert {member.value for member in JudgmentType} == {
        "bilateral_tolerance",
        "unilateral_upper",
        "unilateral_lower",
        "range",
        "enum",
        "grade",
        "boolean",
        "formula",
    }


@pytest.mark.parametrize(
    ("criterion", "expected"),
    [
        (BilateralTolerance(), JudgmentType.BILATERAL_TOLERANCE),
        (UnilateralUpper(usl=Decimal("30")), JudgmentType.UNILATERAL_UPPER),
        (UnilateralLower(lsl=Decimal("10")), JudgmentType.UNILATERAL_LOWER),
        (RangeCriterion(), JudgmentType.RANGE),
        (EnumCriterion(), JudgmentType.ENUM),
        (GradeCriterion(), JudgmentType.GRADE),
        (BooleanCriterion(), JudgmentType.BOOLEAN),
        (FormulaCriterion(expression="v + 1", variables=("v",)), JudgmentType.FORMULA),
    ],
)
def test_criterion_type_maps_all_eight_criteria(
    criterion: Criterion, expected: JudgmentType
) -> None:
    assert criterion_type(criterion) is expected


def test_criterion_type_covers_every_judgment_type() -> None:
    """8 个 criterion 的映射结果必须**恰好**覆盖 8 个判定类型（不留死角也不越界）。"""
    covered = {
        criterion_type(criterion)
        for criterion in (
            BilateralTolerance(),
            UnilateralUpper(usl=Decimal("30")),
            UnilateralLower(lsl=Decimal("10")),
            RangeCriterion(),
            EnumCriterion(),
            GradeCriterion(),
            BooleanCriterion(),
            FormulaCriterion(expression="v + 1", variables=("v",)),
        )
    }

    assert covered == set(JudgmentType)


class _UnknownCriterion:
    """伪装类型：只为验证 `criterion_type` 的兜底分支，不改被测模块任何源码。"""

    pass


def test_criterion_type_raises_type_error_for_unregistered_type() -> None:
    with pytest.raises(TypeError):
        criterion_type(_UnknownCriterion())


def test_criterion_type_is_closed_under_subclassing() -> None:
    """登记按 `type()` 精确匹配 ⇒ 派生类同样落到「未登记」分支。"""

    class _Derived(BilateralTolerance):
        pass

    with pytest.raises(TypeError):
        criterion_type(_Derived())


# --------------------------------------------------------------------------- #
# §6 / §4.7：reason_code 封闭导出                                              #
# --------------------------------------------------------------------------- #


def test_reason_codes_is_a_closed_tuple_of_twenty() -> None:
    assert isinstance(REASON_CODES, tuple)
    assert len(REASON_CODES) == 20  # 8 用户裁定 + 12 本单新增
    assert all(isinstance(code, str) and code for code in REASON_CODES)


def test_reason_codes_entries_are_unique() -> None:
    assert len(set(REASON_CODES)) == len(REASON_CODES)


def test_module_reason_code_constants_match_reason_codes() -> None:
    """逐条核对 20 个模块级常量：名字在、取值对、且都登记在 `REASON_CODES` 里。"""
    namespace = vars(judgment_types)

    for name, expected in _REASON_CONSTANTS:
        assert name in namespace
        assert namespace[name] == expected
        assert expected in REASON_CODES

    assert tuple(value for _, value in _REASON_CONSTANTS) == REASON_CODES


def test_module_has_no_unregistered_upper_case_string_constant() -> None:
    """模块层不得存在「未登记 reason_code」：任何大写常量串都必须落在封闭表内。"""
    stray = {
        name
        for name, value in vars(judgment_types).items()
        if name.isupper() and isinstance(value, str) and value not in REASON_CODES
    }

    assert stray == set()


# --------------------------------------------------------------------------- #
# §7.2：缺标准 / 多命中必须阻断                                                 #
# --------------------------------------------------------------------------- #


def test_spec_not_found_error_carries_registered_reason_code() -> None:
    with pytest.raises(SpecNotFoundError) as excinfo:
        evaluate_or_raise(
            measurement(text="25.0"),
            [],
            item_code="syn-code",
            standard_kind=StandardKind.CUSTOMER,
            policy=policy(),
        )

    got = excinfo.value
    assert got.reason_code == SPEC_MISSING
    assert got.reason_code in REASON_CODES
    assert got.standard_kind is StandardKind.CUSTOMER
    assert got.spec_version is None


def test_ambiguous_spec_items_raise_instead_of_picking_first() -> None:
    """同一 (检测项, 标准来源) 命中两条 SpecItem 是数据损坏，「取第一条」不许蒙过去。"""
    first = spec(closed_range("20", "30"))
    second = spec(closed_range("20", "35"))
    assert first.item_code == second.item_code
    assert first.standard_kind is second.standard_kind

    with pytest.raises(SpecNotFoundError) as excinfo:
        evaluate_or_raise(
            measurement(text="25.0"),
            [first, second],
            item_code="syn-code",
            standard_kind=StandardKind.CUSTOMER,
            policy=policy(),
        )

    got = excinfo.value
    assert got.reason_code == SPEC_MISSING
    assert got.spec_version == ""


# --------------------------------------------------------------------------- #
# §4.7：枚举取值与 `PASS ⇔ OK`                                                 #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "enum_cls",
    [
        JudgmentType,
        StandardKind,
        CompareTarget,
        RuleStatus,
        Severity,
        ExceptionType,
    ],
)
def test_enums_are_string_but_not_str_subclasses(enum_cls: type[Enum]) -> None:
    """枚举用 `class X(Enum)`（**不**继承 `str`），只有 `.value` 才是字符串。"""
    assert issubclass(enum_cls, Enum)
    assert not issubclass(enum_cls, str)
    assert all(isinstance(member.value, str) for member in enum_cls)
    assert all(isinstance(member, enum_cls) and not isinstance(member, str) for member in enum_cls)


def test_rule_status_values_are_the_four_verdicts() -> None:
    assert [status.value for status in RuleStatus] == [
        "pass",
        "fail",
        "indeterminate",
        "not_judged",
    ]
    # 枚举成员本身不是字符串（只有 `.value` 是），故用 `!=` 而非 `is not` 鉴别
    assert RuleStatus.PASS != "pass"


def test_exception_types_are_the_nine_categories_including_ok() -> None:
    assert [item.value for item in ExceptionType] == [
        "ok",
        "minor_deviation",
        "major_deviation",
        "critical_ctq",
        "missing",
        "unit_mismatch",
        "untrusted_value",
        "duplicate",
        "spec_not_found",
    ]


def test_pass_status_always_maps_to_ok_with_info_severity() -> None:
    exception_type, severity = exception_profile(RuleStatus.PASS)

    assert exception_type is ExceptionType.OK
    assert severity is Severity.INFO


def test_not_judged_exception_classifies_exactly_three_codes() -> None:
    """§6 归属表：`not_judged_exception` 只对 3 个码给分类，其余一律 `None`。"""
    for code in REASON_CODES:
        got = not_judged_exception(code)
        if code in _CLASSIFIED_NOT_JUDGED:
            assert got is not None
            assert got is not ExceptionType.OK
        else:
            assert got is None

    assert not_judged_exception(None) is None
    assert not_judged_exception("") is None


def test_no_reason_code_yields_ok_exception_type() -> None:
    """双向断言的另一半：除 `RuleStatus.PASS` 外任何 `reason_code` 都不得得到 `OK`。

    §4.7 的不变量是 `RuleStatus.PASS ⇔ exception_type is ExceptionType.OK`，
    即 `OK` 只能由 PASS 产生；某条 NOT_JUDGED 若落到 `OK`，等于凭空编出一个合格结论。
    """
    for code in REASON_CODES:
        exception_type, severity = exception_profile(RuleStatus.NOT_JUDGED, code)
        assert exception_type is not ExceptionType.OK
        assert severity is Severity.INFO

    exception_type, severity = exception_profile(RuleStatus.INDETERMINATE)
    assert exception_type is not ExceptionType.OK
    assert severity is Severity.INFO


# --------------------------------------------------------------------------- #
# §6 归属表：`FAIL` 分支的显式覆盖（engine 层先定好再传进来）                      #
# --------------------------------------------------------------------------- #


def test_fail_branch_honours_an_explicit_exception_type_and_severity() -> None:
    """`FAIL` 且调用方显式指定了 `exception_type` / `severity` ⇒ 照单接收，不做「算出来」。"""
    exception_type, severity = exception_profile(
        RuleStatus.FAIL,
        reason_code=UNIT_DIMENSION_CONFLICT,
        exception_type=ExceptionType.UNIT_MISMATCH,
        severity=Severity.CRITICAL,
    )

    assert exception_type is ExceptionType.UNIT_MISMATCH
    # 显式给了 severity 就用显式的，不看 `reason_code`
    assert severity is Severity.CRITICAL


def test_fail_branch_falls_back_to_major_deviation_without_an_explicit_type() -> None:
    """`FAIL` 的兜底：既无显式 `exception_type` 也无显式 `severity` ⇒ `MAJOR_DEVIATION / MAJOR`。

    这两条合起来是「显式覆盖」的完整契约：**给了就听给的，没给才用默认**；
    只留一条的话，无法区分「显式传了 CRITICAL」与「默认就是 CRITICAL」这两种实现。
    """
    exception_type, severity = exception_profile(
        RuleStatus.FAIL, reason_code=UNIT_DIMENSION_CONFLICT
    )

    assert exception_type is ExceptionType.MAJOR_DEVIATION
    # `severity=None` 兜底到 MAJOR（不是从 reason_code 推）
    assert severity is Severity.MAJOR


# --------------------------------------------------------------------------- #
# §9.5：文本归一化（ENUM / BOOLEAN 共用同一份）                                 #
# --------------------------------------------------------------------------- #


def test_normalize_token_folds_fullwidth_to_halfwidth() -> None:
    assert normalize_token("ＡＢＣ１２３") == "abc123"
    assert normalize_token("２５．０") == "25.0"
    assert normalize_token("Ａ２０３") == "a203"


def test_normalize_token_strips_leading_and_trailing_whitespace_only() -> None:
    assert normalize_token("  \tＡＢ\n") == "ab"
    assert normalize_token("　ＡＢ　") == "ab"  # 全角空格 NFKC 后仍是空白，可被 strip 去掉
    # 中段空白不折叠：归一化只做「NFKC + 去首尾空白 + casefold」
    assert normalize_token("合　格") == "合 格"


def test_normalize_token_casefolds_instead_of_lower_casing() -> None:
    """`casefold()` 比 `lower()` 更激进（专为无大小写比较设计）：大写 S 折叠成 `ss`。"""
    assert normalize_token("GRADE-LEVEL") == "grade-level"
    assert normalize_token("ẞ") == "ss"
    assert normalize_token("STRASSE") == "strasse"
    assert normalize_token(" MiXeD ") == "mixed"


# --------------------------------------------------------------------------- #
# 输入投影：`Measurement.variables` 与 `Interval` 的无界端                       #
# --------------------------------------------------------------------------- #


def test_measurement_variables_default_is_an_empty_immutable_mapping() -> None:
    # 取 dataclass 的**默认**（不走本文件的工厂，工厂的 `variables` 可显式替换）
    got = Measurement(field_name="syn-field", raw_text="25.0").variables

    assert isinstance(got, Mapping)
    assert len(got) == 0
    assert dict(got) == {}
    assert got == {}
    with pytest.raises(TypeError):
        got["syn-x"] = Decimal("1")
    assert len(measurement(text="25.0").variables) == 0


def test_measurement_variables_default_is_not_shared_between_instances() -> None:
    """默认走 `default_factory` ⇒ 两个实例的默认映射**不是同一对象**（写不坏别人的默认值）。"""
    first = measurement(text="25.0")
    second = measurement(text="26.0")

    assert first.variables is not second.variables
    assert first.variables == second.variables

    third = Measurement(field_name="syn-a", raw_text="1")
    fourth = Measurement(field_name="syn-b", raw_text="2")
    assert third.variables is not fourth.variables
    assert third.variables == fourth.variables


def test_interval_none_bounds_mean_infinity_not_zero() -> None:
    """`low=None` / `high=None` 表示 ±∞；它们**不是** 0，也不退化成点区间。"""
    unbounded = Interval()

    assert unbounded.low is None
    assert unbounded.high is None
    assert unbounded == Interval(low=None, low_closed=True, high=None, high_closed=True)
    assert unbounded != Interval(
        low=Decimal("0"), low_closed=True, high=Decimal("0"), high_closed=True
    )
    assert point_value(unbounded) is None
    assert is_point_interval(unbounded) is False


def test_formula_criterion_default_allowed_interval_is_unbounded() -> None:
    """`FormulaCriterion.allowed` 默认两端为 `None` ⇒ 全实数轴，而不是 `[0, 0]`。"""
    criterion = FormulaCriterion(expression="v + 1", variables=("v",))

    assert criterion.allowed == Interval()
    assert criterion.allowed.low is None and criterion.allowed.high is None


def test_single_sided_upper_criterion_leaves_low_unbounded() -> None:
    upper = UnilateralUpper(usl=Decimal("30"))

    assert upper.usl == Decimal("30")
    assert upper.closed is True


# --------------------------------------------------------------------------- #
# §6 / §7：经前置链的封闭表守卫与双向不变量                                      #
# --------------------------------------------------------------------------- #


def _sweep_inputs() -> list[tuple[str, Measurement, SpecItem]]:
    """跑一遍前置链 + 8 类语义，返回（场景名, 实测, 标准项）。全场景合成，不接真实标准值。"""
    return [
        ("s01_pass", measurement(text="25.0"), spec(closed_range("20", "30"))),
        ("s02_fail_non_ctq", measurement(text="31.0"), spec(closed_range("20", "30"))),
        ("s03_fail_ctq", measurement(text="31.0"), spec(closed_range("20", "30"), is_ctq=True)),
        (
            "s04_fail_internal",
            measurement(text="31.0"),
            spec(closed_range("20", "30"), standard=StandardKind.INTERNAL),
        ),
        (
            "s05_fail_minor_band",
            measurement(text="101.1"),
            spec(bilateral("100", "1", "1")),
        ),
        (
            "s06_fail_major_band",
            measurement(text="102.0"),
            spec(bilateral("100", "1", "1")),
        ),
        (
            "s07_indeterminate",
            measurement(text="25.0", qualifier=Qualifier.GT),
            spec(closed_range("20", "30")),
        ),
        ("s08_missing", measurement(text="", value=None), spec(closed_range("20", "30"))),
        (
            "s09_untrusted",
            measurement(text="25.0", needs_review=True),
            spec(closed_range("20", "30")),
        ),
        ("s10_spec_incomplete", measurement(text="25.0"), spec(UnilateralUpper(usl=None))),
        (
            "s11_unit_unknown",
            measurement(text="25.0", unit="syn-unknown"),
            spec(closed_range("20", "30")),
        ),
        (
            "s12_dimension_conflict",
            measurement(text="25.0", unit="kg"),
            spec(closed_range("20", "30")),
        ),
        (
            "s13_uncertainty_invalid",
            measurement(text="25.0", uncertainty="0.1", uncertainty_invalid=True),
            spec(closed_range("20", "30")),
        ),
        (
            "s14_qualifier_with_uncertainty",
            measurement(text="25.0", qualifier=Qualifier.GT, uncertainty="0.1"),
            spec(closed_range("20", "30")),
        ),
        (
            "s15_value_unrecognized",
            measurement(text="SYNTHETIC-other", value=None),
            spec(BooleanCriterion(true_tokens=("yes",), false_tokens=("no",), expected=True)),
        ),
        (
            "s16_grade_band_ambiguous",
            measurement(text="10.0"),
            spec(GradeCriterion(bands=touching_bands(), allowed=("SYNTHETIC-A",))),
        ),
        (
            "s17_formula_invalid_expression",
            formula_measure("1 +"),
            spec(FormulaCriterion(expression="1 +", variables=("y",))),
        ),
        (
            "s18_formula_unknown_variable",
            formula_measure("1"),
            spec(FormulaCriterion(expression="x + 1", variables=("x",))),
        ),
        (
            "s19_formula_disallowed_node",
            formula_measure("1"),
            spec(FormulaCriterion(expression="[1, 2]", variables=("y",))),
        ),
        (
            "s20_formula_not_finite",
            formula_measure("1"),
            spec(FormulaCriterion(expression="1 / 0", variables=("y",))),
        ),
    ]


def _sweep() -> list[tuple[str, Judgment]]:
    return [(name, evaluate(one, item, policy=policy())) for name, one, item in _sweep_inputs()]


def test_sweep_is_not_degenerate() -> None:
    outcomes = _sweep()

    assert len(outcomes) == 20
    assert len({name for name, _ in outcomes}) == 20


def test_no_unregistered_reason_code_leaks_into_judgments() -> None:
    """封闭表守卫生效：任何 `Judgment.reason_code` 的取值都必须在 `REASON_CODES` 内。"""
    observed: set[str] = set()
    for _, got in _sweep():
        if got.reason_code is not None:
            assert got.reason_code in REASON_CODES
            observed.add(got.reason_code)

    # 20 个场景实际铺出 16 个不同的码（另有 `spec_missing` 走 raise 路径，见前一条用例）
    assert len(observed) >= 16


def test_sweep_covers_the_expected_code_set() -> None:
    """场景表必须真覆盖到各类码（退化成「全 result_missing」的扫描不算守卫）。"""
    observed = {got.reason_code for _, got in _sweep() if got.reason_code is not None}

    assert observed == {
        "customer_limit_violated",
        "internal_limit_violated",
        "qualifier_indeterminate",
        "result_missing",
        "untrusted_value",
        "spec_incomplete",
        "unit_unknown",
        "unit_dimension_conflict",
        "uncertainty_invalid",
        "qualifier_with_uncertainty",
        "value_unrecognized",
        "grade_band_ambiguous",
        FORMULA_INVALID_EXPRESSION,
        FORMULA_UNKNOWN_VARIABLE,
        FORMULA_DISALLOWED_NODE,
        FORMULA_NOT_FINITE,
    }


def test_pass_status_is_exactly_the_ok_exception_in_the_sweep() -> None:
    """§4.7 不变量经前置链双向成立：`PASS ⇔ OK`。"""
    for name, got in _sweep():
        if got.status is RuleStatus.PASS:
            assert name == "s01_pass"
            assert got.exception_type is ExceptionType.OK
            assert got.severity is Severity.INFO
            assert got.reason_code is None
        else:
            assert got.exception_type is not ExceptionType.OK


def test_indeterminate_and_not_judged_never_claim_ok() -> None:
    for _, got in _sweep():
        if got.status in (RuleStatus.INDETERMINATE, RuleStatus.NOT_JUDGED):
            assert got.severity is Severity.INFO
            assert got.exception_type is not ExceptionType.OK


def test_same_inputs_produce_identical_judgments() -> None:
    """§4.7.1 P5：`reason` 不得夹带时间戳 / 无序集合 ⇒ 同输入两次结果逐字段相等。"""
    for name, one, item in _sweep_inputs():
        first = evaluate(one, item, policy=policy())
        second = evaluate(one, item, policy=policy())

        assert first == second
        assert first.reason == second.reason
        assert first.status is second.status
        assert first.reason_code == second.reason_code
        assert first.exception_type == second.exception_type
        assert first.severity == second.severity
        assert first.policy_version == second.policy_version == policy_digest(policy())
        assert name.startswith("s")


def test_synthetic_fixtures_never_carry_real_identity() -> None:
    """合成守卫：本文件的标准项标识一律 `syn-` / `SYNTHETIC` 前缀，不绑任何真实对象。"""
    item = spec(closed_range("20", "30"))

    assert item.spec_item_id.startswith("syn-")
    assert item.item_code.startswith("syn-")
    assert item.item_name.startswith("SYNTHETIC")
    assert item.spec_version.startswith("syn-")
    assert measurement(text="25.0").field_name.startswith("syn-")
    assert policy().formula_precision == 28
