"""标准项（`SpecItem.criterion`）的**无损序列化** —— M4-a2 §11。

为什么单独一个模块、且必须落在 `src/application/`：`src/domain/judgment/**` 已封存，
而 `Criterion` 是 8 个 dataclass 的闭合联合，字段里含 `Decimal` / `Interval` /
`tuple[str, ...]` / 嵌套 `tuple[GradeBand, ...]`。持久化必须往返无损 ——
**丢一位小数、丢一个闭合布尔，判定结论就会变，且无人察觉**（M4-a1 D-A 那一类病正是
这样溜过去的）。本模块是这条不变量的唯一载体。

契约（`docs/reports/M4-a2-WorkBuddy实施范围.md` §11.2）：

* 载荷：`json.dumps(..., ensure_ascii=False, sort_keys=True)`，**所有 `Decimal`
  渲染成十进制文本**（带引号的 `str`），绝不经过 float 中转 —— 裸 JSON number 会被
  解析成二进制近似值，`Decimal(str(...))` 再也拿不回标准上写下的那个数；
* 类型标签：`criterion_type` 逐字等于 dataclass 类名（`"BilateralTolerance"` …）。
  本模块自己维护一张**显式表，无兜底**：未登记类型一律 raise（§11.3 第 3 条）；
* 摘要：`sha256(规范化串).hexdigest()`，规范化串用**长度前缀**编码，与
  `src.domain.judgment.types._render_mapping` 同风格（同源 P1-3）。

三条不变量（§11.3）：

1. **往返恒等**，且 `str(Decimal)` 逐字一致。`Decimal("1.000") == Decimal("1")` 为真，
   但位数是判据的一部分，`==` 看不见位数被改写，只有 `str()` 看得见；
2. **digest 稳定 / 敏感**：同内容 ⇒ 同摘要；元组类字段**排序**后入串（录入顺序不是
   标准的一部分）；改任一字段 ⇒ 摘要必变；
3. **未知类型 fail-closed**：raise `SpecCodecError`，不返回 `None`、不回退成「空条件」
   —— 空集标准项会让后续判定要么全 FAIL 要么全 PASS，两种静默猜测都不能接受。

`None` / 空 / 有值 三态照 P1-3 处理，不合并：`nominal=None` 是「标准未填写」
（内核走 `SPEC_INCOMPLETE`），`nominal=Decimal("0")` 是「标准写了 0」，两者判定不同。

纯函数：零 IO、零时钟、零配置读取、零可变模块状态。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import NamedTuple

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

__all__: tuple[str, ...] = (
    "CriterionPayload",
    "SpecCodecError",
    "criterion_digest",
    "decode_criterion",
    "encode_criterion",
)


class SpecCodecError(Exception):
    """标准项序列化 / 反序列化失败。**一律 raise，不回退**。

    为什么单独定义一个异常类型：`decode_criterion` 的失败有两个来源（类型标签未登记 /
    载荷形状不对），调用方需要能一把接住并阻断整条判定流程。若回退成「空条件」，
    本该阻断的标准项会变成可判定 —— 空集 ⇒ 全 FAIL，或反过来 ⇒ 全 PASS，
    两种结果都是凭空猜测出来的（§11.3 第 3 条）。
    """


class CriterionPayload(NamedTuple):
    """落库形态（§10 表 `criterion_type` / `criterion_payload` / `criterion_digest` 三列）。

    * `criterion_type`：dataclass 类名，最长 32 字符（`String(32)`）；
    * `payload`：规范化 JSON 文本（`ensure_ascii=False` + `sort_keys=True`）；
    * `digest`：规范化串的 SHA-256 hex（64 字符），防漂移 + 可重现。
    """

    criterion_type: str
    payload: str
    digest: str


# --------------------------------------------------------------------------- #
# 规范化串：长度前缀 + 类型字符                                                 #
# --------------------------------------------------------------------------- #

# 正文首字符 = 类型字符。`n` = None / `b` = bool / `d` = Decimal / `s` = str /
# `u` = tuple / `o` = 值对象（dataclass）。
_TAG_NONE = "n|"
_TAG_BOOL = "b|"
_TAG_DECIMAL = "d|"
_TAG_TEXT = "s|"
_TAG_TUPLE = "u|"
_TAG_OBJECT = "o|"

# 空映射的正文。留一个专门的字面量，是为了让「空」与「None」与「非空」三态互不相同。
_EMPTY_MAPPING = "<empty>"


def _wrap(body: str) -> str:
    """给一段正文加长度前缀：`<正文长度>:<正文>`。

    为什么每个值都要带长度前缀（与 `types._render_mapping` 同风格，同源 P1-3）：
    靠 `=` / 换行这类**分隔符**分界时，内容里出现同名字符就能伪造出另一条记录 ——
    两个语义不同的标准项会算出同一个 digest，落库后无人能察觉阈值被换过。
    长度前缀让「值到哪结束」由**长度**决定，而不是由某个字符决定。
    """
    return f"{len(body)}:{body}"


def _render_entries(mapping: Mapping[str, str]) -> str:
    """`<条目数>\\n<条目…>`，每条目 `<键长度>:<键>=<值长度>:<值>`。

    条目数前缀让「空」与「非空」不可能混淆；键走 `sorted`，使「同一组内容、写法顺序
    不同」落到同一个串上。值本身已是 `_wrap` 过的自定界串，故值里的 `=` / 换行 /
    空串都不能伪造出额外条目。
    """
    if not mapping:
        return _EMPTY_MAPPING
    entries = "\n".join(
        f"{len(key)}:{key}={len(text)}:{text}" for key, text in sorted(mapping.items())
    )
    return f"{len(mapping)}\n{entries}"


def _render_value(value: object) -> str:
    """渲染一个字段值为**自定界**的规范化串（长度前缀 + 类型字符 + 正文）。

    为什么值里还要带类型字符：长度前缀只保证「读得回来」，不保证「类型变了 ⇒ 身份变了」。
    某个字段从文本改成 `Decimal`（或反过来）时，值文本可能逐字一样，只按长度前缀编码则
    digest 不变 —— 标准已经变了而身份没变，rejudge 对不上当时真正生效的判据。

    元组一律**排序**入串：录入顺序不是标准的一部分（同一组允许值换个写法仍是同一套
    标准）。注意这条只作用于摘要 —— 载荷仍然保序，因为往返要冻结「当初怎么录入的」。
    """
    if value is None:
        return _wrap(_TAG_NONE)
    if isinstance(value, bool):
        return _wrap(f"{_TAG_BOOL}{1 if value else 0}")
    if isinstance(value, Decimal):
        return _wrap(f"{_TAG_DECIMAL}{value}")
    if isinstance(value, str):
        return _wrap(f"{_TAG_TEXT}{value}")
    if isinstance(value, tuple):
        items = sorted(_render_value(item) for item in value)
        joined = "".join(f"\n{item}" for item in items)
        return _wrap(f"{_TAG_TUPLE}{len(items)}{joined}")
    if is_dataclass(value):
        mapping = {item.name: _render_value(getattr(value, item.name)) for item in fields(value)}
        return _wrap(f"{_TAG_OBJECT}{_render_entries(mapping)}")
    raise SpecCodecError(f"无法规范化的字段值类型：{type(value).__name__}")


def _canonical_string(criterion: Criterion, tag: str) -> str:
    """criterion 的规范化串：`<标签长度>:<标签>=<值长度>:<值>`。

    类型标签必须进串：`EnumCriterion(allowed=())` 与 `GradeCriterion(bands=(),
    allowed=())` 都有一个空的 `allowed`，靠字段内容分不开，靠标签才分得开 ——
    两个「看起来都是空」的标准项是两个不同的空。
    """
    return f"{len(tag)}:{tag}={_render_value(criterion)}"


# --------------------------------------------------------------------------- #
# 编码：形状驱动（`Decimal` ⇒ 十进制文本）                                      #
# --------------------------------------------------------------------------- #


def _encode_value(value: object) -> object:
    """按**运行时形状**编码，返回可直接 `json.dumps` 的结构。

    `Decimal` 一律 `str(value)` 走十进制文本：`json` 不认识 `Decimal`（会抛
    `TypeError`），而先转二进制浮点再 dumps 会把标准上写下的 `0.1` 换成近似值，
    后续 `Decimal(text)` 再也拿不回 `"0.1"`（§11.3 第 4 条）。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, str):
        return value
    if isinstance(value, tuple):
        return [_encode_value(item) for item in value]
    if is_dataclass(value):
        return {item.name: _encode_value(getattr(value, item.name)) for item in fields(value)}
    raise SpecCodecError(f"无法编码的字段值类型：{type(value).__name__}")


# --------------------------------------------------------------------------- #
# 解码：类型驱动（显式、无兜底、缺键不补默认值）                                #
# --------------------------------------------------------------------------- #

_BILATERAL_FIELDS = ("lower_deviation", "nominal", "upper_deviation")
_UNILATERAL_UPPER_FIELDS = ("closed", "usl")
_UNILATERAL_LOWER_FIELDS = ("closed", "lsl")
_RANGE_FIELDS = ("high", "high_closed", "low", "low_closed")
_ENUM_FIELDS = ("allowed",)
_GRADE_FIELDS = ("allowed", "bands")
_BOOLEAN_FIELDS = ("expected", "false_tokens", "true_tokens")
_FORMULA_FIELDS = ("allowed", "expression", "variables")
_INTERVAL_FIELDS = ("high", "high_closed", "low", "low_closed")
_GRADE_BAND_FIELDS = ("grade", "high", "high_closed", "low", "low_closed")


def _check_fields(raw: Mapping[str, object], where: str, expected: tuple[str, ...]) -> None:
    """载荷的键必须与预期**逐字相同**：少一个、多一个都 raise。

    为什么不「缺键取默认、多键忽略」：缺键时取 dataclass 默认值等于**凭空补一个判据**
    （`closed` 默认 True、`nominal` 默认 None 都会改变判定），多键时静默丢弃等于承认
    有一半标准没被读懂 —— 两条路都是静默猜测，与本仓「不允许任何一步用默认值继续算」
    同一口径。
    """
    known = set(expected)
    missing = sorted(known - set(raw))
    unknown = sorted(set(raw) - known)
    if missing:
        raise SpecCodecError(f"{where} 载荷缺字段 {missing}：缺字段不得按默认值补齐")
    if unknown:
        raise SpecCodecError(f"{where} 载荷含未登记字段 {unknown}：未登记字段不得静默丢弃")


def _as_mapping(value: object, where: str) -> Mapping[str, object]:
    """JSON 对象 ⇒ `Mapping`；不是对象则 raise（对象与数组、文本是不同形状）。"""
    if not isinstance(value, dict):
        raise SpecCodecError(f"{where} 载荷应为 JSON 对象，实际是 {type(value).__name__}")
    return value


def _opt_decimal(raw: Mapping[str, object], where: str, key: str) -> Decimal | None:
    """`Decimal | None` 字段：JSON 里是十进制文本或 `null`。

    `null` 与 `"0"` 是两种事实（未填写 vs 写了 0），不能归一。文本一律原样交给
    `Decimal(...)` 构造 —— 不经过任何规格化，尾数才保得住。
    """
    value = raw[key]
    if value is None:
        return None
    if not isinstance(value, str):
        raise SpecCodecError(f"{where}.{key} 应为十进制文本或 null，实际是 {type(value).__name__}")
    try:
        return Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise SpecCodecError(f"{where}.{key} 不是合法的十进制文本：{value!r}") from exc


def _flag(raw: Mapping[str, object], where: str, key: str) -> bool:
    """布尔字段。`closed` 这类一比特事实丢了判定就变了，故不接受 `0` / `1` 顶替。"""
    value = raw[key]
    if not isinstance(value, bool):
        raise SpecCodecError(f"{where}.{key} 应为布尔，实际是 {type(value).__name__}")
    return value


def _text(raw: Mapping[str, object], where: str, key: str) -> str:
    """文本字段。"""
    value = raw[key]
    if not isinstance(value, str):
        raise SpecCodecError(f"{where}.{key} 应为文本，实际是 {type(value).__name__}")
    return value


def _text_tuple(raw: Mapping[str, object], where: str, key: str) -> tuple[str, ...]:
    """`tuple[str, ...]` 字段：JSON 数组 ⇒ 元组，**保序**（往返冻结录入顺序）。"""
    value = raw[key]
    if not isinstance(value, list):
        raise SpecCodecError(f"{where}.{key} 应为数组，实际是 {type(value).__name__}")
    items: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise SpecCodecError(f"{where}.{key}[{index}] 应为文本，实际是 {type(item).__name__}")
        items.append(item)
    return tuple(items)


def _decode_interval(raw: object, where: str) -> Interval:
    """嵌套 `Interval`（`FormulaCriterion.allowed`）。"""
    body = _as_mapping(raw, where)
    _check_fields(body, where, _INTERVAL_FIELDS)
    return Interval(
        low=_opt_decimal(body, where, "low"),
        low_closed=_flag(body, where, "low_closed"),
        high=_opt_decimal(body, where, "high"),
        high_closed=_flag(body, where, "high_closed"),
    )


def _decode_bands(raw: Mapping[str, object], where: str, key: str) -> tuple[GradeBand, ...]:
    """嵌套 `tuple[GradeBand, ...]`（`GradeCriterion.bands`），保序。"""
    value = raw[key]
    if not isinstance(value, list):
        raise SpecCodecError(f"{where}.{key} 应为数组，实际是 {type(value).__name__}")
    bands: list[GradeBand] = []
    for index, item in enumerate(value):
        band_where = f"{where}.{key}[{index}]"
        body = _as_mapping(item, band_where)
        _check_fields(body, band_where, _GRADE_BAND_FIELDS)
        bands.append(
            GradeBand(
                grade=_text(body, band_where, "grade"),
                low=_opt_decimal(body, band_where, "low"),
                low_closed=_flag(body, band_where, "low_closed"),
                high=_opt_decimal(body, band_where, "high"),
                high_closed=_flag(body, band_where, "high_closed"),
            )
        )
    return tuple(bands)


def _decode_bilateral_tolerance(raw: Mapping[str, object]) -> BilateralTolerance:
    where = "BilateralTolerance"
    _check_fields(raw, where, _BILATERAL_FIELDS)
    return BilateralTolerance(
        nominal=_opt_decimal(raw, where, "nominal"),
        upper_deviation=_opt_decimal(raw, where, "upper_deviation"),
        lower_deviation=_opt_decimal(raw, where, "lower_deviation"),
    )


def _decode_unilateral_upper(raw: Mapping[str, object]) -> UnilateralUpper:
    where = "UnilateralUpper"
    _check_fields(raw, where, _UNILATERAL_UPPER_FIELDS)
    return UnilateralUpper(
        usl=_opt_decimal(raw, where, "usl"),
        closed=_flag(raw, where, "closed"),
    )


def _decode_unilateral_lower(raw: Mapping[str, object]) -> UnilateralLower:
    where = "UnilateralLower"
    _check_fields(raw, where, _UNILATERAL_LOWER_FIELDS)
    return UnilateralLower(
        lsl=_opt_decimal(raw, where, "lsl"),
        closed=_flag(raw, where, "closed"),
    )


def _decode_range(raw: Mapping[str, object]) -> RangeCriterion:
    where = "RangeCriterion"
    _check_fields(raw, where, _RANGE_FIELDS)
    return RangeCriterion(
        low=_opt_decimal(raw, where, "low"),
        low_closed=_flag(raw, where, "low_closed"),
        high=_opt_decimal(raw, where, "high"),
        high_closed=_flag(raw, where, "high_closed"),
    )


def _decode_enum(raw: Mapping[str, object]) -> EnumCriterion:
    where = "EnumCriterion"
    _check_fields(raw, where, _ENUM_FIELDS)
    return EnumCriterion(allowed=_text_tuple(raw, where, "allowed"))


def _decode_grade(raw: Mapping[str, object]) -> GradeCriterion:
    where = "GradeCriterion"
    _check_fields(raw, where, _GRADE_FIELDS)
    return GradeCriterion(
        bands=_decode_bands(raw, where, "bands"),
        allowed=_text_tuple(raw, where, "allowed"),
    )


def _decode_boolean(raw: Mapping[str, object]) -> BooleanCriterion:
    where = "BooleanCriterion"
    _check_fields(raw, where, _BOOLEAN_FIELDS)
    return BooleanCriterion(
        true_tokens=_text_tuple(raw, where, "true_tokens"),
        false_tokens=_text_tuple(raw, where, "false_tokens"),
        expected=_flag(raw, where, "expected"),
    )


def _decode_formula(raw: Mapping[str, object]) -> FormulaCriterion:
    where = "FormulaCriterion"
    _check_fields(raw, where, _FORMULA_FIELDS)
    return FormulaCriterion(
        expression=_text(raw, where, "expression"),
        variables=_text_tuple(raw, where, "variables"),
        allowed=_decode_interval(raw["allowed"], f"{where}.allowed"),
    )


class _Codec(NamedTuple):
    """一个 criterion 类型的登记项：类型 + 解码器（一张表，无兜底）。"""

    criterion_cls: type[Criterion]
    decoder: Callable[[Mapping[str, object]], Criterion]


def _table(*entries: _Codec) -> dict[str, _Codec]:
    """按 dataclass **类名**建表。

    为什么不手写标签字符串：标签必须与类名逐字相同（§11.2），手写就存在「改名了标签
    没改」的漂移口子。由 `entry.criterion_cls.__name__` 派生，让脱钩在结构上不可能 ——
    `Interval` 这类同命名空间的值对象因此天然不在表里，解码它必然 raise。
    """
    return {entry.criterion_cls.__name__: entry for entry in entries}


_CODECS: dict[str, _Codec] = _table(
    _Codec(BilateralTolerance, _decode_bilateral_tolerance),
    _Codec(UnilateralUpper, _decode_unilateral_upper),
    _Codec(UnilateralLower, _decode_unilateral_lower),
    _Codec(RangeCriterion, _decode_range),
    _Codec(EnumCriterion, _decode_enum),
    _Codec(GradeCriterion, _decode_grade),
    _Codec(BooleanCriterion, _decode_boolean),
    _Codec(FormulaCriterion, _decode_formula),
)


def _tag_of(criterion: Criterion) -> str:
    """类型标签 = dataclass 类名；**无兜底**（未登记类型 ⇒ raise）。

    用 `type(...) is` 而非 `isinstance(...)`：8 个 criterion 是闭合联合，
    子类不该借父类的标签混进来。
    """
    for tag, entry in _CODECS.items():
        if type(criterion) is entry.criterion_cls:
            return tag
    raise SpecCodecError(
        f"未登记的标准项类型：{type(criterion).__name__}（闭合联合共 8 类，"
        "codec 无兜底分支 —— 未登记类型不得编码）"
    )


def _load_payload(text: str, where: str) -> Mapping[str, object]:
    """JSON 文本 ⇒ `Mapping`；非法 JSON 一律转成 `SpecCodecError`（fail-closed）。"""
    try:
        loaded: object = json.loads(text)
    except ValueError as exc:
        raise SpecCodecError(f"{where} 载荷不是合法 JSON：{exc}") from exc
    return _as_mapping(loaded, where)


# --------------------------------------------------------------------------- #
# 对外 API                                                                     #
# --------------------------------------------------------------------------- #


def encode_criterion(criterion: Criterion) -> CriterionPayload:
    """把 criterion 编码成落库三元组（类型标签 / JSON 载荷 / 摘要）。

    载荷里 `Decimal` 是**带引号的十进制文本**，不是裸 JSON number：后者会被解析成
    二进制近似值，标准上写下的 `0.1` 就再也读不回来。
    """
    tag = _tag_of(criterion)
    body = _encode_value(criterion)
    payload = json.dumps(body, ensure_ascii=False, sort_keys=True)
    # 摘要只由 `criterion_digest` 一处计算：两处各算一遍迟早会算出两个值，
    # 而「载荷里随附的摘要」与「直接算的摘要」必须是同一个值。
    return CriterionPayload(
        criterion_type=tag,
        payload=payload,
        digest=criterion_digest(criterion),
    )


def decode_criterion(payload: CriterionPayload) -> Criterion:
    """把落库三元组还原成 criterion；任一环节对不上就 raise，**不回退**。

    注意本函数**不校验** `payload.digest`：往返与「未知类型 fail-closed」是 §11.3 要求
    的契约，而「摘要对不对得上」是读侧防漂移的独立动作，由调用方比
    `criterion_digest(decoded) == payload.digest` 完成 —— 两者分开，读侧才可以选择
    「只告警」而不是「整批判定失败」。
    """
    entry = _CODECS.get(payload.criterion_type)
    if entry is None:
        raise SpecCodecError(
            f"未登记的标准项类型：{payload.criterion_type!r}"
            "（未登记类型必须阻断，不得回退成空条件 —— §11.3 第 3 条）"
        )
    return entry.decoder(_load_payload(payload.payload, payload.criterion_type))


def criterion_digest(criterion: Criterion) -> str:
    """内容派生的身份：规范化串的 SHA-256 hex（64 字符）。

    稳定与敏感两个方向都要成立：同内容（含元组换序）⇒ 同摘要；改任一字段 ——
    一个数值、一个闭合布尔、一个 `None` 与 `0` 之别 —— ⇒ 摘要必变。
    与 `encode_criterion(...).digest` 逐字相同（同一次计算，不是两套算法）。
    """
    tag = _tag_of(criterion)
    return sha256(_canonical_string(criterion, tag).encode("utf-8")).hexdigest()
