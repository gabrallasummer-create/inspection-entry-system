"""`BOOLEAN` 判定语义（§6 类型 7）—— 全部 fixture 为**合成**，未接真实标准值。

本文件与 `tests/unit/test_judgment_range.py` 同属 `test_judgment_*.py` 系列，沿用同一套
写法与命名（工厂集中定义、每条断言打四项、行宽 100），便于 machine-check 的禁词扫描与
清单守卫各自定位。

口径来源：`docs/reports/M4-a1-WorkBuddy实施范围.md` §6（类型 7 `BOOLEAN`）、§9.5
（N1–N5 文本归一化）、§4.5.2（V5）、§6.1（`BOOLEAN` 不设 minor 带）、§7（前置链）。

约定（与同系列其他文件一致）：

* 所有 token / 检测原文都是**合成文本**，不出现任何真实业务术语（§15-1、§12.1）。
* 断言一律打 `status / reason_code / exception_type / severity` 四项，不只打 `status`。
* 判定一律经 `engine.evaluate` 走完整前置链，不绕过前置链直接调 evaluator。
"""

from decimal import Decimal

import pytest

from src.domain.judgment.engine import evaluate
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    RESULT_MISSING,
    SPEC_INCOMPLETE,
    VALUE_UNRECOGNIZED,
    BooleanCriterion,
    CompareTarget,
    ExceptionType,
    JudgmentPolicy,
    JudgmentType,
    Measurement,
    Severity,
    SpecItem,
    StandardKind,
    normalize_token,
)

# --------------------------------------------------------------------------- #
# fixture 工厂（合成；字段名通用，不绑定任何真实检测项）                          #
# --------------------------------------------------------------------------- #


def policy(*, ratio: str = "0.20") -> JudgmentPolicy:
    """判定策略快照。文本类判定不参与单位换算，`ratio` 只作占位（§6.1 不适用本类型）。"""
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal(ratio),
        formula_precision=28,
        unit_table={},
        unit_dimensions={},
    )


def measurement(*, text: str) -> Measurement:
    """合成实测输入。`BOOLEAN` 的比较对象是 `raw_text` 的归一化形态，**不**造数值对象。"""
    return Measurement(field_name="syn-field", raw_text=text)


def spec(
    criterion: BooleanCriterion,
    *,
    standard: StandardKind = StandardKind.CUSTOMER,
    is_ctq: bool = False,
) -> SpecItem:
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=standard,
        item_code="syn-code",
        item_name="SYNTHETIC yes-no flag",
        unit=None,
        is_ctq=is_ctq,
        compare_target=CompareTarget.MEASURED,
        criterion=criterion,
    )


def boolean_criterion(
    *,
    expected: bool = False,
    true_tokens: tuple[str, ...] = ("OK", "有"),
    false_tokens: tuple[str, ...] = ("NO", "无"),
) -> BooleanCriterion:
    """默认词表：`OK` / `有` 为真，`NO` / `无` 为假，`expected` 缺省 `False`。"""
    return BooleanCriterion(true_tokens=true_tokens, false_tokens=false_tokens, expected=expected)


def yes_no_criterion(*, expected: bool = False) -> BooleanCriterion:
    """另一套词表（是 / 否），与 `有 / 无` 并列的**独立**口径，供两态对称对照。"""
    return BooleanCriterion(true_tokens=("是",), false_tokens=("否",), expected=expected)


# --------------------------------------------------------------------------- #
# §6 类型 7（上）：true / false token 的四种组合                                 #
# --------------------------------------------------------------------------- #


def test_false_token_matching_expected_false_is_pass() -> None:
    got = evaluate(measurement(text="无"), spec(boolean_criterion()), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_true_token_matching_expected_false_is_fail() -> None:
    got = evaluate(measurement(text="有"), spec(boolean_criterion()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    # BOOLEAN 不设 minor 带（§6.1）⇒ FAIL 即 MAJOR_DEVIATION
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_true_token_matching_expected_true_is_pass() -> None:
    got = evaluate(measurement(text="有"), spec(boolean_criterion(expected=True)), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_false_token_matching_expected_true_is_fail() -> None:
    got = evaluate(measurement(text="无"), spec(boolean_criterion(expected=True)), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_yes_token_with_expected_false_is_fail() -> None:
    """是 / 否 词表：`是` 与 `expected=False` 相悖 ⇒ FAIL。"""
    got = evaluate(measurement(text="是"), spec(yes_no_criterion()), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_no_token_with_expected_false_is_pass() -> None:
    """是 / 否 词表的对称一边：`否` 与 `expected=False` 一致 ⇒ PASS。"""
    got = evaluate(measurement(text="否"), spec(yes_no_criterion()), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# 未识别 token：与「布尔值相反」是**两件事实**                                   #
# --------------------------------------------------------------------------- #


def test_unrecognized_token_is_indeterminate_not_fail() -> None:
    """读到的东西不在标准词表里 ⇒ `INDETERMINATE / value_unrecognized`。

    与「布尔值与预期相反」对照：那一条是 `FAIL`，本条是「读不出布尔」，不得同判（§6 类型 7）。
    """
    got = evaluate(measurement(text="MAYBE"), spec(boolean_criterion()), policy=policy())

    assert got.status.value == "indeterminate"
    assert got.reason_code == VALUE_UNRECOGNIZED
    assert got.exception_type is None  # INDETERMINATE 无异常分类（§6 归属表）
    assert got.severity is Severity.INFO


def test_judgment_type_is_boolean_and_no_interval_is_built() -> None:
    """文本类判定不构造区间 / 不做单位换算 ⇒ `measured_interval` 为 `None`（不是 0）。"""
    got = evaluate(measurement(text="无"), spec(boolean_criterion()), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO
    assert got.judgment_type is JudgmentType.BOOLEAN
    assert got.measured_interval is None
    assert got.usl is None
    assert got.lsl is None


# --------------------------------------------------------------------------- #
# §9.5 N1–N5：全角 / 空白 / 大小写                                              #
# --------------------------------------------------------------------------- #


def test_fullwidth_ok_normalizes_to_halfwidth_and_passes() -> None:
    """全角「ＯＫ」经 NFKC 归一化为半角 `ok`（N5 点名对照）。"""
    got = evaluate(
        measurement(text="ＯＫ"), spec(boolean_criterion(expected=True)), policy=policy()
    )

    assert normalize_token("ＯＫ") == "ok"
    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_halfwidth_ok_with_expected_false_is_fail() -> None:
    """与上一条同源的**对照**：半角 `OK` 同样是真，只是 `expected` 不同 ⇒ FAIL。"""
    got = evaluate(measurement(text="OK"), spec(boolean_criterion()), policy=policy())

    assert normalize_token("OK") == "ok"
    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR


def test_surrounding_whitespace_is_stripped_before_matching() -> None:
    got = evaluate(
        measurement(text="   ok   "), spec(boolean_criterion(expected=True)), policy=policy()
    )

    assert normalize_token("   ok   ") == "ok"
    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_casefold_normalizes_case_before_matching() -> None:
    """`casefold()` 而非 `lower()`（N2）：`OK` / `Ok` / `oK` 归一化为同一个 `ok`。"""
    got = evaluate(measurement(text="Ok"), spec(boolean_criterion(expected=True)), policy=policy())

    assert normalize_token("Ok") == "ok"
    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# V5 / N4：标准自相矛盾 与 空文本                                                #
# --------------------------------------------------------------------------- #


def test_clashing_true_and_false_tokens_are_spec_incomplete() -> None:
    """归一化后 `true_tokens` 与 `false_tokens` 相交（V5）= 标准自相矛盾 ⇒ NOT_JUDGED。"""
    got = evaluate(
        measurement(text="ok"),
        spec(boolean_criterion(true_tokens=("OK", "ok"), false_tokens=("ok",))),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == SPEC_INCOMPLETE
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_blank_text_is_result_missing_not_value_unrecognized() -> None:
    """归一化后为空串（N4）：原文不在、读不出任何东西 ⇒ RESULT_MISSING，不是词表没命中。"""
    got = evaluate(measurement(text="   "), spec(boolean_criterion()), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == RESULT_MISSING
    assert got.exception_type is ExceptionType.MISSING
    assert got.severity is Severity.INFO


def test_blank_text_is_result_missing_even_when_tokens_clash() -> None:
    """前置链顺序即规范：第 1 步（缺值）早于第 3 步（V5），不可被词表相交抢走。"""
    got = evaluate(
        measurement(text="   "),
        spec(boolean_criterion(true_tokens=("OK", "ok"), false_tokens=("ok",))),
        policy=policy(),
    )

    assert got.status.value == "not_judged"
    assert got.reason_code == RESULT_MISSING
    assert got.exception_type is ExceptionType.MISSING
    assert got.severity is Severity.INFO


# --------------------------------------------------------------------------- #
# CTQ 升级                                                                      #
# --------------------------------------------------------------------------- #


def test_ctq_fail_is_critical_ctq_not_major_deviation() -> None:
    got = evaluate(measurement(text="有"), spec(boolean_criterion(), is_ctq=True), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.CRITICAL_CTQ
    assert got.severity is Severity.CRITICAL


# --------------------------------------------------------------------------- #
# 归一化实测表（N5：每条都要断言归一化后的实际字符串）                            #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "normalized", "expected_status", "expected_code", "expected_severity"),
    [
        ("OK", "ok", "pass", None, Severity.INFO),
        ("ok", "ok", "pass", None, Severity.INFO),
        ("Ok", "ok", "pass", None, Severity.INFO),
        ("  OK  ", "ok", "pass", None, Severity.INFO),
        ("ＯＫ", "ok", "pass", None, Severity.INFO),
        ("ＮＯ", "no", "fail", CUSTOMER_LIMIT_VIOLATED, Severity.MAJOR),
        ("无", "无", "fail", CUSTOMER_LIMIT_VIOLATED, Severity.MAJOR),
        ("MAYBE", "maybe", "indeterminate", VALUE_UNRECOGNIZED, Severity.INFO),
    ],
)
def test_normalization_table_sweep(
    raw: str,
    normalized: str,
    expected_status: str,
    expected_code: str | None,
    expected_severity: Severity,
) -> None:
    """`expected=True` 词表下：`ok*` 为真PASS、`no`/`无` 为真FAIL、词表外为 INDETERMINATE。"""
    got = evaluate(measurement(text=raw), spec(boolean_criterion(expected=True)), policy=policy())

    assert normalize_token(raw) == normalized  # N5：断言实际归一化字符串，不只断言判定
    assert got.status.value == expected_status
    assert got.reason_code == expected_code
    assert got.severity is expected_severity
