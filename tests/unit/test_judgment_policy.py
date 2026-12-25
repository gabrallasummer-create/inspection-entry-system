"""`JudgmentPolicy` / `policy_digest`（§4.7.1 P1–P5）—— 全部 fixture 为**合成**，未接真实标准值。

本文件与 `tests/unit/test_judgment_range.py` 同一份样式样板：文件头先列口径来源节号、
工厂函数集中在文件前段、每条判定断言打 `status / reason_code / exception_type / severity`
四项而不只打 `status`、行宽 100。

口径来源：`docs/reports/M4-a1-WorkBuddy实施范围.md` §4.7.1

* P1 —— 身份由**内容**派生（`policy_digest`），policy 上不存 version / label；
* P2b —— `JudgmentPolicy` 恰好四个字段，没有 `version` / `label` 可写（脱钩在结构上不可能）；
* P3 —— 键序变化而内容相同 ⇒ digest **不变**（规范化必须稳定排序）；
* P4 —— 同一输入两次求值必须**完全**相等（含 `reason` 文本、含 `policy_version`）；
* P5 —— `reason` 不含时间戳 / 无序集合，可重现性不被运行环境破坏。

约定（与同系列其他文件一致）：

* 所有标准值 / 检测值都是**合成假数**，字段名与 item 名统一带 `syn-` / `SYNTHETIC` 前缀。
* 断言一律打 `status / reason_code / exception_type / severity` 四项，不只打 `status`。
* 判定一律经 `engine.evaluate` 走完整前置链，不绕过前置链直接调 evaluator。
"""

from collections.abc import Mapping
from dataclasses import MISSING, fields
from decimal import Decimal

import pytest

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment.engine import evaluate
from src.domain.judgment.types import (
    BilateralTolerance,
    CompareTarget,
    ExceptionType,
    Interval,
    Judgment,
    JudgmentPolicy,
    Measurement,
    RangeCriterion,
    Severity,
    SpecItem,
    StandardKind,
    policy_digest,
)

#: 合成单位表：`mm` / `cm` 同维度（`L`），`kg` 是另一维度（`M`），供维度冲突造反例（§8）。
_UNIT_TABLE: Mapping[str, Decimal] = {"mm": Decimal("1"), "cm": Decimal("10"), "kg": Decimal("1")}
_UNIT_DIMENSIONS: Mapping[str, str] = {"mm": "L", "cm": "L", "kg": "M"}

#: SHA-256 hex 的字符面。
_HEX_DIGITS: frozenset[str] = frozenset("0123456789abcdef")

#: 四项「会影响判定结果」的字段（§4.7.1 P2b）。
_POLICY_FIELDS: tuple[str, ...] = (
    "minor_band_width_ratio",
    "formula_precision",
    "unit_table",
    "unit_dimensions",
)


# --------------------------------------------------------------------------- #
# fixture 工厂（合成；字段名通用，不绑定任何真实检测项）                          #
# --------------------------------------------------------------------------- #


def policy(*, ratio: str = "0.20", precision: int = 28) -> JudgmentPolicy:
    """判定策略快照。单位表 / 维度表**由本用例显式注入**，domain 不内置换算表（§8）。"""
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal(ratio),
        formula_precision=precision,
        unit_table=_UNIT_TABLE,
        unit_dimensions=_UNIT_DIMENSIONS,
    )


def derive(**overrides: object) -> JudgmentPolicy:
    """在基准 policy 上按字段覆盖造一个新 policy（P1「改一项 ⇒ 换 digest」用）。"""
    values: dict[str, object] = {
        "minor_band_width_ratio": Decimal("0.20"),
        "formula_precision": 28,
        "unit_table": {"mm": Decimal("1"), "cm": Decimal("10"), "kg": Decimal("1")},
        "unit_dimensions": {"mm": "L", "cm": "L", "kg": "M"},
    }
    values.update(overrides)
    return JudgmentPolicy(**values)  # type: ignore[arg-type]


def measurement(*, text: str = "25.0", unit: str = "mm") -> Measurement:
    """合成实测输入（默认点区间：无限定符、无不确定度）。"""
    return Measurement(
        field_name="syn-field",
        raw_text=text,
        numeric=NumericValue(raw_text=text, value=Decimal(text), unit=unit),
    )


def spec(*, unit: str | None = "mm") -> SpecItem:
    """合成标准项。默认是一段合成区间 `[20, 30]`（`RangeCriterion` 两端闭合）。"""
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=StandardKind.CUSTOMER,
        item_code="syn-code",
        item_name="SYNTHETIC sample",
        unit=unit,
        is_ctq=False,
        compare_target=CompareTarget.MEASURED,
        criterion=RangeCriterion(
            low=Decimal("20"), low_closed=True, high=Decimal("30"), high_closed=True
        ),
    )


def rule(*, ratio: str = "0.20", precision: int = 28, text: str = "25.0") -> Judgment:
    """走完整前置链产出一条判定（不绕过前置链，也不直调 evaluator）。"""
    return evaluate(measurement(text=text), spec(), policy=policy(ratio=ratio, precision=precision))


def tolerance_sample(nominal: str, upper: str) -> SpecItem:
    """合成双边公差标准项（§6.1：只有它够格判 `MINOR_DEVIATION`）。"""
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=StandardKind.CUSTOMER,
        item_code="syn-code",
        item_name="SYNTHETIC sample",
        unit=None,
        is_ctq=False,
        compare_target=CompareTarget.MEASURED,
        criterion=BilateralTolerance(
            nominal=Decimal(nominal), upper_deviation=Decimal(upper), lower_deviation=Decimal(upper)
        ),
    )


# --------------------------------------------------------------------------- #
# P2b：policy 的形状 —— 没有 version / label 可写                                #
# --------------------------------------------------------------------------- #


def test_policy_has_exactly_the_four_result_field_names() -> None:
    assert [field.name for field in fields(JudgmentPolicy)] == list(_POLICY_FIELDS)


def test_policy_has_no_version_or_label_field() -> None:
    """P2b：标签一旦可写就会与内容脱钩；结构上必须**没有**这种字段。"""
    names = {field.name for field in fields(JudgmentPolicy)}

    assert names == {"minor_band_width_ratio", "formula_precision", "unit_table", "unit_dimensions"}
    assert not names & {"version", "policy_version", "label", "name"}


def test_policy_fields_have_no_defaults() -> None:
    for name in _POLICY_FIELDS:
        assert JudgmentPolicy.__dataclass_fields__[name].default is MISSING


def test_formula_precision_is_required_without_default() -> None:
    with pytest.raises(TypeError):
        JudgmentPolicy(
            minor_band_width_ratio=Decimal("0.20"),
            unit_table=_UNIT_TABLE,
            unit_dimensions=_UNIT_DIMENSIONS,
        )
    with pytest.raises(TypeError):
        JudgmentPolicy(
            minor_band_width_ratio=Decimal("0.20"),
            formula_precision=28,
            unit_dimensions=_UNIT_DIMENSIONS,
        )
    with pytest.raises(TypeError):
        JudgmentPolicy(
            minor_band_width_ratio=Decimal("0.20"),
            formula_precision=28,
            unit_table=_UNIT_TABLE,
        )


# --------------------------------------------------------------------------- #
# P1 / P3：身份由内容派生                                                       #
# --------------------------------------------------------------------------- #


def test_digest_is_a_sha256_hex_of_sixty_four_chars() -> None:
    got = policy_digest(policy())

    assert len(got) == 64
    assert set(got) <= _HEX_DIGITS
    assert got == got.lower()
    assert policy_digest(policy()) == got  # 同一 policy 两次求值必须稳定


def test_digest_is_content_derived_not_identity_derived() -> None:
    """两个内容相同的 policy 实例是相等的，digest 也相同 ⇒ 身份与对象身份无关。"""
    left = policy()
    right = JudgmentPolicy(
        minor_band_width_ratio=Decimal("0.20"),
        formula_precision=28,
        unit_table={"mm": Decimal("1"), "cm": Decimal("10"), "kg": Decimal("1")},
        unit_dimensions={"mm": "L", "cm": "L", "kg": "M"},
    )

    assert left == right
    assert policy_digest(left) == policy_digest(right)


@pytest.mark.parametrize(
    ("changed_field", "overrides"),
    [
        ("minor_band_width_ratio", {"minor_band_width_ratio": Decimal("0.30")}),
        ("formula_precision", {"formula_precision": 42}),
        (
            "unit_table",
            {"unit_table": {"mm": Decimal("1"), "cm": Decimal("100"), "kg": Decimal("1")}},
        ),
        ("unit_dimensions", {"unit_dimensions": {"mm": "M", "cm": "L", "kg": "M"}}),
    ],
)
def test_every_result_field_change_changes_digest(
    changed_field: str, overrides: Mapping[str, object]
) -> None:
    """P1：四项结果相关字段任一项变化 ⇒ digest 必须变（差一点点也不能撞）。"""
    before = policy_digest(policy())
    after = policy_digest(derive(**overrides))  # type: ignore[arg-type]

    assert before != after
    assert changed_field in _POLICY_FIELDS


def test_digest_changes_with_unit_table_value() -> None:
    before = policy_digest(policy())
    changed = derive(unit_table={"mm": Decimal("1"), "cm": Decimal("11"), "kg": Decimal("1")})

    assert policy_digest(changed) != before


def test_digest_changes_with_unit_table_entry_count() -> None:
    before = policy_digest(policy())
    longer = derive(
        unit_table={
            "mm": Decimal("1"),
            "cm": Decimal("10"),
            "kg": Decimal("1"),
            "syn-x": Decimal("2"),
        }
    )

    assert policy_digest(longer) != before


def test_digest_changes_with_unit_dimensions_content() -> None:
    """维度表改一个标注 ⇒ 换 digest（换表前后换算的可比性定义已不同）。"""
    before = policy_digest(policy())
    flipped = derive(unit_dimensions={"mm": "M", "cm": "L", "kg": "M"})

    assert policy_digest(flipped) != before


def test_key_order_change_keeps_digest_stable() -> None:
    """P3：键序变化而内容相同 ⇒ digest **不变**（规范化必须稳定排序）。"""
    reordered = derive(
        unit_table={"kg": Decimal("1"), "cm": Decimal("10"), "mm": Decimal("1")},
        unit_dimensions={"kg": "M", "mm": "L", "cm": "L"},
    )

    assert policy_digest(reordered) == policy_digest(policy())


def test_two_tables_reorder_independently() -> None:
    """两张表各自乱序都稳定；只有**内容**变了才换 digest。"""
    both = derive(
        unit_table={"kg": Decimal("1"), "mm": Decimal("1"), "cm": Decimal("10")},
        unit_dimensions={"mm": "L", "kg": "M", "cm": "L"},
    )
    dims_only = derive(unit_dimensions={"cm": "L", "kg": "M", "mm": "L"})

    assert policy_digest(both) == policy_digest(dims_only) == policy_digest(policy())


def test_digest_distinguishes_equal_numeric_ratios_in_text() -> None:
    """`Decimal("0.20")` 与 `Decimal("0.2")` 的文本不同 ⇒ 串不同 ⇒ digest 不同。"""
    assert policy_digest(policy(ratio="0.2")) != policy_digest(policy(ratio="0.20"))


def test_policy_change_can_flip_the_minor_band_verdict() -> None:
    """ratio 是真会改变判定的参数：收窄 ⇒ `MAJOR_DEVIATION` / 放宽 ⇒ `MINOR_DEVIATION`。"""
    tight = evaluate(
        measurement(text="31.1"), tolerance_sample("30", "1"), policy=policy(ratio="0.05")
    )
    loose = evaluate(
        measurement(text="31.1"), tolerance_sample("30", "1"), policy=policy(ratio="0.50")
    )

    assert tight.status.value == "fail"
    assert tight.reason_code == "customer_limit_violated"
    assert tight.exception_type is ExceptionType.MAJOR_DEVIATION
    assert tight.severity is Severity.MAJOR
    assert loose.status.value == "fail"
    assert loose.reason_code == "customer_limit_violated"
    assert loose.exception_type is ExceptionType.MINOR_DEVIATION
    assert loose.severity is Severity.MINOR
    assert tight.policy_version != loose.policy_version


# --------------------------------------------------------------------------- #
# P4 / P5：同输入可重现 + policy_version 落盘                                   #
# --------------------------------------------------------------------------- #


def test_same_inputs_produce_fully_equal_judgments() -> None:
    first = rule()
    second = rule()

    assert first.status is second.status
    assert first.reason_code == second.reason_code
    assert first.exception_type == second.exception_type
    assert first.severity == second.severity
    assert first.reason == second.reason
    assert first == second


def test_policy_version_is_persisted_on_the_judgment() -> None:
    got = rule()

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO
    assert got.policy_version == policy_digest(policy())
    assert len(got.policy_version) == 64
    assert set(got.policy_version) <= _HEX_DIGITS


def test_policy_version_is_persisted_on_the_failing_and_not_judged_paths() -> None:
    """结论未产生也照实记 policy：rejudge 要能定位「当时算用的是哪套规则参数」。"""
    ok = rule()
    failing = rule(text="31.0")
    unjudged = evaluate(
        Measurement(
            field_name="syn-field",
            raw_text="31.0",
            numeric=NumericValue(raw_text="31.0", value=Decimal("31.0"), unit="mm"),
            needs_review=True,
        ),
        spec(),
        policy=policy(),
    )

    assert failing.status.value == "fail"
    assert failing.reason_code == "customer_limit_violated"
    assert failing.exception_type is ExceptionType.MAJOR_DEVIATION
    assert failing.severity is Severity.MAJOR
    assert unjudged.status.value == "not_judged"
    assert unjudged.reason_code == "untrusted_value"
    assert unjudged.exception_type is ExceptionType.UNTRUSTED_VALUE
    assert unjudged.severity is Severity.INFO
    assert len({first.policy_version for first in (ok, failing, unjudged)}) == 1


def test_policy_version_tracks_policy_change() -> None:
    """P4 破防时（换了 policy）要能定位：policy_version 必须跟着 content 变。"""
    before = rule()
    after = rule(ratio="0.40")

    assert before.status is after.status
    assert before.reason_code == after.reason_code
    assert before.exception_type == after.exception_type
    assert before.severity is after.severity
    assert before != after
    assert before.policy_version != after.policy_version
    assert before.policy_version == policy_digest(policy(ratio="0.20"))
    assert after.policy_version == policy_digest(policy(ratio="0.40"))


def test_precision_change_does_not_move_the_numeric_verdict() -> None:
    """`formula_precision` 只影响公式求值精度；点值区间判定不受它影响（只有 digest 变）。

    P4 说的是「同 policy 同输入 ⇒ 判定相等」，换 policy 后 `policy_version` 本就该变，
    故这里逐字段比除 `policy_version` 外的判定列。
    """
    coarse = rule(precision=8)
    fine = rule(precision=40)

    for name in (
        "spec_item_id",
        "spec_version",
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
    ):
        assert getattr(coarse, name) == getattr(fine, name)
    assert coarse.policy_version != fine.policy_version
    assert coarse.policy_version == policy_digest(policy(precision=8))
    assert fine.policy_version == policy_digest(policy(precision=40))


def test_unit_table_reorder_does_not_move_the_verdict() -> None:
    """同单位同因子 ⇒ 判定相等；只因键序规范化后的 digest 也相等，{policy_version} 只有 1 个。"""
    intact = evaluate(
        measurement(text="25.0"),
        spec(),
        policy=derive(unit_table={"cm": Decimal("10"), "mm": Decimal("1"), "kg": Decimal("1")}),
    )
    base = rule()

    assert intact == base
    assert intact.policy_version == base.policy_version


def test_qualifier_scenario_is_reproducible_too() -> None:
    """限定符场景同样可重现（§5 三分），且 `policy_version` 一致。"""
    first = evaluate(
        Measurement(
            field_name="syn-field",
            raw_text="25.0",
            numeric=NumericValue(
                raw_text="25.0", value=Decimal("25.0"), unit="mm", qualifier=Qualifier.GT
            ),
        ),
        spec(),
        policy=policy(),
    )
    second = evaluate(
        Measurement(
            field_name="syn-field",
            raw_text="25.0",
            numeric=NumericValue(
                raw_text="25.0", value=Decimal("25.0"), unit="mm", qualifier=Qualifier.GT
            ),
        ),
        spec(),
        policy=policy(),
    )

    assert first.status.value == "indeterminate"
    assert first.reason_code == "qualifier_indeterminate"
    assert first.exception_type is None
    assert first.severity is Severity.INFO
    assert first == second
    assert first.policy_version == second.policy_version


def test_allowed_interval_is_reported_for_audit() -> None:
    """`allowed_interval` 是审计列：P4 的可重现性要求它逐字段相等。"""
    got = rule()

    assert got.allowed_interval == Interval(low=Decimal("20"), high=Decimal("30"))
    assert got.measured == Decimal("25")
    assert got.allowed_interval is not None and got.measured_interval is not None
    # 允许集是标准区间 `[20,30]`，实测是点区间 `[25,25]`；两列分开记，不互相覆盖。
    assert got.measured_interval == Interval(low=Decimal("25"), high=Decimal("25"))


def test_synthetic_fixtures_never_carry_real_identity() -> None:
    """合成守卫：本文件的标准项标识一律 `syn-` / `SYNTHETIC` 前缀。"""
    item = spec()

    assert item.spec_item_id.startswith("syn-")
    assert item.item_code.startswith("syn-")
    assert item.item_name.startswith("SYNTHETIC")
    assert item.spec_version.startswith("syn-")
