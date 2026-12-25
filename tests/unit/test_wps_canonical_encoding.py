"""M5-a C9 组：摘要规范化编码反例（范围 §5.1.2，8 条）。

对应 `docs/reports/M5-a-WorkBuddy实施范围.md` §12 的 C9 组：

    C9-1  分隔符注入不产生歧义
    C9-2  空串 vs None
    C9-3a 允许归一的身份字段按既定规则处理（NFC/NFD 同摘要）
    C9-3b 实际发送内容不同 ⇒ 摘要必须不同（值保真）
    C9-3c 发送内容 / 保存快照 / 重放内容 三者逐字节一致
    C9-4  字段边界错位
    C9-5  字段增减 ⇒ 版本 bump（v1 摘要函数拒绝未知字段）
    C9-6  编码定义唯一（canonical / LPF 只有一处定义；tag 参与摘要）

**阶段 1 边界**：本文件只测编码与值保真，不做编排、不接 mock、不连真实 WPS。
"""

from __future__ import annotations

import json
import unicodedata
from pathlib import Path

import pytest

from src.adapters.wps.errors import (
    ErrorCode,
    WpsDigestDomainUnknown,
    WpsDigestFieldNone,
    WpsDigestFieldUnknown,
    WpsPayloadInvalid,
)
from src.adapters.wps.idempotency import (
    DOMAIN_FIELD_SPECS,
    OP_KEY_DOMAIN_TAG,
    PAYLOAD_DOMAIN_TAG,
    OperationKeyInputs,
    build_operation_key,
    build_payload_digest,
    build_payload_snapshot,
    canonical,
    canonical_json,
    canonical_named,
    digest_hex,
    expected_payload_digest,
    lpf,
    normalize_identity_bytes,
    opaque_id_bytes,
    payload_value_bytes,
    restore_written_values,
)

WPS_DIR = Path(__file__).resolve().parents[2] / "src" / "adapters" / "wps"

# "é" 的两种 Unicode 形式：NFC 单码位 vs NFD（e + 组合重音）。
NFC_TEXT = unicodedata.normalize("NFC", "café")
NFD_TEXT = unicodedata.normalize("NFD", "café")


def _op_key_inputs(**overrides: str) -> OperationKeyInputs:
    base = {
        "platform": "wps365",
        "principal_id": "tenant-1",
        "file_ref": "file-abc",
        "sheet_id": "sheet-1",
        "judgment_run_id": "run-1",
        "record_key": "rec-1",
        "op_kind": "append",
        "operation_discriminator": "",
    }
    base.update(overrides)
    return OperationKeyInputs(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- C9-1


def test_c9_1_separator_injection_is_not_ambiguous() -> None:
    """字段值里含分隔符（甚至形如长度前缀的串）不得与"拆成两个字段"同摘要。"""
    injected = canonical(b"tag-v1", [b"3:ab", b"c"])
    split = canonical(b"tag-v1", [b"3", b":abc"])
    assert injected != split

    # 更强的形态：值本身就是 "1:x" 这种长度前缀外观。
    looks_like_prefix = canonical(b"tag-v1", [b"1:x", b"y"])
    as_two_fields = canonical(b"tag-v1", [b"1", b":xy"])
    assert looks_like_prefix != as_two_fields

    # 裸 \x1f 拼接在旧方案下会撞车，LPF 下必须分开。
    assert canonical(b"tag-v1", [b"a\x1fb", b"c"]) != canonical(b"tag-v1", [b"a", b"b\x1fc"])


# --------------------------------------------------------------------------- C9-2


def test_c9_2_empty_string_is_not_none() -> None:
    assert lpf(b"") == b"0:"
    # 空串可正常参与摘要，且与"只有一个字段"的形态不同（长度前缀仍在）。
    assert canonical(b"tag-v1", [b"", b""]) != canonical(b"tag-v1", [b""])
    with pytest.raises(WpsDigestFieldNone) as excinfo:
        canonical_named(PAYLOAD_DOMAIN_TAG, {"payload_bytes": None, "mapping_version_bytes": b"1"})
    assert excinfo.value.code is ErrorCode.DIGEST_FIELD_NONE


# -------------------------------------------------------------------------- C9-3a


def test_c9_3a_identity_fields_are_normalised() -> None:
    """身份字段按 §5.1.2 表标为「✅ 归一」：NFC 与 NFD 输入落到同一操作身份。"""
    assert normalize_identity_bytes(NFC_TEXT) == normalize_identity_bytes(NFD_TEXT)
    nfc_key = build_operation_key(_op_key_inputs(record_key=NFC_TEXT))
    nfd_key = build_operation_key(_op_key_inputs(record_key=NFD_TEXT))
    assert nfc_key == nfd_key
    # 断言范围严格限定在身份字段：不得推广到外部 opaque ID。
    assert opaque_id_bytes(NFC_TEXT) != opaque_id_bytes(NFD_TEXT)


# -------------------------------------------------------------------------- C9-3b


def test_c9_3b_different_written_content_must_not_share_digest() -> None:
    """业务未规定归一时，两份实际写了不同内容的载荷必须得到不同摘要。"""
    payload_nfc = build_payload_snapshot({"批号": NFC_TEXT})
    payload_nfd = build_payload_snapshot({"批号": NFD_TEXT})
    assert payload_nfc != payload_nfd

    digest_nfc = build_payload_digest(payload_nfc.encode("utf-8"), "map-v1")
    digest_nfd = build_payload_digest(payload_nfd.encode("utf-8"), "map-v1")
    assert digest_nfc != digest_nfd
    assert payload_value_bytes(NFC_TEXT) != payload_value_bytes(NFD_TEXT)


# -------------------------------------------------------------------------- C9-3c


def test_c9_3c_sent_snapshot_and_replay_are_byte_identical() -> None:
    """发送内容、保存的快照、从快照重放的内容三者逐字节相等（含未归一的原值）。"""
    original = {"批号": NFD_TEXT, "粒径": "12.5"}
    snapshot = build_payload_snapshot(original)
    sent = restore_written_values(snapshot)
    replayed = restore_written_values(snapshot)

    assert sent == original
    assert replayed == original
    # 逐字节：重放出来的值本身（不只是 dict 相等）
    assert sent["批号"].encode("utf-8") == NFD_TEXT.encode("utf-8")
    assert restore_written_values(snapshot)["批号"].encode("utf-8") == payload_value_bytes(NFD_TEXT)
    # 脱敏前后摘要可复算一致
    again = build_payload_digest(build_payload_snapshot(sent).encode("utf-8"), "map-v1")
    assert again == build_payload_digest(snapshot.encode("utf-8"), "map-v1")


# --------------------------------------------------------------------------- C9-4


def test_c9_4_field_boundary_shift() -> None:
    assert canonical(b"tag-v1", [b"ab", b"c"]) != canonical(b"tag-v1", [b"a", b"bc"])
    # 裸拼接在这个例子上会相同，LPF 必须分开。
    assert b"ab" + b"c" == b"a" + b"bc"


# --------------------------------------------------------------------------- C9-5


def test_c9_5_unknown_field_or_domain_is_refused() -> None:
    spec = DOMAIN_FIELD_SPECS[OP_KEY_DOMAIN_TAG]
    valid = {name: b"x" for name in spec}
    # 字段增：v1 摘要函数拒绝未知字段，不静默并入。
    with pytest.raises(WpsDigestFieldUnknown) as extra:
        canonical_named(OP_KEY_DOMAIN_TAG, {**valid, "extra_field": b"y"})
    assert extra.value.code is ErrorCode.DIGEST_FIELD_UNKNOWN
    # 字段减：缺字段同样拒绝。
    partial = {name: b"x" for name in spec[1:]}
    with pytest.raises(WpsDigestFieldUnknown):
        canonical_named(OP_KEY_DOMAIN_TAG, partial)
    # 版本 bump：未登记的 domain tag 一律拒绝（不得静默按 v1 处理）。
    with pytest.raises(WpsDigestDomainUnknown) as unknown_tag:
        canonical_named(b"wps-sync-op-v2", valid)
    assert unknown_tag.value.code is ErrorCode.DIGEST_DOMAIN_UNKNOWN


# --------------------------------------------------------------------------- C9-6


def test_c9_6_canonical_definition_is_unique() -> None:
    """静态：canonical / LPF 的定义在整个适配层只有一处。"""
    definitions = {"def canonical(": 0, "def lpf(": 0}
    for path in sorted(WPS_DIR.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for needle in definitions:
            definitions[needle] += text.count(needle)
    assert definitions["def canonical("] == 1, definitions
    assert definitions["def lpf("] == 1, definitions

    # 行为：domain_tag 参与摘要，而不是仅作注释（同一串字段，换 tag ⇒ 换摘要）。
    fields = [b"v"] * len(DOMAIN_FIELD_SPECS[OP_KEY_DOMAIN_TAG])
    as_op = digest_hex(canonical(OP_KEY_DOMAIN_TAG, fields))
    as_payload = digest_hex(canonical(PAYLOAD_DOMAIN_TAG, fields))
    assert as_op != as_payload
    # 且 tag 是第一个 LPF 字段：tag 长度不同 ⇒ 前缀不同。
    assert canonical(OP_KEY_DOMAIN_TAG, fields).startswith(lpf(OP_KEY_DOMAIN_TAG))


def test_c9_2_none_is_refused_on_every_value_kind() -> None:
    """`None` 在身份字段、opaque ID、待写值三处都非法（规则 6）。"""
    for helper in (normalize_identity_bytes, opaque_id_bytes, payload_value_bytes):
        with pytest.raises(WpsDigestFieldNone):
            helper(None)  # type: ignore[arg-type]


def test_snapshot_restore_refuses_non_object() -> None:
    """非对象快照 ⇒ 可定位的载荷错误（P1-3 返修后并入 `WpsPayloadInvalid`）。

    **断言变更已披露**：本用例原先断言 `WpsDigestFieldUnknown`（`DIGEST_FIELD_UNKNOWN`）；
    返修把"快照形状"类错误统一到 `WpsPayloadInvalid` / `PAYLOAD_SNAPSHOT_INVALID`，
    与非对象、非字符串成员、非法 JSON 同一口径，不再混用摘要字段错误。
    """
    with pytest.raises(WpsPayloadInvalid) as excinfo:
        restore_written_values("[1, 2, 3]")
    assert excinfo.value.code is ErrorCode.PAYLOAD_SNAPSHOT_INVALID


# --------------------------------------- 复核方 P1-3：严格快照解析（返修新增）


def test_p1_3_non_string_values_are_not_coerced() -> None:
    """复核方 P1-3 原样反例：`{"x":true,"y":null}` 不得被变造为 `{'x':'True','y':'None'}`。"""
    with pytest.raises(WpsPayloadInvalid) as excinfo:
        restore_written_values('{"x":true,"y":null}')
    assert excinfo.value.code is ErrorCode.PAYLOAD_SNAPSHOT_INVALID
    # 不得返回猜出来的内容：异常优先于任何"尽力恢复"。
    assert not excinfo.value.args[0].startswith("{"), excinfo.value.args


def test_p1_3_duplicate_keys_are_refused() -> None:
    """重复键不得静默取最后一个值。"""
    with pytest.raises(WpsPayloadInvalid) as excinfo:
        restore_written_values('{"x":"1","x":"999"}')
    assert excinfo.value.code is ErrorCode.PAYLOAD_SNAPSHOT_DUPLICATE_KEY


def test_p1_3_malformed_and_non_object_shapes_are_refused() -> None:
    for snapshot in ("{oops", '"a string"', "[1,2]", "42", "", "null"):
        with pytest.raises(WpsPayloadInvalid) as excinfo:
            restore_written_values(snapshot)
        assert excinfo.value.code is ErrorCode.PAYLOAD_SNAPSHOT_INVALID, snapshot


def test_p1_3_nested_non_string_value_is_refused() -> None:
    """嵌套结构里的值也必须是字符串：业务载荷是"单元格 → 值"的扁平映射。"""
    with pytest.raises(WpsPayloadInvalid):
        restore_written_values('{"x":{"nested":"v"}}')
    with pytest.raises(WpsPayloadInvalid):
        restore_written_values('{"x":["a"]}')


def test_p1_3_build_snapshot_rejects_non_string_members() -> None:
    with pytest.raises(WpsPayloadInvalid):
        build_payload_snapshot({"x": 1})  # type: ignore[dict-item]
    with pytest.raises(WpsPayloadInvalid):
        build_payload_snapshot({1: "v"})  # type: ignore[dict-item]


def test_p1_3_roundtrip_preserves_empty_string_and_unicode() -> None:
    """正向：空串、未归一 Unicode 原值、普通往返都必须逐字节保真。"""
    values = {"空": "", "批号": NFD_TEXT, "粒径": "12.5"}
    snapshot = build_payload_snapshot(values)
    restored = restore_written_values(snapshot)
    assert restored == values
    assert restored["批号"].encode("utf-8") == NFD_TEXT.encode("utf-8")
    assert restored["空"] == ""


def test_p1_2_snapshot_digest_is_recomputed_from_the_snapshot_bytes() -> None:
    """P1-2 的核验锚点：摘要必须由**快照原始字节**复算，而不是重新序列化一遍。

    这是为什么不能"解析后再规范化一次"的原因：
    `canonical_json` 用 `ensure_ascii=True`，会把 `"粒径"` 转义成 `\\u7c92\\u5f84`，
    重新序列化后的**字节**与入库快照不同 ⇒ 摘要对不上，合法重复提交会被误判为冲突。
    """
    snapshot = build_payload_snapshot({"粒径": "12.5"})
    authoritative = build_payload_digest(snapshot.encode("utf-8"), "map-v1")
    assert expected_payload_digest(snapshot, "map-v1") == authoritative
    # 改一个字节 ⇒ 复算结果必须变。
    assert expected_payload_digest(snapshot + " ", "map-v1") != authoritative


def test_c9_6_canonical_json_is_deterministic() -> None:
    left = canonical_json({"b": 1, "a": [2, {"d": "é", "c": None}]})
    right = canonical_json({"a": [2, {"c": None, "d": "é"}], "b": 1})
    assert left == right
    assert json.loads(left)["a"][1]["d"] == "é"
    with pytest.raises(ValueError):
        canonical_json({"x": float("nan")})
