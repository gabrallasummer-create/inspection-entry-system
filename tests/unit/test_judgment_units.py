"""单位处理与「换算到标准单位之后」的判定（§7 第 5/6 步 + §8）。

本文件与 `tests/unit/` 下 `test_judgment_*.py` 其余文件（限定符 / 双边 / 单边 / 枚举 /
外观 / 布尔 / 公式 / 版本 / 聚合 / policy / criterion）同系列，沿用 `test_judgment_range.py`
的写法与命名。

口径来源：`docs/reports/M4-a1-WorkBuddy实施范围.md` §8（单位处理）、§7 第 6 步
（D-6：单位已知但维度不同 = 真实缺陷 ⇒ `FAIL`）、§6（`UNIT_UNKNOWN` ⇒ `NOT_JUDGED`）、
§12.2 测试矩阵（`test_judgment_units` 行）。

约定（与同系列其他文件一致）：

* 所有标准值 / 检测值 / 单位名都是**合成**的（`syn-*` 前缀），不接任何真实单位体系（§15-1）。
* 断言一律打 `status / reason_code / exception_type / severity` 四项，不只打 `status`。
* 判定一律经 `engine.evaluate` 走完整前置链，不绕过前置链直接调 evaluator。
* `mm` / `cm` / `kg` 只是**通用长度/质量代号**（沿用 `units.py` 内置口径），
  本文件里的全部数值都是合成假值。
* 行宽 100，`ruff format` 已跑过。
"""

from decimal import Decimal

import pytest

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.extraction.units import REASON_INCOMPATIBLE_UNITS, try_convert
from src.domain.judgment.engine import evaluate
from src.domain.judgment.evaluators import incompatible_unit_reason
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    UNIT_DIMENSION_CONFLICT,
    UNIT_UNKNOWN,
    CompareTarget,
    ExceptionType,
    Interval,
    JudgmentPolicy,
    Measurement,
    RangeCriterion,
    Severity,
    SpecItem,
    StandardKind,
)

_UNSET = object()

#: 「未提供数值」哨兵：与「解析出 0」区分开，见 `measurement()` 注释。
_MISSING = object()


# --------------------------------------------------------------------------- #
# fixture 工厂（合成；字段名通用，不绑定任何真实检测项）                          #
# --------------------------------------------------------------------------- #


def policy(
    *,
    table: dict[str, Decimal] | None = None,
    dimensions: dict[str, str] | None = None,
    inject: bool = True,
) -> JudgmentPolicy:
    """判定策略快照。单位表 / 维度表**由本用例显式注入**，domain 不内置换算表（§8）。

    默认注入 `mm` / `cm`（同维度 `L`）与 `kg`（维度 `M`），供「维度冲突 ⇒ FAIL」造反例。
    `inject=False` 表示本用例**一个表都没注入**（⇒ `unit_table=None` / `unit_dimensions=None`，
    此时 `units.py` 退回内置表），与「注入了表但表里没有某个单位」是两件事。
    """
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal("0.20"),
        formula_precision=28,
        unit_table={"mm": Decimal("1"), "cm": Decimal("10"), "kg": Decimal("1")}
        if (inject and table is None)
        else table,
        unit_dimensions={"mm": "L", "cm": "L", "kg": "M"}
        if (inject and dimensions is None)
        else dimensions,
    )


def measurement(
    *,
    text: str = "250.0",
    value: object = _UNSET,
    unit: str = "mm",
    qualifier: Qualifier = Qualifier.NONE,
    uncertainty: str | None = None,
) -> Measurement:
    """合成实测输入。默认形态是**点区间**（`qualifier=NONE` 且无不确定度）。

    关键字传参是刻意的：`text`（原文）与 `value`（解析值）分叉时极易写错位置参数，
    而「原文在、解析值缺失」正是 `RESULT_MISSING` 的断言场景。
    """
    if value is _UNSET:
        parsed: Decimal | None = Decimal(text)
    elif value is None or value is _MISSING:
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


def spec(criterion: RangeCriterion, *, unit: str | None = "mm", is_ctq: bool = False) -> SpecItem:
    """合成标准项。`unit=None` 表示标准未填写单位 ⇒ 前置链第 6 步整步跳过。

    `is_ctq=True` 供「CTQ 的维度冲突」用例用：`_fail` 依 `spec.is_ctq` 分叉，
    非 CTQ 走 `UNIT_MISMATCH / MAJOR`，CTQ 必须走 `CRITICAL_CTQ / CRITICAL`。
    """
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=StandardKind.CUSTOMER,
        item_code="syn-code",
        item_name="SYNTHETIC width",
        unit=unit,
        is_ctq=is_ctq,
        compare_target=CompareTarget.MEASURED,
        criterion=criterion,
    )


def closed_range(low: str, high: str) -> RangeCriterion:
    """`0~100` 形态：两端**闭合**（业务规则 §4，无比较符号的区间包含两端）。"""
    return RangeCriterion(low=Decimal(low), low_closed=True, high=Decimal(high), high_closed=True)


# --------------------------------------------------------------------------- #
# §8 / §7 第 6 步：同维度可换算                                                  #
# --------------------------------------------------------------------------- #


def test_same_dimension_is_convertible_and_measured_is_in_standard_unit() -> None:
    """`250.0 mm` 对标准单位 `cm`：判定必须**换算后**进行。"""
    got = evaluate(
        measurement(text="250.0", unit="mm"),
        spec(closed_range("0", "100"), unit="cm"),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO
    # 换算到标准单位之后的值（§8：判定结果里的 `measured` 一律是标准单位下的值）
    assert got.measured == Decimal("25")
    assert got.measured_interval == Interval(
        low=Decimal("25.00"), low_closed=True, high=Decimal("25.00"), high_closed=True
    )


def test_measured_equals_the_try_convert_output_directly() -> None:
    """`Judgment.measured` 与 `units.try_convert` 的结果同源（不各算一份）。"""
    got = evaluate(
        measurement(text="250.0", unit="mm"),
        spec(closed_range("0", "100"), unit="cm"),
        policy=policy(),
    )
    direct = try_convert(
        Decimal("250.0"), "mm", "cm", table=policy().unit_table, dimensions=policy().unit_dimensions
    )

    assert direct.ok is True
    assert got.measured == direct.value


def test_conversion_to_the_same_unit_is_identity() -> None:
    """同单位换算：既不算错也不报错，原值直接过（不缩放、不重排指数）。"""
    got = evaluate(
        measurement(text="250.0", unit="cm"),
        spec(closed_range("200", "300"), unit="cm"),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.measured == Decimal("250.0")
    assert got.measured_interval == Interval(
        low=Decimal("250.0"), low_closed=True, high=Decimal("250.0"), high_closed=True
    )


def test_reading_that_only_fits_after_conversion_is_pass_not_fail() -> None:
    """反证：不换算会误判。合成值 `9.9 mm` 对标准 `[0,100] cm` 只有在换算后才落区间内。"""
    got = evaluate(
        measurement(text="9.9", unit="mm"),
        spec(closed_range("0", "100"), unit="cm"),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.measured == Decimal("0.99")


# --------------------------------------------------------------------------- #
# §7 第 6 步 / D-6：单位无法校验 vs 维度冲突                                     #
# --------------------------------------------------------------------------- #


def test_unknown_unit_is_not_judged_not_pass() -> None:
    """单位未知 = 我们不足以判断 ⇒ `NOT_JUDGED`（不是「放行」也不是「不合格」）。"""
    got = evaluate(
        measurement(text="250.0", unit="syn-unknown"),
        spec(closed_range("0", "100"), unit="cm"),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == UNIT_UNKNOWN
    assert got.exception_type is None  # 「不可校验」不进异常分类（§6 归属表）
    assert got.severity is Severity.INFO


def test_unknown_target_unit_is_not_judged() -> None:
    """反向：源单位已知、目标单位未知，同样归 `UNIT_UNKNOWN`。"""
    got = evaluate(
        measurement(text="250.0", unit="mm"),
        spec(closed_range("0", "100"), unit="syn-furlong"),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == UNIT_UNKNOWN
    assert got.severity is Severity.INFO


def test_dimension_conflict_is_fail_not_indeterminate() -> None:
    """单位已知但维度不同 = **真实缺陷**（D-6 / §7 第 6 步）⇒ FAIL，不是不可判定。"""
    got = evaluate(
        measurement(text="250.0", unit="kg"),
        spec(closed_range("0", "100"), unit="mm"),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == UNIT_DIMENSION_CONFLICT
    assert got.exception_type is ExceptionType.UNIT_MISMATCH
    assert got.severity is Severity.MAJOR


def test_dimension_conflict_is_not_validated() -> None:
    """维度冲突**不算** `not_validated`：`UnitConversion.not_validated` 只覆盖「未知」。"""
    conversion = try_convert(
        Decimal("250.0"),
        "kg",
        "mm",
        table={"mm": Decimal("1"), "cm": Decimal("10"), "kg": Decimal("1")},
        dimensions={"mm": "L", "cm": "L", "kg": "M"},
    )

    assert conversion.ok is False
    assert conversion.not_validated is False


def test_no_injected_table_is_not_validated() -> None:
    """未注入单位表（`unit_table=None`）⇒ 退回 `units.py` 内置表（只有 mm/cm/m/um/inch），

    此时**注入之外的单位名**即「未知」；`syn-bar` 不在内置表里 ⇒
    `not_validated` ⇒ `NOT_JUDGED / UNIT_UNKNOWN`（§8：domain 不内置真实换算表）。
    """
    got = evaluate(
        measurement(text="250.0", unit="syn-bar"),
        spec(closed_range("0", "100"), unit="mm"),
        policy=policy(inject=False),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == UNIT_UNKNOWN
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_injected_table_replaces_the_builtin_not_merges_into_it() -> None:
    """注入的表**替换**内置表（§8）：注入表里没有 `mm` / `cm` 时它们也一并变未知。"""
    got = evaluate(
        measurement(text="250.0", unit="syn-tick"),
        spec(closed_range("0", "100"), unit="cm"),
        policy=policy(table={"syn-tick": Decimal("3")}, dimensions={"syn-tick": "L"}),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == UNIT_UNKNOWN


def test_known_unit_without_declared_dimension_is_not_validated() -> None:
    """单位在表里但维度表缺失（注入方只给了表没给维度）⇒ `not_validated` ⇒ `UNIT_UNKNOWN`。

    二者不分 ⇒ 会把「没人声明量纲」误 blame 成「读数是错的」。
    """
    got = evaluate(
        measurement(text="250.0", unit="syn-u"),
        spec(closed_range("0", "100"), unit="mm"),
        policy=policy(table={"syn-u": Decimal("3")}, dimensions=None),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == UNIT_UNKNOWN
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# §7 第 6 步的两种跳过 / 缩放                                                    #
# --------------------------------------------------------------------------- #


def test_spec_unit_none_skips_conversion_entirely() -> None:
    """标准未填单位 ⇒ 不做换算，`measured` 仍是**原文读数**（不是 0、不是猜的单位）。"""
    got = evaluate(
        measurement(text="250.0", unit="mm"),
        spec(closed_range("200", "300"), unit=None),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.measured == Decimal("250.0")
    assert got.measured_interval == Interval(
        low=Decimal("250.0"), low_closed=True, high=Decimal("250.0"), high_closed=True
    )


def test_uncertainty_scales_together_with_the_reading() -> None:
    """限定不确定度的非点区间随缩放一起走：限定的不确定度部分同样按因子缩放。"""
    got = evaluate(
        measurement(text="250.0", unit="mm", uncertainty="0.5"),
        spec(closed_range("0", "100"), unit="cm"),
        policy=policy(),
    )

    assert got.status.value == "pass"
    # 非点区间 ⇒ `measured` 为 `None`，只有 `measured_interval` 有内容
    assert got.measured is None
    assert got.measured_interval == Interval(
        low=Decimal("24.95"), low_closed=True, high=Decimal("25.05"), high_closed=True
    )


def test_zero_reading_is_rescaled_by_the_unit_definition() -> None:
    """读数恰为 0 时**照样按单位定义缩放**：0 是所有单位制的公共原点。

    P1-2 返修后，缩放因子由**单位定义**得出（`convert(Decimal("1"), 源, 目标)`），
    而不是用「换算后读数 / 原读数」反推。反推这一种取法在读数 = 0 处是 0/0 无定义，
    旧实现为了绕开它，拿「读数 != 0」当判据，读数为 0 时**整段跳过缩放**
    ——连带把 ±不确定度也留在原单位里。

    0 的特殊性只在**读数**上，不在**因子**上：因子取自 `units.py` 的换算表，
    在 0 处完全有定义（1 cm = 10 mm 就是 10）。故这里两个子场景一起断言：

    * 点区间 `[0, 0]`：缩放后仍是 `[0, 0]`（0 是公共原点），与旧结果一致，不是合格的
      判别场景——这也是本用例在 P1-2 修复前后都绿、从而长期掩盖缺陷的原因；
    * 带不确定度的 `0 ± 1 cm` → mm：区间必须整体按因子 10 缩放到 `[-10, 10]`，
      而不是停留在 `[-1, 1]`。**真正承重的是这一条**。

    口径对齐说明：带不确定度的子场景与 `tests/unit/test_judgment_rework_p1.py` 的
    `test_p1_2_zero_reading_uncertainty_is_rescaled_across_units` 同源（同一处缺陷、
    同一口径）；那里是返修期新立的回归守卫，这里是既有文件里对同一行为的口径对齐，
    两者并存不是冗余：本文件守的是「本单元 scale 路径不变坏」，
    新文件守的是「P1-2 这处缺陷不再回来」。
    """
    got = evaluate(
        measurement(text="0.0", unit="mm"),
        spec(closed_range("0", "100"), unit="cm"),
        policy=policy(),
    )

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.severity is Severity.INFO
    assert got.measured == Decimal("0.0")
    # 0 是公共原点：点区间缩放后仍是 [0, 0]，这一格区分不出新旧实现
    assert got.measured_interval == Interval(
        low=Decimal("0.0"), low_closed=True, high=Decimal("0.0"), high_closed=True
    )

    # 承重子场景：不确定度的量纲随读数一起缩放 ⇒ [0±1] cm = [-10, 10] mm
    scaled = evaluate(
        measurement(text="0", unit="cm", uncertainty="1"),
        spec(closed_range("-1000", "1000"), unit="mm"),
        policy=policy(),
    )

    assert scaled.measured is None
    assert scaled.measured_interval == Interval(
        low=Decimal("-10"), low_closed=True, high=Decimal("10"), high_closed=True
    )


def test_unparsable_reading_is_result_missing_before_any_unit_step() -> None:
    """前置链顺序：第 1 步「被比较值缺失」先于第 6 步单位换算 ⇒ 不给单位以插嘴机会。"""
    got = evaluate(
        measurement(text="-", value=None, unit="syn-unknown"),
        spec(closed_range("0", "100"), unit="cm"),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == "result_missing"
    assert got.exception_type is ExceptionType.MISSING
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# 命中口径复核（换算写错会在这里露出来）                                          #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("read", "read_unit", "std_unit", "expected"),
    [
        ("250.0", "mm", "cm", "pass"),
        ("9.9", "mm", "cm", "pass"),
        ("100.0", "mm", "cm", "pass"),
        ("25.0", "cm", "mm", "fail"),
        ("30.1", "cm", "mm", "fail"),
        ("250.0", "kg", "mm", "fail"),
        ("250.0", "syn-unknown", "cm", "not_judged"),
    ],
)
def test_unit_table_sweep(read: str, read_unit: str, std_unit: str, expected: str) -> None:
    got = evaluate(
        measurement(text=read, unit=read_unit),
        spec(closed_range("0", "100"), unit=std_unit),
        policy=policy(),
    )

    assert got.status.value == expected


def test_failing_conversion_keeps_the_raw_reason_text() -> None:
    """维度冲突的 `reason` 必须指名是哪个单位对不上（可审计、可回改）。"""
    got = evaluate(
        measurement(text="250.0", unit="kg"),
        spec(closed_range("0", "100"), unit="mm"),
        policy=policy(),
    )

    assert got.reason_code == UNIT_DIMENSION_CONFLICT
    assert got.reason == "维度冲突：kg 与 mm 不可比"
    assert "kg" in got.reason and "mm" in got.reason


def test_passing_conversion_reports_violation_code_of_the_standard_source() -> None:
    """单位没问题 ⇒ 结论回到正常的超差码，不残留单位码。"""
    got = evaluate(
        measurement(text="250.0", unit="mm"),
        spec(closed_range("0", "10"), unit="cm"),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR
    assert got.measured == Decimal("25.00")


def test_dimension_conflict_on_a_ctq_spec_is_critical_not_major() -> None:
    """同一份维度冲突，标准项标记为 CTQ ⇒ 严重度**必须**升到 `CRITICAL_CTQ / CRITICAL`。

    `_fail` 是 `FAIL` 的唯一出口，它按 `spec.is_ctq` 二选一；非 CTQ 那条路径
    （`UNIT_MISMATCH / MAJOR`）已由 `test_dimension_conflict_is_fail_not_indeterminate` 覆盖，
    本用例锁的是另一条。只看 `status == "fail"` 看不出差别，必须打 `exception_type` 与 `severity`。
    """
    got = evaluate(
        measurement(text="250.0", unit="kg"),
        spec(closed_range("0", "100"), unit="mm", is_ctq=True),
        policy=policy(),
    )

    assert got.status.value == "fail"
    assert got.reason_code == UNIT_DIMENSION_CONFLICT
    assert got.exception_type is ExceptionType.CRITICAL_CTQ
    assert got.severity is Severity.CRITICAL
    # CTQ 的 `FAIL` 还要在记录级聚合里产生 veto（`rollup_record` 的 `ctq_veto`），
    # 这里先验证判定级那一半确实带上了 CTQ 身份
    assert got.is_ctq is True


def test_incompatible_unit_reason_distinguishes_defect_from_indeterminacy() -> None:
    """维度冲突与「不可判定」是两种失败原因，不得共用一个判定。

    换算失败的 `reason` 里只有「维度冲突」那一种指向**真实缺陷**（须 `FAIL`）；
    其余（未知单位 / 未校验）指向**我们不足以判断**（须 `NOT_JUDGED`）。本用例是这个
    二分的守门人：把两者反过来写会让 `FAIL` 与 `NOT_JUDGED` 共用出口，属于真实缺陷。
    """
    assert incompatible_unit_reason(REASON_INCOMPATIBLE_UNITS) is True
    assert incompatible_unit_reason("syn-other-conversion-failure") is False
    assert incompatible_unit_reason("") is False
