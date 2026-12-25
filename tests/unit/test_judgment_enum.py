"""`ENUM` 判定语义（§6 类型 5）—— 全部 fixture 为**合成**，未接真实标准值。

本文件与 `tests/unit/test_judgment_range.py` 同属 `test_judgment_*.py` 系列：沿用它的
写法（工厂函数集中在文件头、断言打 `status / reason_code / exception_type / severity`
四项、行宽 100、数值/文本一律合成），便于 machine-check 的禁词扫描与清单守卫各自定位。

口径来源：`docs/reports/M4-a1-WorkBuddy实施范围.md` §6（类型 5 `ENUM`）、
§4.8（`normalize_token = NFKC + strip + casefold`，`ENUM` / `BOOLEAN` **共用同一份**）、
§7（前置链第 1 步与第 3 步的 V4 空集合）。

约定（与同系列其他文件一致）：

* 所有标准值 / 检测值都是**合成文本 / 合成数字**，不出现任何真实业务阈值（§15-1、§12.1）。
* 断言一律打 `status / reason_code / exception_type / severity` 四项，不只打 `status`。
* 判定一律经 `engine.evaluate` 走完整前置链，不绕过前置链直接调 evaluator。
"""

from decimal import Decimal

import pytest

from src.domain.judgment.engine import evaluate
from src.domain.judgment.evaluators import evaluate_boolean, evaluate_enum
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    INTERNAL_LIMIT_VIOLATED,
    CompareTarget,
    EnumCriterion,
    ExceptionType,
    JudgmentPolicy,
    JudgmentType,
    Measurement,
    RuleStatus,
    Severity,
    SpecItem,
    StandardKind,
    normalize_token,
)

#: 合成允许集（通用代号，与任何真实业务词表无关）。
_ALLOWED: tuple[str, ...] = ("OK", "NG")


# --------------------------------------------------------------------------- #
# fixture 工厂（合成；字段名通用，不绑定任何真实检测项）                          #
# --------------------------------------------------------------------------- #


def policy(*, ratio: str = "0.20") -> JudgmentPolicy:
    """判定策略快照。`ENUM` 不读单位表，但仍显式注入一份（策略是完整快照，不能缺项）。"""
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal(ratio),
        formula_precision=28,
        unit_table={"mm": Decimal("1")},
        unit_dimensions={"mm": "L"},
    )


def measurement(*, text: str = "OK") -> Measurement:
    """合成实测输入：只带 `raw_text`（文本类判定的比较对象就是归一化文本）。

    `numeric` 刻意为空：文本类判定不消费数值对象，给一个只会让断言多一层噪音。
    """
    return Measurement(field_name="syn-field", raw_text=text, numeric=None)


def spec(
    allowed: tuple[str, ...] = _ALLOWED, *, standard: StandardKind = StandardKind.CUSTOMER
) -> SpecItem:
    return SpecItem(
        spec_item_id="syn-item",
        spec_version="syn-ver-1",
        standard_kind=standard,
        item_code="syn-code",
        item_name="SYNTHETIC flag",
        unit=None,  # 文本类判定没有单位
        is_ctq=False,
        compare_target=CompareTarget.MEASURED,
        criterion=EnumCriterion(allowed=allowed),
    )


# --------------------------------------------------------------------------- #
# 归一化（§4.8 N1–N2）：`ENUM` / `BOOLEAN` 共用同一份                           #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("OK", "ok"),
        ("ok", "ok"),
        (" ＯＫ ", "ok"),  # NFKC 折叠全角，strip 去空白，casefold 定大小写
        ("　ＯＫ　", "ok"),  # 全角空格 NFKC 后是普通空格，同样被 strip 掉
        ("  Ok\t", "ok"),
        (" Ｏ_K ", "o_k"),
        ("Ｎ－Ｇ", "n-g"),  # 全角连字符 NFKC 后仍是半角连字符
        ("okay", "okay"),
        ("", ""),
        ("   ", ""),
    ],
)
def test_normalize_token_yields_the_expected_string(raw: str, expected: str) -> None:
    """断言归一化后的**实际字符串**，不只看判定结果（机器可读性靠这一列）。"""
    assert normalize_token(raw) == expected


def test_normalize_token_is_the_same_function_as_boolean_uses() -> None:
    """`ENUM` / `BOOLEAN` 共用同一份 `normalize_token`（§4.8 F9），不得各写一份。

    结构断言：两个 evaluator 的模块命名空间里挂着的是**同一个函数对象**。
    """
    from_enum = evaluate_enum.__globals__["normalize_token"]
    from_boolean = evaluate_boolean.__globals__["normalize_token"]

    assert from_enum is normalize_token
    assert from_boolean is normalize_token
    assert from_enum is from_boolean


# --------------------------------------------------------------------------- #
# §6 类型 5：命中 / 未命中                                                      #
# --------------------------------------------------------------------------- #


def test_exact_hit_is_pass() -> None:
    got = evaluate(measurement(text="OK"), spec(), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert got.exception_type is ExceptionType.OK
    assert got.severity is Severity.INFO


def test_miss_is_fail_not_indeterminate() -> None:
    """未命中就是未命中：`ENUM` **没有** `INDETERMINATE`（§6 第 5 行）。"""
    got = evaluate(measurement(text="OKAY"), spec(), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.exception_type is ExceptionType.MAJOR_DEVIATION
    assert got.severity is Severity.MAJOR
    # 未命中是「读到的事实不支持结论」，不是「不确定」：
    assert got.status is not RuleStatus.INDETERMINATE
    assert got.status.value == "fail"


def test_token_outside_the_allowed_set_is_fail() -> None:
    got = evaluate(measurement(text="MAYBE"), spec(), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == CUSTOMER_LIMIT_VIOLATED
    assert got.status is not RuleStatus.INDETERMINATE


@pytest.mark.parametrize(
    ("text", "allowed", "expected"),
    [
        # NFKC：全角「ＯＫ」与半角「OK」是同一个 token
        ("ＯＫ", ("OK",), "pass"),
        ("ok", ("ＯＫ",), "pass"),
        # strip：前后空白不算不同读数
        ("   ok   ", ("OK",), "pass"),
        ("\tok\n", ("OK",), "pass"),
        # casefold：大小写折叠
        ("Ok", ("OK",), "pass"),
        ("oK", ("ok",), "pass"),
        # 允许集里的 token 也各自归一化（标准侧带全角空格 + 全角字母仍算命中）
        ("ok", ("　ＯＫ　",), "pass"),
        ("ＮＧ", ("ng",), "pass"),
    ],
)
def test_normalization_forms_that_hit(text: str, allowed: tuple[str, ...], expected: str) -> None:
    got = evaluate(measurement(text=text), spec(allowed), policy=policy())

    assert got.status.value == expected


@pytest.mark.parametrize("text", ["", "   ", "\t", "　"])
def test_empty_text_is_result_missing_not_fail(text: str) -> None:
    """空串归一化为 `""`：先被前置链第 1 步拦下 ⇒ `NOT_JUDGED`，不是「未命中」。

    分野在§7 第 1 步——「没读到东西」与「读到了但不在集合里」是两件事实。
    """
    got = evaluate(measurement(text=text), spec(), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == "result_missing"
    assert got.exception_type is ExceptionType.MISSING
    assert got.severity is Severity.INFO


def test_blank_still_normalizes_to_the_same_token_as_the_filled_one() -> None:
    """对照用例：同一次归一化，非空读数与空读数的**判定分野**只在前置链，不在 evaluator。"""
    hit = evaluate(measurement(text="　ok　"), spec(), policy=policy())
    blank = evaluate(measurement(text="　"), spec(), policy=policy())

    assert normalize_token("　ok　") == normalize_token("ok") == "ok"
    assert hit.status.value == "pass"
    assert blank.status.value == "not_judged"


# --------------------------------------------------------------------------- #
# §7 第 3 步 V4：空允许集                                                       #
# --------------------------------------------------------------------------- #


def test_empty_allowed_set_is_spec_incomplete_not_pass_anything() -> None:
    """`allowed=()` ⇒ **空集合不是「什么都能过」**，按 V4 归 `SPEC_INCOMPLETE`（§4.5.2）。"""
    got = evaluate(measurement(text="OK"), spec(()), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == "spec_incomplete"
    assert got.exception_type is None
    assert got.severity is Severity.INFO


def test_empty_text_against_an_empty_allowed_set_never_passes() -> None:
    """对照用例：前置链第 1 步（空文本）先于第 3 步 V4（空允许集）⇒ `result_missing`。

    不论走到哪一步，结论都不可能是 `PASS` —— 这才是「空集合不是什么都能过」要钉的事实。
    """
    got = evaluate(measurement(text=""), spec(()), policy=policy())

    assert got.status.value == "not_judged"
    assert got.reason_code == "result_missing"


def test_allowed_tokens_colliding_after_normalization_still_pass() -> None:
    """允许集里 `OK` / `ok` / `ＯＫ` 归一化后撞成一个 ⇒ 命中（§4.8 F9 点名用例）。"""
    got = evaluate(measurement(text="ＯＫ"), spec(("OK", "ok", "ＯＫ")), policy=policy())

    assert got.status.value == "pass"
    assert got.reason_code is None
    assert len({normalize_token(token) for token in ("OK", "ok", "ＯＫ")}) == 1


# --------------------------------------------------------------------------- #
# §6 归属：`FAIL` 的 reason_code 由标准来源决定                                  #
# --------------------------------------------------------------------------- #


def test_internal_standard_uses_its_own_violation_code() -> None:
    got = evaluate(measurement(text="OKAY"), spec(standard=StandardKind.INTERNAL), policy=policy())

    assert got.status.value == "fail"
    assert got.reason_code == INTERNAL_LIMIT_VIOLATED
    assert got.reason_code != CUSTOMER_LIMIT_VIOLATED
    assert got.severity is Severity.MAJOR


def test_enum_judgment_type_is_derived_not_stored_twice() -> None:
    got = evaluate(measurement(text="OK"), spec(), policy=policy())

    assert got.judgment_type is JudgmentType.ENUM
    assert got.spec_version == "syn-ver-1"
    assert got.policy_version  # policy_version 由 policy_digest 派生（§4.7.1）
    assert got.measured_interval is None  # 文本类判定不构造区间（§7 第 4 步）
