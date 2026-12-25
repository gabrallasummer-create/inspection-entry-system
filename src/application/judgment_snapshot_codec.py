"""M4-a3 快照严格解析与交叉校验（范围 §4.7.7 / 契约一 §4.8.1）。

为什么要有这一个模块
--------------------

M4-a2 把两份快照落进了 ``judgment_run``（``input_snapshot`` / ``context_snapshot``），
但**解析它们的代码只存在于测试侧**（``tests/unit/test_judgment_access_service.py`` 的
``_reconstruct_input`` / ``_reconstruct_context``）。测试侧的解析器用 ``assert`` 表达
"格式不对就炸"，这对**一次性证明**够用，对**产品能力**不够：

* 它不区分失败原因（截断 / 重复键 / 类型错 / 尾部残余，全是同一个 AssertionError）；
* 它没有"校验"这一层 —— 只证明"能解析出来"，没证明"解析出来的就是当年那套"；
* ``assert`` 在 ``-O`` 下会被摘掉（本仓不跑 ``-O``，但产品代码不该靠这个假设）。

本模块把那条线格式的逆变换提升为**产品函数**，并加上第 3 版定的六条交叉校验（C1–C6）。

三条硬规矩（本模块的立身之本）
------------------------------

1. **严格**：截断、重复键、错误类型、未消费尾部、键集合不精确 ⇒ ``raise SnapshotError``。
   **不填默认值、不返回"部分解析"的结果、不做隐式类型转换**
   （``bool(1)`` / ``str(None)`` / ``entry.get("is_ctq", False)`` 这类"看起来能用"的写法
   全不是严格：它们把"这一项当时到底是什么"换成了"我猜它大概是什么"）。
   理由：一份解析不出来的快照只可能是「数据损坏」或「格式契约变了」；这两种情形
   都必须**显式暴露**，静默降级会把"对不上的历史"显示成"一致的历史"。
2. **异常不逃逸**：任何**非** ``SnapshotError`` 的异常都在两个公开入口被收口。
   枚举构造抛 ``ValueError``、判据解码抛 ``SpecCodecError``、十进制造不出来抛
   ``InvalidOperation`` —— 不接住它们，CLI 会吐 traceback 而不是退出码，调用方
   拿不到可判定的结论。收口后统一用 ``REASON_UNEXPECTED`` 兜住没穷举到的形态。
2. **不复用封存侧的编码函数**：解析是**独立重写一遍**逆变换（照测试侧的既有实现
   提升），不是把 ``_canonical_input_of`` 反过来调。解析与编码同源 = 回读，不叫重建。
3. **只解析，不判定**：本模块不碰判定内核。

为什么"缺省值"在这里是最危险的选项
----------------------------------

缺失的旧快照（``context_snapshot == ""``，见 F7）**是真实分支** —— 语境快照列由迁移
``7a1c9e5d2b64`` 新增，那之前的运行没有它。若这里返回"空策略 + 空标准项"，复现会
拿一套**凭空造出来的**判据去跑，然后报"一致"—— 把「无法复现」显示成「已复现」，
这正是第 3 版 §4.7.7 要堵的那类假信号。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any

from src.application.judgment_service import Reading, spec_digest_of
from src.application.spec_codec import (
    CriterionPayload,
    SpecCodecError,
    criterion_digest,
    decode_criterion,
)
from src.domain.judgment.types import (
    CompareTarget,
    JudgmentPolicy,
    SpecItem,
    StandardKind,
)

#: 交叉校验的失败码（出现在 `SnapshotVerification.failed_checks` 里）。
CHECK_C1_INPUT_DIGEST = "c1_input_digest"
CHECK_C2_POLICY_DIGEST = "c2_policy_digest"
CHECK_C3_SPEC_DIGEST = "c3_spec_digest"
CHECK_C4_CRITERION_DIGEST = "c4_criterion_digest"
CHECK_C5_RUN_IDENTITY = "c5_run_identity"

#: 标准项版本：**身份链的第四环**，单独出码而不是并进 `c5_run_identity`。
#:
#: 为什么它必须有自己的码（而不是被 C1–C5 顺带覆盖）：`spec_digest_of` 的入串里
#: **没有** `spec_version`（它是版本的**身份**，不是版本的**内容**），C3 / C4 都吃不到
#: 它；C5 只看 `input_snapshot` 那一段。于是「把某一项的 `spec_version` 改成另一个版本」
#: 能让「这份快照自称哪一版」与「快照里每一项自称哪一版」分叉而五条 C 校验全绿 ——
#: 这一环此前**没有任何校验**。断的是哪一项、与运行行对不上，是两回事，
#: 合并成一个码就分不清了（与 `judgment_replay` 里 `compute_blocked` /
#: `run_view_missing` 各自单独出码同一条规矩）。
CHECK_ITEM_SPEC_VERSION = "item_spec_version"

#: `SnapshotError.reason` 的全部取值（解析器的四类拒绝 + 空快照 + 计数不符 +
#: 判据载荷解不出来 + 兜底）。
REASON_EMPTY_SNAPSHOT = "empty_snapshot"
REASON_TRUNCATED = "truncated"
REASON_UNCONSUMED_TAIL = "unconsumed_tail"
REASON_DUPLICATE_KEY = "duplicate_key"
REASON_WRONG_TYPE = "wrong_type"
REASON_COUNT_MISMATCH = "count_mismatch"
#: 判据载荷本体解不出来（`decode_criterion` 抛 `SpecCodecError`，不是 `SnapshotError`）。
REASON_CRITERION_DECODE = "criterion_decode_failed"
#: 兜底：出现了**列举不全**的失败形态时用这个码（不让它以异常形态逃逸出去）。
REASON_UNEXPECTED = "unexpected_error"

#: `input_snapshot` 的固定段名（顺序即 `_canonical_input_of` 的入串顺序）。
_SEGMENT_BATCH_ID = "batch_id"
_SEGMENT_READINGS = "readings"
_SEGMENT_FIELD_ITEM_MAP = "field_item_map"
_SEGMENT_SPEC_VERSION = "spec_version"
_SEGMENT_POLICY_VERSION = "policy_version"
_SEGMENT_SPEC_DIGEST = "spec_digest"

#: 一条读数的十二个输入维度（与 `judgment_service._reading_entries` 一一对应）。
READING_DIMENSIONS: tuple[str, ...] = (
    "page_no",
    "field_name",
    "raw_text",
    "normalized_value",
    "unit",
    "value_qualifier",
    "value_uncertainty",
    "uncertainty_invalid",
    "needs_review",
    "review_reasons",
    "group_key",
    "record_no",
)


class SnapshotError(Exception):
    """快照解析失败 —— **可判定的拒绝**，不是"解析出一个大概"。

    `reason` 取上面六个常量之一；`detail` 给出可定位的原文片段（不 echo 整份快照：
    它可能很大，且 echo 全文无助于定位）。
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason if not detail else f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True, slots=True)
class InputSnapshot:
    """`input_snapshot` 的解析结果 —— 六段结构，一段不少。"""

    batch_id: str
    readings: tuple[Reading, ...]
    field_item_map: Mapping[str, str]
    spec_version: str | None
    policy_version: str
    spec_digest: str


@dataclass(frozen=True, slots=True)
class ContextSnapshot:
    """`context_snapshot` 的解析结果。

    `criterion_digests` 与 `spec_items` **逐条对齐**：它们是快照里那一枚
    ``criterion_digest`` 的原文，供 C4 与「重建后重算的摘要」比对。放在这里而不是
    让调用方自己再从 JSON 里翻一遍，是为了让 C4 无法被绕过。
    """

    policy: JudgmentPolicy
    spec_version: str | None
    spec_digest: str
    spec_items: tuple[SpecItem, ...]
    criterion_digests: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SnapshotVerification:
    """交叉校验的结果。

    C1–C5 在此；C6 的"解析器严格性"由 `SnapshotError` 承载（解析失败根本走不到本函数）。
    此外还有 `CHECK_ITEM_SPEC_VERSION` —— 标准项版本这一环**没有**摘要能覆盖它，
    单独出码（见该常量的注释）。
    """

    ok: bool
    failed_checks: tuple[str, ...]


# --------------------------------------------------------------------------- #
# 长度前缀块：`<长度>:<文本>`                                                   #
# --------------------------------------------------------------------------- #


def _is_ascii_digit(char: str) -> bool:
    """**只认** `0`–`9` —— 用 `str.isdigit()` 是不够的。

    `"١".isdigit()` 为真、`int("١") == 1`（Python 认全角、阿拉伯-印度数字等一批
    Unicode 十进制数字）。编码侧产出**永不使用**这些字符，所以一条能走到它们的长度
    前缀只可能来自损坏或伪造；若照 `isdigit()` 放行，坏串会被解析成一份"看起来正常"
    的结果 —— 那正是本模块立三条硬规矩要堵的事。
    """

    return "0" <= char <= "9"


def _ascii_digits(text: str) -> bool:
    """整串是不是**非空**且**纯 ASCII 十进制数字**。"""
    return bool(text) and all(_is_ascii_digit(char) for char in text)


def _digits_prefix(text: str, pos: int) -> tuple[int, int]:
    """从 `pos` 读一段**纯十进制数字** ⇒ `(值, 冒号位置)`。

    只认 `0-9`：不认 `+` / `-` / 空格 / 下划线（`int()` 全都认，但规范化串一个都不会
    产出）；空串与前导零同样拒绝 —— 它们只可能来自损坏或伪造。
    """
    start = pos
    while pos < len(text) and _is_ascii_digit(text[pos]):
        pos += 1
    digits = text[start:pos]
    if not digits:
        raise SnapshotError(
            REASON_TRUNCATED, f"位置 {start} 处没有长度前缀：{text[start : start + 16]!r}"
        )
    if len(digits) > 1 and digits[0] == "0":
        raise SnapshotError(REASON_WRONG_TYPE, f"长度前缀带前导零：{digits!r}")
    if pos >= len(text) or text[pos] != ":":
        raise SnapshotError(REASON_TRUNCATED, f"长度前缀后没有冒号：{digits!r}")
    return int(digits), pos


def unwrap_one(text: str, pos: int) -> tuple[str, int]:
    """从 `pos` 解一个 `_wrap_text` 块 ⇒ `(原文, 新位置)`；越界即 `truncated`。

    这里**不**用 `text.index(":")`：那会在值里含冒号时找到**错误的**冒号，把损坏的
    串解析成一份"看起来正常"的结果。长度前缀必须紧跟着冒号，且长度必须落在剩余
    文本之内 —— 两条都不成立就是截断。
    """
    length, colon = _digits_prefix(text, pos)
    start = colon + 1
    end = start + length
    if end > len(text):
        raise SnapshotError(
            REASON_TRUNCATED, f"声明长度 {length} 超出剩余文本 {len(text) - start} 字节"
        )
    return text[start:end], end


def unwrap_all(text: str) -> tuple[str, ...]:
    """整串块流 ⇒ 逐个原文；**必须正好耗尽**，残余 ⇒ `unconsumed_tail`。"""
    chunks: list[str] = []
    pos = 0
    while pos < len(text):
        chunk, pos = unwrap_one(text, pos)
        chunks.append(chunk)
    return tuple(chunks)


# --------------------------------------------------------------------------- #
# 标量 / 元组 / 条目表                                                          #
# --------------------------------------------------------------------------- #


def unrender_scalar(text: str) -> str | bool | None:
    """`n` / `b0` / `b1` / `s<原文>` 的逆变换；其它形态 ⇒ `wrong_type`。"""
    if text == "n":
        return None
    if text == "b0":
        return False
    if text == "b1":
        return True
    if text.startswith("s"):
        return text[1:]
    raise SnapshotError(REASON_WRONG_TYPE, f"无法识别的标量与类型字符：{text[:16]!r}")


def unrender_tuple(text: str) -> tuple[str, ...]:
    """`t<条数>` + 逐个长度前缀；**条数只取一位**（与 `_render_tuple` 同口径）。

    只取一位不是偷懒：`_render_tuple` 的条数前缀与后面的长度前缀同为数字且无分隔符，
    条数 ≥ 10 时编码本身就有歧义。这里照编码侧同一口径取一位，并在解析后**强制耗尽**
    输入 —— 若条数实际 ≥ 10，耗尽检查必然失败，于是报 `unconsumed_tail` 而不是
    静默给出一个错位数。
    """
    if not text.startswith("t"):
        raise SnapshotError(REASON_WRONG_TYPE, f"元组串必须以 t 开头：{text[:16]!r}")
    if len(text) < 2 or not _is_ascii_digit(text[1]):
        raise SnapshotError(REASON_WRONG_TYPE, f"元组串缺少条数前缀：{text[:16]!r}")
    count = int(text[1])
    rest = text[2:]
    items: list[str] = []
    pos = 0
    for _ in range(count):
        chunk, pos = unwrap_one(rest, pos)
        items.append(chunk)
    if pos != len(rest):
        raise SnapshotError(
            REASON_UNCONSUMED_TAIL,
            f"元组解析后剩余 {len(rest) - pos} 字节（条数前缀只取一位，"
            f"实际条数可能 ≥ 10）：{rest[pos : pos + 16]!r}",
        )
    values: list[str] = []
    for item in items:
        scalar = unrender_scalar(item)
        if scalar is None or isinstance(scalar, bool):
            raise SnapshotError(REASON_WRONG_TYPE, f"元组元素不是文本：{item[:16]!r}")
        values.append(scalar)
    return tuple(values)


def unrender_entries(text: str) -> dict[str, str]:
    """`"<条数>\\n<键长>:<键>=<值长>:<值>…"` 的逆变换。

    三处严格：① 条目数前缀必须与实际条数相等（不等 ⇒ `count_mismatch`）；
    ② 同一键出现两次 ⇒ `duplicate_key`（**不**接受后者覆盖前者）；
    ③ 键与值都必须各自带长度前缀。
    """
    if text == "0":
        return {}
    count_text, sep, body = text.partition("\n")
    if not sep:
        raise SnapshotError(REASON_TRUNCATED, f"条目表缺少换行分隔：{text[:16]!r}")
    if not _ascii_digits(count_text):
        raise SnapshotError(REASON_WRONG_TYPE, f"条目数前缀不是十进制：{count_text[:16]!r}")
    entries = body.split("\n")
    if len(entries) != int(count_text):
        raise SnapshotError(
            REASON_COUNT_MISMATCH, f"条目数前缀 {count_text} 与实际 {len(entries)} 条不符"
        )
    rebuilt: dict[str, str] = {}
    for entry in entries:
        key_chunk, pos = unwrap_one(entry, 0)
        if pos >= len(entry) or entry[pos] != "=":
            raise SnapshotError(REASON_TRUNCATED, f"条目缺少键值分隔符：{entry[:16]!r}")
        value_chunk, end = unwrap_one(entry, pos + 1)
        if end != len(entry):
            raise SnapshotError(
                REASON_UNCONSUMED_TAIL, f"条目解析后仍有残余：{entry[end : end + 16]!r}"
            )
        if key_chunk in rebuilt:
            raise SnapshotError(REASON_DUPLICATE_KEY, f"重复键：{key_chunk!r}")
        rebuilt[key_chunk] = value_chunk
    return rebuilt


def _require(entries: Mapping[str, str], key: str) -> str:
    if key not in entries:
        raise SnapshotError(REASON_TRUNCATED, f"读数缺少维度：{key}")
    return entries[key]


def _optional_text(entries: Mapping[str, str], key: str) -> str | None:
    value = unrender_scalar(_require(entries, key))
    return None if value is None else str(value)


def _flag(entries: Mapping[str, str], key: str) -> bool:
    value = unrender_scalar(_require(entries, key))
    if not isinstance(value, bool):
        raise SnapshotError(REASON_WRONG_TYPE, f"{key} 不是布尔：{value!r}")
    return value


def _int_field(entries: Mapping[str, str], key: str) -> int:
    text = _optional_text(entries, key)
    if text is None:
        raise SnapshotError(REASON_WRONG_TYPE, f"{key} 为空，无法还原整数")
    try:
        return int(text)
    except ValueError as exc:
        raise SnapshotError(REASON_WRONG_TYPE, f"{key} 不是整数文本：{text!r}") from exc


def reading_from_entries(entries: Mapping[str, str]) -> Reading:
    """一条读数的十二维 ⇒ `Reading`（缺一维即 `truncated`）。"""
    raw_record_no = unrender_scalar(_require(entries, "record_no"))
    return Reading(
        page_no=_int_field(entries, "page_no"),
        field_name=str(_optional_text(entries, "field_name")),
        raw_text=str(_optional_text(entries, "raw_text")),
        normalized_value=_optional_text(entries, "normalized_value"),
        unit=_optional_text(entries, "unit"),
        value_qualifier=str(_optional_text(entries, "value_qualifier")),
        value_uncertainty=_optional_text(entries, "value_uncertainty"),
        uncertainty_invalid=_flag(entries, "uncertainty_invalid"),
        needs_review=_flag(entries, "needs_review"),
        review_reasons=unrender_tuple(_require(entries, "review_reasons")),
        group_key=_optional_text(entries, "group_key"),
        record_no=None if raw_record_no is None else _int_field(entries, "record_no"),
    )


def _missing_dimensions(entries: Mapping[str, str]) -> tuple[str, ...]:
    return tuple(name for name in READING_DIMENSIONS if name not in entries)


def _reading_from_chunk(chunk: str) -> Reading:
    entries = unrender_entries(chunk)
    missing = _missing_dimensions(entries)
    if missing:
        raise SnapshotError(REASON_TRUNCATED, f"读数缺少维度：{','.join(missing)}")
    extra = tuple(sorted(set(entries) - set(READING_DIMENSIONS)))
    if extra:
        # 多出来的键只可能是格式契约变了 —— 报，而不是忽略后继续。
        raise SnapshotError(REASON_UNCONSUMED_TAIL, f"读数出现未知维度：{','.join(extra)}")
    return reading_from_entries(entries)


# --------------------------------------------------------------------------- #
# 两份快照                                                                      #
# --------------------------------------------------------------------------- #


def _segment(chunk: str, name: str) -> str:
    key, sep, value = chunk.partition("=")
    if not sep or key != name:
        raise SnapshotError(REASON_TRUNCATED, f"期望段 {name}，实际 {key or chunk[:16]!r}")
    return value


def parse_input_snapshot(text: str) -> InputSnapshot:
    """`input_snapshot` ⇒ 六段结构；任何不合规 ⇒ `SnapshotError`。

    段序是**契约的一部分**（照 `_canonical_input_of`）：
    `batch_id` / `readings=<条数>` / N 条读数 / `field_item_map` / `spec_version` /
    `policy_version` / `spec_digest`。段数不对、段名不对、读数条数与前缀不符，都拒绝。
    """
    if text == "":
        raise SnapshotError(REASON_EMPTY_SNAPSHOT, "input_snapshot 为空串（没有快照）")
    try:
        return _parse_input_snapshot(text)
    except SnapshotError:
        raise
    except Exception as exc:
        # 与 `parse_context_snapshot` 同一层兜底：**不**让未知形态以原始异常逃逸。
        raise SnapshotError(REASON_UNEXPECTED, f"{type(exc).__name__}: {exc}") from exc


def _parse_input_snapshot(text: str) -> InputSnapshot:
    chunks = unwrap_all(text)
    if len(chunks) < 2:
        raise SnapshotError(REASON_TRUNCATED, f"块数 {len(chunks)} < 2")
    batch_id = _segment(chunks[0], _SEGMENT_BATCH_ID)
    count_text = _segment(chunks[1], _SEGMENT_READINGS)
    if not _ascii_digits(count_text):
        raise SnapshotError(REASON_WRONG_TYPE, f"readings 条数不是十进制：{count_text!r}")
    count = int(count_text)
    # 固定骨架 6 块：batch_id / readings 条数 / field_item_map / spec_version /
    # policy_version / spec_digest；读数 N 块插在中间 ⇒ 总数 N + 6。
    if len(chunks) != count + 6:
        raise SnapshotError(
            REASON_COUNT_MISMATCH,
            f"读数条数前缀 {count} ⇒ 期望 {count + 6} 块，实际 {len(chunks)} 块",
        )
    readings = tuple(_reading_from_chunk(chunk) for chunk in chunks[2 : 2 + count])
    field_item_map = unrender_entries(_segment(chunks[2 + count], _SEGMENT_FIELD_ITEM_MAP))
    spec_version = _segment(chunks[3 + count], _SEGMENT_SPEC_VERSION)
    policy_version = _segment(chunks[4 + count], _SEGMENT_POLICY_VERSION)
    spec_digest = _segment(chunks[5 + count], _SEGMENT_SPEC_DIGEST)
    return InputSnapshot(
        batch_id=batch_id,
        readings=readings,
        field_item_map=field_item_map,
        # `spec_version` 为 "None" 只可能是阻断路径真的写了这个串；空串一律视为 None。
        spec_version=None if spec_version == "" else spec_version,
        policy_version=policy_version,
        spec_digest=spec_digest,
    )


def _is_json_object(value: object, *, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SnapshotError(REASON_WRONG_TYPE, f"{where} 不是 JSON 对象：{_type_name(value)}")
    return value


def _type_name(value: object) -> str:
    return type(value).__name__


def _require_key(payload: Mapping[str, Any], key: str, *, where: str) -> Any:
    """缺键 ⇒ `truncated`（内容不全），**不填默认值**。"""
    if key not in payload:
        raise SnapshotError(REASON_TRUNCATED, f"{where} 缺键：{key}")
    return payload[key]


def _str_field(payload: Mapping[str, Any], key: str, *, where: str) -> str:
    value = _require_key(payload, key, where=where)
    if not isinstance(value, str):
        raise SnapshotError(REASON_WRONG_TYPE, f"{where} 的 {key} 不是字符串：{_type_name(value)}")
    return value


def _optional_str_field(payload: Mapping[str, Any], key: str, *, where: str) -> str | None:
    value = _require_key(payload, key, where=where)
    if value is None:
        return None
    if not isinstance(value, str):
        raise SnapshotError(
            REASON_WRONG_TYPE, f"{where} 的 {key} 不是字符串或 null：{_type_name(value)}"
        )
    return value


def _bool_field(payload: Mapping[str, Any], key: str, *, where: str) -> bool:
    """必须是**真布尔** —— 不接受 `0/1` / `"true"` 这类会被 `bool()` 静默转换的值。"""
    value = _require_key(payload, key, where=where)
    if not isinstance(value, bool):
        raise SnapshotError(REASON_WRONG_TYPE, f"{where} 的 {key} 不是布尔：{_type_name(value)}")
    return value


def _int_field_json(payload: Mapping[str, Any], key: str, *, where: str) -> int:
    value = _require_key(payload, key, where=where)
    # `bool` 是 `int` 的子类 —— `isinstance(True, int)` 为真，必须单独排除。
    if isinstance(value, bool) or not isinstance(value, int):
        raise SnapshotError(REASON_WRONG_TYPE, f"{where} 的 {key} 不是整数：{_type_name(value)}")
    # `int(value)` 而不是 `return value`：上面两个 `isinstance` 已经把类型夹死了，
    # 但 mypy 看到的是从 `Any` 里取出来的值，这里再夹一次 ⇒ 出参类型是真的 `int`。
    return int(value)


def _decimal_of(text: str, *, where: str) -> Decimal:
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise SnapshotError(REASON_WRONG_TYPE, f"{where} 不是十进制文本：{text[:16]!r}") from exc


def _decimal_field(payload: Mapping[str, Any], key: str, *, where: str) -> Decimal:
    return _decimal_of(_str_field(payload, key, where=where), where=f"{where} 的 {key}")


def _exact_keys(payload: Mapping[str, Any], expected: frozenset[str], *, where: str) -> None:
    """键集合必须**精确相等**：少一个 ⇒ `truncated`，多一个 ⇒ `unconsumed_tail`。

    为什么"忽略不认识的键"在这里不可接受：多出来的键只可能是**格式契约变了**。
    照旧口径忽略它，解析出来的东西名字上符合旧契约，实际已经不是当年那一份 ——
    与 `_reading_from_chunk` 拒绝未知维度是同一条规矩，只是这里检查的是 JSON 层。

    `expected` 取生产 encoding 侧真正写出的集合（`_canonical_context_of` /
    `_policy_entries` / `_spec_item_entries`），刻意在将来新增键时也**必须同步改这里**。
    """
    actual = set(payload)
    missing = sorted(expected - actual)
    if missing:
        raise SnapshotError(REASON_TRUNCATED, f"{where} 缺键：{','.join(missing)}")
    extra = sorted(actual - expected)
    if extra:
        raise SnapshotError(REASON_UNCONSUMED_TAIL, f"{where} 出现未知键：{','.join(extra)}")


#: 生产 `_canonical_context_of` 写出的顶层四键（`judgment_service.py:806-811`）。
_CONTEXT_KEYS = frozenset({"policy", "spec_digest", "spec_items", "spec_version"})
#: 生产 `_policy_entries` 写出的四键（`judgment_service.py:826-837`）。
_POLICY_KEYS = frozenset(
    {"formula_precision", "minor_band_width_ratio", "unit_dimensions", "unit_table"}
)
#: 生产 `_spec_item_entries` 写出的十一键（`judgment_service.py:849-861`）。
_SPEC_ITEM_KEYS = frozenset(
    {
        "compare_target",
        "criterion_digest",
        "criterion_payload",
        "criterion_type",
        "is_ctq",
        "item_code",
        "item_name",
        "spec_item_id",
        "spec_version",
        "standard_kind",
        "unit",
    }
)


def _str_mapping_of(payload: Mapping[str, Any], key: str, *, where: str) -> dict[str, str] | None:
    """一个「值是文本」的映射 ⇒ **逐值严格重建**；`null` ⇒ `None`（不是 `{}`）。

    **只查"是不是 JSON 对象"是不够的**（这是本次返修要堵的口子）：`unit_table` /
    `unit_dimensions` 的类型是 `Mapping[str, str] | None`，而 JSON 能表达
    `{"mm": 1}` / `{"mm": true}` / `{"mm": null}` 这些**不是字符串**的值。
    把原始 dict 原样塞进 `JudgmentPolicy` 有两处害处：

    * 类型契约被静默破坏 —— 下游（``engine.py:743`` / ``:954``）拿到的是
      `int` / `bool` / `None`，却按 `str` 的语义去用；
    * **摘要分不出来**：`policy_digest` 的入串是 `len(str(v))` + `v`
      （``types.py:460``），`{"mm": 1}` 与 `{"mm": "1"}` 渲染出**逐字节相同**的串
      ⇒ 两份类型不同、语义可能不同的策略拥有同一个 `policy_digest`，
      C2 因此**不可能**发现这个差别。

    所以这里逐个值查 `isinstance(value, str)`：不填默认值、不做 `str(value)` 强转。
    """
    raw = payload[key]
    if raw is None:
        return None
    table = _is_json_object(raw, where=f"{where}.{key}")
    built: dict[str, str] = {}
    for name, value in table.items():
        if not isinstance(value, str):
            raise SnapshotError(
                REASON_WRONG_TYPE,
                f"{where}.{key}[{name!r}] 不是字符串：{_type_name(value)}",
            )
        built[name] = value
    return built


def _unit_table_from(payload: Mapping[str, Any]) -> dict[str, Decimal] | None:
    """`unit_table` ⇒ 逐值先过字符串关（上面那一层），再逐个转十进制。"""
    texts = _str_mapping_of(payload, "unit_table", where="policy")
    if texts is None:
        return None
    return {
        name: _decimal_of(text, where=f"policy.unit_table[{name!r}]")
        for name, text in texts.items()
    }


def _policy_from(payload: Mapping[str, Any]) -> JudgmentPolicy:
    _exact_keys(payload, _POLICY_KEYS, where="policy")
    return JudgmentPolicy(
        minor_band_width_ratio=_decimal_field(payload, "minor_band_width_ratio", where="policy"),
        formula_precision=_int_field_json(payload, "formula_precision", where="policy"),
        unit_table=_unit_table_from(payload),
        unit_dimensions=_str_mapping_of(payload, "unit_dimensions", where="policy"),
    )


def _criterion_of(entry: Mapping[str, Any], *, where: str) -> Any:
    """解判据载荷本体；`decode_criterion` 抛的 `SpecCodecError` **不是** `SnapshotError`。

    不接住它，一个未登记的条件类型会让整个 CLI 以未捕获异常崩掉（traceback 而不是
    退出码）—— 这正是"异常逃逸"要堵的那类口子。
    """
    try:
        return decode_criterion(
            CriterionPayload(
                _str_field(entry, "criterion_type", where=where),
                _str_field(entry, "criterion_payload", where=where),
                _str_field(entry, "criterion_digest", where=where),
            )
        )
    except SpecCodecError as exc:
        raise SnapshotError(REASON_CRITERION_DECODE, f"{where} 的判据载荷解不出来：{exc}") from exc


def _spec_item_of(entry: Mapping[str, Any], *, index: int) -> SpecItem:
    where = f"spec_items[{index}]"
    _is_json_object(entry, where=where)
    _exact_keys(entry, _SPEC_ITEM_KEYS, where=where)
    # 枚举构造对未登记取值抛 `ValueError` —— 同样必须落成受控原因。
    try:
        standard_kind = StandardKind(_str_field(entry, "standard_kind", where=where))
    except ValueError as exc:
        raise SnapshotError(
            REASON_WRONG_TYPE, f"{where} 的 standard_kind 不是已登记取值：{exc}"
        ) from exc
    try:
        compare_target = CompareTarget(_str_field(entry, "compare_target", where=where))
    except ValueError as exc:
        raise SnapshotError(
            REASON_WRONG_TYPE, f"{where} 的 compare_target 不是已登记取值：{exc}"
        ) from exc
    return SpecItem(
        spec_item_id=_str_field(entry, "spec_item_id", where=where),
        spec_version=_str_field(entry, "spec_version", where=where),
        standard_kind=standard_kind,
        item_code=_str_field(entry, "item_code", where=where),
        item_name=_str_field(entry, "item_name", where=where),
        unit=_optional_str_field(entry, "unit", where=where),
        is_ctq=_bool_field(entry, "is_ctq", where=where),
        compare_target=compare_target,
        criterion=_criterion_of(entry, where=where),
    )


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise SnapshotError(REASON_DUPLICATE_KEY, f"context_snapshot 重复键：{key!r}")
        seen[key] = value
    return seen


def parse_context_snapshot(text: str) -> ContextSnapshot:
    """`context_snapshot` ⇒ 策略 / 版本 / 标准项本体 / 每项的 `criterion_digest`。

    严格性由五处保证：① `object_pairs_hook` 拒绝重复键；② `json.loads` 本身拒绝
    尾部残余；③ **键集合精确相等**（缺键不算"填默认值"，多键不算"忽略未知"）；
    ④ 逐项**显式类型检查**（真布尔 / 真整数 / 文本，不做隐式转换）；
    ⑤ 枚举构造与判据解码抛的原生异常全部落成受控的 `SnapshotError`。
    """
    if text == "":
        raise SnapshotError(REASON_EMPTY_SNAPSHOT, "context_snapshot 为空串（没有快照）")
    try:
        return _parse_context_snapshot(text)
    except SnapshotError:
        raise
    except Exception as exc:
        # 兜底：上面五处穷举了已知形态，这一层兜的是**没穷举到**的那些。
        # 让它逃逸会让 CLI 吐 traceback 而不是退出码，调用方拿不到可判定的结论。
        raise SnapshotError(REASON_UNEXPECTED, f"{type(exc).__name__}: {exc}") from exc


def _parse_context_snapshot(text: str) -> ContextSnapshot:
    try:
        payload_obj: Any = json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except SnapshotError:
        raise
    except (ValueError, RecursionError) as exc:
        # 截断的 JSON、尾部残余、嵌套过深都落在这里 —— 三者都无法进一步区分成因，
        # 如实转译，不猜。
        raise SnapshotError(REASON_TRUNCATED, f"context_snapshot 不是合法 JSON：{exc}") from exc
    payload = _is_json_object(payload_obj, where="context_snapshot")
    _exact_keys(payload, _CONTEXT_KEYS, where="context_snapshot")
    raw_items = payload["spec_items"]
    if not isinstance(raw_items, list):
        raise SnapshotError(REASON_TRUNCATED, f"spec_items 不是 JSON 数组：{_type_name(raw_items)}")
    items: list[SpecItem] = []
    digests: list[str] = []
    for index, entry in enumerate(raw_items):
        entry_map = _is_json_object(entry, where=f"spec_items[{index}]")
        items.append(_spec_item_of(entry_map, index=index))
        digests.append(_str_field(entry_map, "criterion_digest", where=f"spec_items[{index}]"))
    raw_spec_version = payload["spec_version"]
    if raw_spec_version is not None and not isinstance(raw_spec_version, str):
        raise SnapshotError(
            REASON_WRONG_TYPE,
            f"context_snapshot 的 spec_version 不是字符串或 null：{_type_name(raw_spec_version)}",
        )
    return ContextSnapshot(
        policy=_policy_from(_is_json_object(payload["policy"], where="policy")),
        spec_version=raw_spec_version,
        spec_digest=_str_field(payload, "spec_digest", where="context_snapshot"),
        spec_items=tuple(items),
        criterion_digests=tuple(digests),
    )


# --------------------------------------------------------------------------- #
# 读数摘要（只含读数，不含其它五类输入）                                          #
# --------------------------------------------------------------------------- #


def canonical_readings_text(readings: Sequence[Reading]) -> str:
    """只由「条数 + 每条十二维」组成的规范化文本（**刻意不含**其它五类输入）。

    为什么不能拿 `input_digest` 当"读数有没有变"的判据：它一个值混了六类输入
    （读数 / 映射 / 版本 / 策略 / 标准内容 / 批次号）。这里只取读数那一类，
    于是"改映射不改读数"时它**不变**、`input_digest` **变** —— 两个判据必须能分开。
    """
    parts = [
        f"{len(readings)}",
    ]
    for reading in readings:
        entries = {
            "page_no": f"s{reading.page_no}",
            "field_name": f"s{reading.field_name}",
            "raw_text": f"s{reading.raw_text}",
            "normalized_value": "n"
            if reading.normalized_value is None
            else f"s{reading.normalized_value}",
            "unit": "n" if reading.unit is None else f"s{reading.unit}",
            "value_qualifier": f"s{reading.value_qualifier}",
            "value_uncertainty": (
                "n" if reading.value_uncertainty is None else f"s{reading.value_uncertainty}"
            ),
            "uncertainty_invalid": "b1" if reading.uncertainty_invalid else "b0",
            "needs_review": "b1" if reading.needs_review else "b0",
            "review_reasons": "t"
            + str(len(reading.review_reasons))
            + "".join(f"{len(item)}:s{item}" for item in sorted(reading.review_reasons)),
            "group_key": "n" if reading.group_key is None else f"s{reading.group_key}",
            "record_no": "n" if reading.record_no is None else f"s{reading.record_no}",
        }
        parts.append("\n".join(f"{key}={value}" for key, value in sorted(entries.items())))
    return "\n".join(parts)


def readings_digest_of(readings: Sequence[Reading]) -> str:
    """`canonical_readings_text` 的 sha256 —— 「读数有没有被改」的唯一判据。"""
    return sha256(canonical_readings_text(readings).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# 六条交叉校验                                                                  #
# --------------------------------------------------------------------------- #


def verify_snapshots(
    *,
    input_text: str,
    input_digest: str,
    parsed_input: InputSnapshot,
    parsed_context: ContextSnapshot,
    run_batch_id: str,
    run_spec_version: str | None,
    run_policy_version: str,
    policy_digest_of: Any,
) -> SnapshotVerification:
    """C1–C5 + 标准项版本逐条跑；**不抛异常** —— 失败落在 `failed_checks` 里。

    C6（解析器严格性）不在这里：解析失败必然已经 `raise SnapshotError`，
    调用方拿不到 `parsed_*`，也就走不到本函数。

    身份链一共四环，**每一环都要比**：运行行 ↔ `input_snapshot` ↔ `context_snapshot`
    ↔ 每个标准项自称的 `spec_version`。少比任何一环，就有一条改了不留痕的路径。

    `policy_digest_of` 由调用方注入（`src.domain.judgment.types.policy_digest`）：
    本模块不 import 它，是为了让"策略摘要"这一条可以被用例替换成会失败的替身，
    从而证明 C2 真被跑过（而不是恒真）。
    """
    failed: list[str] = []

    # C1：快照可回算出摘要 ⇒ 改快照而摘要不变不可能。
    if sha256(input_text.encode("utf-8")).hexdigest() != input_digest:
        failed.append(CHECK_C1_INPUT_DIGEST)

    # C2：重建的策略重算 policy_digest ⇒ 必须等于运行行的 policy_version。
    if str(policy_digest_of(parsed_context.policy)) != run_policy_version:
        failed.append(CHECK_C2_POLICY_DIGEST)

    # C3：spec_digest 三处同源 —— 重算 / context / input_snapshot。
    recomputed_spec = spec_digest_of(parsed_context.spec_items)
    if (
        recomputed_spec != parsed_context.spec_digest
        or parsed_context.spec_digest != parsed_input.spec_digest
    ):
        failed.append(CHECK_C3_SPEC_DIGEST)

    # C4：每一项重建后的判据重算 digest ⇒ 等于快照里那一枚。
    if any(
        criterion_digest(item.criterion) != digest
        # `strict=True`：项数与摘要数**必须**相等，长度不等时静默截断会让 C4 漏检
        # （少一枚摘要 ⇒ 那一项根本没比）。
        for item, digest in zip(
            parsed_context.spec_items, parsed_context.criterion_digests, strict=True
        )
    ):
        failed.append(CHECK_C4_CRITERION_DIGEST)

    # C5：运行行 ↔ 输入快照 ↔ 语境快照 的身份一致（批次 / 版本 / 策略版本）。
    #
    # 语境快照这一侧**此前根本没比**：它只被 C3 间接碰到（`spec_digest` 三处同源），
    # 但 `spec_digest_of` 的入串里没有 `spec_version` ⇒ 语境侧的 `spec_version`
    # 被改成另一个版本时 C3 不红、C1/C2/C4 也不红 ⇒ 三方身份里有一路可以被改而不留痕。
    # 补上这一路后，"运行行 / 输入快照 / 语境快照"才真是同一个身份。
    if (
        parsed_input.batch_id != run_batch_id
        or parsed_input.spec_version != run_spec_version
        or parsed_input.policy_version != run_policy_version
        or parsed_context.spec_version != run_spec_version
    ):
        failed.append(CHECK_C5_RUN_IDENTITY)

    # 标准项版本：每一项自称的 `spec_version` 必须等于快照级那一个。
    #
    # 这一环**没有任何摘要覆盖**：`spec_digest_of` 吃的是标准项的**内容**
    # （`item_code` / `standard_kind` / `spec_item_id` / `unit` / `is_ctq` /
    # `compare_target` / `criterion_digest`），`spec_version` 不在其中；
    # C4 比的是判据摘要，同样吃不到。于是把某一项的 `spec_version` 改成别的版本，
    # 会让「这份快照是哪一版」与「快照里每一项自称哪一版」分叉而 C1–C5 全绿 ——
    # 复现会拿着一套"自称 V2"的判据去对一份"自称 V1"的快照，还报一致。
    if any(item.spec_version != parsed_context.spec_version for item in parsed_context.spec_items):
        failed.append(CHECK_ITEM_SPEC_VERSION)

    return SnapshotVerification(ok=not failed, failed_checks=tuple(failed))
