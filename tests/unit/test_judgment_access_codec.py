"""M4-a2 §11：`src/application/spec_codec.py` 的常驻用例 —— **先红后绿**的红侧证据。

被测模块 `src/application/spec_codec.py` 当前**不存在**，本文件此刻必然红
（`ModuleNotFoundError`）；红本身就是「先补失败用例」阶段的产物，实现落地后须整体转绿。

编码契约（`docs/reports/M4-a2-WorkBuddy实施范围.md` §11.2；取舍见
`docs/adr/0004-判定接入层.md` §2.3）：

* 载荷 JSON：`ensure_ascii=False` + `sort_keys=True`，**所有 `Decimal` 渲染成十进制文本**；
* 类型标签：`criterion_type` = dataclass 类名，**无兜底** —— 未登记类型必须 raise；
* 摘要：`sha256(长度前缀规范化串)`（同源 P1-3：靠 `=` / 换行分界会被同名字符伪造）。

为什么「往返相等」不够，还要比 `str(Decimal)`：`Decimal("1.000") == Decimal("1")` 为真，
但两者的**尾数不同**；`==` 看不见位数被改写，而标准阈值的位数是判据的一部分
（`docs/reports/M4-a1-WorkBuddy实施范围.md` D-A 那一类病正是这样溜过去的）。
所以本文件的往返用例一律**同时**打两个面：值相等 + 逐字段文本相等。

约定（与 `tests/unit/test_judgment_*.py` 同系列一致）：

* 全部阈值都是**合成数字**，字段名通用，不绑定任何真实检测项；
* 断言不只打一项：往返打「相等 + 文本」，摘要打「稳定 + 敏感」两个方向；
* 不与数据库、时钟、环境打交道 —— 本文件只做纯函数断言。
"""

# 被测模块 `src/application/spec_codec.py` 尚不存在，ruff 的 isort 因此无法把它判定为
# first-party（会把它与第三方的 `pytest` 归到同一段）。下面的 import 段按**实现落地后**
# 的形态书写：`pytest` 一段，`src.application` / `src.domain` 同在 first-party 段。
# 落地后本行抑制即失效、可删，届时 `ruff check` 仍应全绿。

import json
from dataclasses import fields, is_dataclass
from decimal import Decimal

import pytest

from src.application.spec_codec import (
    CriterionPayload,
    criterion_digest,
    decode_criterion,
    encode_criterion,
)
from src.domain.judgment.types import (
    BilateralTolerance,
    BooleanCriterion,
    Criterion,
    EnumCriterion,
    FormulaCriterion,
    GradeBand,
    GradeCriterion,
    Interval,
    RangeCriterion,
    UnilateralLower,
    UnilateralUpper,
)

#: sha256 hexdigest 的字符长度；64 是协议事实，不是本用例的偏好。
_DIGEST_LENGTH = 64


# --------------------------------------------------------------------------- #
# 工具：把 criterion 渲染成「看得到尾随零」的可比较结构                          #
# --------------------------------------------------------------------------- #


def snapshot(value: object) -> object:
    """递归快照：`Decimal` → `("decimal", str(v))`，`tuple` → `["tuple", [...]]`。

    为什么单独写它：`==` 比较**看不见** `Decimal("1.000")` 与 `Decimal("1")` 的差别，
    `str()` 看得见。往返用例同时打这两个面，位数在序列化里被静默改写时才会红。
    """
    if isinstance(value, Decimal):
        return ("decimal", str(value))
    if is_dataclass(value):
        return {item.name: snapshot(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, tuple):
        return ["tuple", [snapshot(item) for item in value]]
    return value


def assert_round_trip(criterion: Criterion) -> None:
    """一个 criterion 的两个面：**值相等** + **逐字段文本相等** + 类型未变。"""
    encoded = encode_criterion(criterion)
    decoded = decode_criterion(encoded)
    assert decoded == criterion
    assert snapshot(decoded) == snapshot(criterion)
    assert type(decoded) is type(criterion)


# --------------------------------------------------------------------------- #
# §11.3 不变量 1：8 个类型逐个往返恒等                                          #
# --------------------------------------------------------------------------- #


def test_bilateral_tolerance_round_trip_keeps_every_decimal_scale() -> None:
    """双边公差的三个值都是**幅值**（magnitude），尾随零各不相同：`10.050` / `0.005` / `0.0100`。"""
    assert_round_trip(
        BilateralTolerance(
            nominal=Decimal("10.050"),
            upper_deviation=Decimal("0.005"),
            lower_deviation=Decimal("0.0100"),
        )
    )


def test_unilateral_upper_round_trip_keeps_scale_and_the_closed_flag() -> None:
    """`closed` 是独立的一比特事实：它变了判定就变了，不能丢失。"""
    assert_round_trip(UnilateralUpper(usl=Decimal("1.000"), closed=False))


def test_unilateral_lower_round_trip_keeps_scale_and_the_closed_flag() -> None:
    assert_round_trip(UnilateralLower(lsl=Decimal("0.5000"), closed=True))


def test_range_criterion_round_trip_keeps_both_scales_and_both_flags() -> None:
    """区间是最容易丢位数的形态：两个 `Decimal` + 两个独立布尔（开/闭各管一边）。"""
    assert_round_trip(
        RangeCriterion(
            low=Decimal("20.00"),
            low_closed=False,
            high=Decimal("30.000"),
            high_closed=True,
        )
    )


def test_enum_criterion_round_trip_preserves_the_tuple_order() -> None:
    """往返必须保序；「摘要排序」只作用于 digest，**不**作用在载荷上（见摘要用例）。"""
    assert_round_trip(EnumCriterion(allowed=("SYN-BETA", "SYN-ALPHA")))


def test_grade_criterion_round_trip_keeps_the_nested_bands() -> None:
    """嵌套 `bands: tuple[GradeBand, ...]`：每条带各有 `low` / `high` / 两个布尔。"""
    assert_round_trip(
        GradeCriterion(
            bands=(
                GradeBand(
                    grade="SYN-BETA",
                    low=Decimal("0.00"),
                    low_closed=False,
                    high=Decimal("1.500"),
                    high_closed=True,
                ),
                GradeBand(grade="SYN-ALPHA", high=None, high_closed=False),
            ),
            allowed=("SYN-BETA", "SYN-ALPHA"),
        )
    )


def test_boolean_criterion_round_trip_keeps_both_token_sets_and_the_expected_flag() -> None:
    assert_round_trip(
        BooleanCriterion(
            true_tokens=("SYN-YES", "SYN-TRUE"),
            false_tokens=("SYN-NO",),
            expected=True,
        )
    )


def test_formula_criterion_round_trip_keeps_the_nested_allowed_interval() -> None:
    """嵌套 `allowed: Interval` —— 它是 `FormulaCriterion` 的非平凡子对象。"""
    assert_round_trip(
        FormulaCriterion(
            expression="syn_var_a + syn_var_b",
            variables=("syn_var_a", "syn_var_b"),
            allowed=Interval(
                low=Decimal("0.000"),
                low_closed=False,
                high=Decimal("9.99"),
                high_closed=True,
            ),
        )
    )


# --------------------------------------------------------------------------- #
# §11.3 不变量 2：digest 稳定 / 敏感                                            #
# --------------------------------------------------------------------------- #


def _range(low: str = "20", high: str = "30") -> RangeCriterion:
    return RangeCriterion(low=Decimal(low), low_closed=True, high=Decimal(high), high_closed=True)


def test_digest_is_stable_for_identical_content() -> None:
    first = criterion_digest(_range())
    second = criterion_digest(_range())

    assert first == second
    assert len(first) == _DIGEST_LENGTH
    # 载荷里随附的摘要必须与直接算的一致（同一次 calc ⇒ 同一个值）
    assert encode_criterion(_range()).digest == first


def test_digest_changes_when_any_numeric_field_changes() -> None:
    """改一个真实数值 ⇒ 摘要必变：阈值被静默替换时，这里是最早的红线。"""
    before = criterion_digest(UnilateralUpper(usl=Decimal("10")))
    after = criterion_digest(UnilateralUpper(usl=Decimal("11")))

    assert before != after


def test_digest_changes_when_an_independent_boolean_field_changes() -> None:
    before = criterion_digest(UnilateralUpper(usl=Decimal("10"), closed=True))
    after = criterion_digest(UnilateralUpper(usl=Decimal("10"), closed=False))

    assert before != after


def test_enum_allowed_order_does_not_change_the_digest_but_the_payload_keeps_it() -> None:
    """摘要要**规范化排序**（同一组允许值，录入顺序不同不该变成两套标准）；
    载荷仍应保序（往返冻结的是「录入顺序」这一事实）——两者分工不同，不能互相取代。"""
    straight = EnumCriterion(allowed=("SYN-ALPHA", "SYN-BETA"))
    reversed_order = EnumCriterion(allowed=("SYN-BETA", "SYN-ALPHA"))

    assert criterion_digest(straight) == criterion_digest(reversed_order)
    assert decode_criterion(encode_criterion(straight)).allowed == ("SYN-ALPHA", "SYN-BETA")
    assert decode_criterion(encode_criterion(reversed_order)).allowed == ("SYN-BETA", "SYN-ALPHA")


# --------------------------------------------------------------------------- #
# §11.3 不变量 3：未知类型 fail-closed                                          #
# --------------------------------------------------------------------------- #


def test_unknown_criterion_type_raises_instead_of_falling_back_to_an_empty_condition() -> None:
    """未登记类型必须 **raise**：回退成「空条件」会让本该阻断的标准项变成可判定
    （空集 ⇒ 全 FAIL，或反过来 ⇒ 全 PASS，两种静默猜测都不能接受）。"""
    payload = CriterionPayload("NoSuchCriterion", "{}", "0" * _DIGEST_LENGTH)

    with pytest.raises(Exception):  # noqa: B017 - 异常类型由实现定，此处钉的是「必须抛」
        decode_criterion(payload)


def test_empty_type_tag_and_malformed_payload_also_fail_closed() -> None:
    """同一款缺陷的其它入口：空类型标签、未登记的同命名空间名字（如 `Interval` 是
    区间值对象而非 criterion）、非 JSON 载荷 —— 三条退化路径都要 raise，
    不许退化成「空条件，待会儿照判」。"""
    malformed = (
        CriterionPayload("", "{}", "0" * _DIGEST_LENGTH),
        CriterionPayload("Interval", "{}", "0" * _DIGEST_LENGTH),
        CriterionPayload("RangeCriterion", "{", "0" * _DIGEST_LENGTH),
    )
    for payload in malformed:
        with pytest.raises(Exception):  # noqa: B017 - 同上
            decode_criterion(payload)


# --------------------------------------------------------------------------- #
# §11.3 不变量 4：Decimal 不走 float                                            #
# --------------------------------------------------------------------------- #


def test_payload_carries_decimals_as_quoted_text_not_bare_json_numbers() -> None:
    """载荷里的数值必须是**带引号的十进制文本**：裸 JSON number 会被 `json.loads` 解析成
    float，后续 `Decimal(str(...))` 拿到的已是二进制近似值，而不是标准上写下的那个数。"""
    encoded = encode_criterion(
        BilateralTolerance(nominal=Decimal("10.05"), upper_deviation=Decimal("0.005"))
    )

    loaded = json.loads(encoded.payload)
    assert isinstance(loaded, dict)
    assert loaded["nominal"] == "10.05"
    assert isinstance(loaded["nominal"], str)
    assert not isinstance(loaded["nominal"], float)
    assert '"10.05"' in encoded.payload


def test_payload_round_trips_a_decimal_that_float_cannot_hold_exactly() -> None:
    """`0.1` 在二进制 float 里不存在精确表示 —— 走过一次 float 就回不到 `"0.1"`。"""
    encoded = encode_criterion(UnilateralUpper(usl=Decimal("0.1")))

    loaded = json.loads(encoded.payload)
    assert loaded["usl"] == "0.1"
    assert format(float("0.1"), ".17f") != "0.1"  # 取证：float 路径确实存不住这个值
    assert str(decode_criterion(encoded).usl) == "0.1"


# --------------------------------------------------------------------------- #
# §11.2「空集合与 None 三态」/ P1-3：不得合并两种事实                            #
# --------------------------------------------------------------------------- #


def test_empty_enum_and_all_none_tolerance_both_round_trip() -> None:
    """两个「看起来都是空」的标准项都要能往返，且不能互换成同一种东西。"""
    assert_round_trip(EnumCriterion(allowed=()))
    assert_round_trip(BilateralTolerance())


def test_empty_enum_and_all_none_tolerance_have_different_digests() -> None:
    assert criterion_digest(EnumCriterion(allowed=())) != criterion_digest(BilateralTolerance())


def test_nominal_zero_and_nominal_missing_have_different_digests() -> None:
    """0 与「没填」是两种事实：`nominal=Decimal("0")` 参与计算，
    `nominal=None` 是标准未填写 ⇒ 内核走 `SPEC_INCOMPLETE`。合并二者等于编造事实。"""
    assert criterion_digest(BilateralTolerance(nominal=Decimal("0"))) != criterion_digest(
        BilateralTolerance()
    )


def test_empty_allowed_and_missing_allowed_interval_stay_distinguishable() -> None:
    """两个类型都有一个空的 `allowed` 元组，但它们是两个不同的空 —— 必须分开编码。"""
    empty_tokens = EnumCriterion(allowed=())
    empty_bands = GradeCriterion(bands=(), allowed=())

    assert criterion_digest(empty_tokens) != criterion_digest(empty_bands)
    assert (
        encode_criterion(empty_tokens).criterion_type
        != encode_criterion(empty_bands).criterion_type
    )


def test_criterion_type_tag_is_the_dataclass_name() -> None:
    encoded = encode_criterion(BilateralTolerance(nominal=Decimal("1")))

    assert encoded.criterion_type == "BilateralTolerance"
