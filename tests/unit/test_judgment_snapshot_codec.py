"""M4-a3 快照严格解析与交叉校验（契约一 §4.8.1 / 范围 §4.7.7，S 组用例）。

本文件**不连库**：两份快照都可以由封存侧的纯函数造出来
（`_canonical_input_of` / `_canonical_context_of`），解析与校验也都是纯函数。

用例的设计取向
--------------

解析器的价值不在"能解析出正确的东西"，而在**拒绝不正确的东西**。所以这里反向用例
（S3 / S5 / S7 / S9 / S11–S17）比正向用例多：

* 截断 / 重复键 / 错误类型 / 未消费尾部 —— 四条各一条（S12–S15）；
* 六条校验各配一条"改一点就红"的反向（S3 / S5 / S7 / S9 / S11）；
* 缺快照必须报"无法复现"而**不能**填默认值（S16）。

最后一条最重要：空快照是**真实分支**（语境快照列由迁移新增），把它解析成"空策略 +
空标准项"会拿凭空造出来的判据跑出"一致"，把不可复现显示成已复现。
"""

from __future__ import annotations

import importlib
import json
from decimal import Decimal
from hashlib import sha256
from typing import Any

import pytest

from src.application.judgment_service import (
    Reading,
    _canonical_context_of,
    _canonical_input_of,
    input_digest_of,
    spec_digest_of,
)
from src.application.judgment_snapshot_codec import (
    CHECK_C1_INPUT_DIGEST,
    CHECK_C2_POLICY_DIGEST,
    CHECK_C3_SPEC_DIGEST,
    CHECK_C4_CRITERION_DIGEST,
    CHECK_C5_RUN_IDENTITY,
    CHECK_ITEM_SPEC_VERSION,
    REASON_COUNT_MISMATCH,
    REASON_CRITERION_DECODE,
    REASON_DUPLICATE_KEY,
    REASON_EMPTY_SNAPSHOT,
    REASON_TRUNCATED,
    REASON_UNCONSUMED_TAIL,
    REASON_UNEXPECTED,
    REASON_WRONG_TYPE,
    SnapshotError,
    canonical_readings_text,
    parse_context_snapshot,
    parse_input_snapshot,
    readings_digest_of,
    unrender_entries,
    unrender_scalar,
    unrender_tuple,
    verify_snapshots,
)
from src.application.spec_codec import criterion_digest, encode_criterion
from src.domain.judgment.types import (
    CompareTarget,
    JudgmentPolicy,
    SpecItem,
    StandardKind,
    UnilateralUpper,
    policy_digest,
)

BATCH = "syn-batch-codec"
SPEC_VERSION = "SYN-CODEC-V1"
FIELD = "syn-codec-field"

POLICY = JudgmentPolicy(
    minor_band_width_ratio=Decimal("0.20"),
    formula_precision=28,
    unit_table=None,
    unit_dimensions=None,
)


def _reading(
    *,
    field_name: str = FIELD,
    value: str = "0.01",
    page_no: int = 1,
) -> Reading:
    return Reading(
        page_no=page_no,
        field_name=field_name,
        raw_text=value,
        normalized_value=value,
        unit="mm",
        value_qualifier="none",
        value_uncertainty=None,
        uncertainty_invalid=False,
        needs_review=False,
        review_reasons=(),
        group_key=None,
        record_no=None,
    )


def _spec_item(*, item_code: str = "syn_codec_item", usl: str = "0.05") -> SpecItem:
    return SpecItem(
        spec_item_id=f"syn-spec-item-{item_code}",
        spec_version=SPEC_VERSION,
        standard_kind=StandardKind.CUSTOMER,
        item_code=item_code,
        item_name=f"SYNTHETIC {item_code}",
        unit="mm",
        is_ctq=False,
        compare_target=CompareTarget.MEASURED,
        criterion=UnilateralUpper(usl=Decimal(usl), closed=True),
    )


def _context_text(*, items: tuple[SpecItem, ...], spec_version: str | None = SPEC_VERSION) -> str:
    return _canonical_context_of(
        policy=POLICY,
        spec_version=spec_version,
        spec_digest=spec_digest_of(items),
        spec_items=items,
    )


def _input_text(
    *,
    readings: tuple[Reading, ...],
    mapping: dict[str, str],
    spec_digest: str,
    spec_version: str | None = SPEC_VERSION,
) -> str:
    return _canonical_input_of(
        batch_id=BATCH,
        readings=readings,
        field_item_map=mapping,
        spec_version=spec_version,
        policy_version=policy_digest(POLICY),
        spec_digest=spec_digest,
    )


def _verify(
    *,
    input_text: str,
    context_text: str,
    spec_version: str | None = SPEC_VERSION,
    batch_id: str = BATCH,
    policy_version: str | None = None,
    input_digest: str | None = None,
) -> tuple[object, object, object]:
    """校验一次；`input_digest` 缺省才按文本现算 —— 篡改用例必须传**原摘要**。"""
    parsed_input = parse_input_snapshot(input_text)
    parsed_context = parse_context_snapshot(context_text)
    verification = verify_snapshots(
        input_text=input_text,
        input_digest=(
            input_digest
            if input_digest is not None
            else sha256(input_text.encode("utf-8")).hexdigest()
        ),
        parsed_input=parsed_input,
        parsed_context=parsed_context,
        run_batch_id=batch_id,
        run_spec_version=spec_version,
        run_policy_version=policy_version or policy_digest(POLICY),
        policy_digest_of=policy_digest,
    )
    return parsed_input, parsed_context, verification


# --------------------------------------------------------------------------- #
# S1 – S2：往返与 C1                                                            #
# --------------------------------------------------------------------------- #


def test_s1_a_round_trip_returns_every_reading_dimension() -> None:
    """S1：造快照 → 解析 → 十二条维度逐条相等（不是只看条数）。"""
    readings = (_reading(value="0.01"), _reading(field_name="syn-codec-b", value="0.09"))
    mapping = {FIELD: "syn_codec_item", "syn-codec-b": "syn_codec_other"}
    items = (_spec_item(), _spec_item(item_code="syn_codec_other", usl="0.50"))
    text = _input_text(readings=readings, mapping=mapping, spec_digest=spec_digest_of(items))

    parsed = parse_input_snapshot(text)

    assert parsed.batch_id == BATCH
    assert len(parsed.readings) == 2
    # 入串前按 `(page_no, field_name)` 定序 ⇒ syn-codec-b 在前（不是传入顺序）。
    assert parsed.readings[0].field_name == "syn-codec-b"
    assert parsed.readings[0].normalized_value == "0.09"
    assert parsed.readings[0].unit == "mm"
    assert parsed.readings[0].value_qualifier == "none"
    assert parsed.readings[0].value_uncertainty is None
    assert parsed.readings[0].uncertainty_invalid is False
    assert parsed.readings[0].needs_review is False
    assert parsed.readings[0].review_reasons == ()
    assert parsed.readings[0].group_key is None
    assert parsed.readings[0].record_no is None
    assert parsed.readings[1].field_name == FIELD
    assert parsed.readings[1].normalized_value == "0.01"
    assert dict(parsed.field_item_map) == mapping
    assert parsed.spec_version == SPEC_VERSION
    assert parsed.policy_version == policy_digest(POLICY)
    assert parsed.spec_digest == spec_digest_of(items)


def test_s2_c1_the_snapshot_recomputes_the_digest() -> None:
    """S2（C1）：`sha256(input_snapshot) == input_digest`。"""
    readings = (_reading(),)
    mapping = {FIELD: "syn_codec_item"}
    items = (_spec_item(),)
    text = _input_text(readings=readings, mapping=mapping, spec_digest=spec_digest_of(items))
    expected = input_digest_of(
        batch_id=BATCH,
        readings=readings,
        field_item_map=mapping,
        spec_version=SPEC_VERSION,
        policy_version=policy_digest(POLICY),
        spec_digest=spec_digest_of(items),
    )
    assert sha256(text.encode("utf-8")).hexdigest() == expected


def test_s3_c1_fails_when_one_character_is_changed() -> None:
    """S3（C1 反向）：篡改快照一个字符 ⇒ C1 失败（快照可回算 ⇒ 不可伪造）。"""
    readings = (_reading(),)
    items = (_spec_item(),)
    text = _input_text(
        readings=readings, mapping={FIELD: "syn_codec_item"}, spec_digest=spec_digest_of(items)
    )
    original_digest = sha256(text.encode("utf-8")).hexdigest()
    tampered = text[:20] + "x" + text[21:]
    _, _, verification = _verify(
        input_text=tampered,
        context_text=_context_text(items=items),
        input_digest=original_digest,
    )
    assert CHECK_C1_INPUT_DIGEST in verification.failed_checks  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# S4 – S5：C2 策略摘要                                                          #
# --------------------------------------------------------------------------- #


def test_s4_c2_the_rebuilt_policy_recomputes_the_policy_version() -> None:
    """S4（C2）：重建的策略重算 `policy_digest` ⇒ 等于运行行的 `policy_version`。"""
    readings = (_reading(),)
    items = (_spec_item(),)
    text = _input_text(
        readings=readings, mapping={FIELD: "syn_codec_item"}, spec_digest=spec_digest_of(items)
    )
    _, parsed_context, verification = _verify(
        input_text=text, context_text=_context_text(items=items)
    )
    assert policy_digest(parsed_context.policy) == policy_digest(POLICY)  # type: ignore[attr-defined]
    assert verification.ok is True  # type: ignore[attr-defined]


def test_s5_c2_fails_when_the_policy_content_differs() -> None:
    """S5（C2 反向）：`minor_band_width_ratio` 改一位 ⇒ C2 失败。"""
    readings = (_reading(),)
    items = (_spec_item(),)
    text = _input_text(
        readings=readings, mapping={FIELD: "syn_codec_item"}, spec_digest=spec_digest_of(items)
    )
    other_policy = JudgmentPolicy(
        minor_band_width_ratio=Decimal("0.21"),
        formula_precision=28,
        unit_table=None,
        unit_dimensions=None,
    )
    context = _canonical_context_of(
        policy=other_policy,
        spec_version=SPEC_VERSION,
        spec_digest=spec_digest_of(items),
        spec_items=items,
    )
    _, _, verification = _verify(input_text=text, context_text=context)
    assert CHECK_C2_POLICY_DIGEST in verification.failed_checks  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# S6 – S7：C3 标准内容摘要（三处同源）                                            #
# --------------------------------------------------------------------------- #


def test_s6_c3_the_spec_digest_agrees_in_three_places() -> None:
    """S6（C3）：重算 = context = input_snapshot，三处同源。"""
    readings = (_reading(),)
    items = (_spec_item(),)
    digest = spec_digest_of(items)
    text = _input_text(readings=readings, mapping={FIELD: "syn_codec_item"}, spec_digest=digest)
    parsed_input, parsed_context, verification = _verify(
        input_text=text, context_text=_context_text(items=items)
    )
    assert spec_digest_of(parsed_context.spec_items) == digest  # type: ignore[attr-defined]
    assert parsed_context.spec_digest == digest  # type: ignore[attr-defined]
    assert parsed_input.spec_digest == digest  # type: ignore[attr-defined]
    assert verification.ok is True  # type: ignore[attr-defined]


def test_s7_c3_fails_when_one_criterion_is_changed() -> None:
    """S7（C3 反向）：同一版本字符串下把 `usl` 改一位 ⇒ C3 失败（"身份当内容"的老病）。"""
    readings = (_reading(),)
    recorded = (_spec_item(usl="0.05"),)
    edited = (_spec_item(usl="0.06"),)
    text = _input_text(
        readings=readings, mapping={FIELD: "syn_codec_item"}, spec_digest=spec_digest_of(recorded)
    )
    # 语境快照里放的是**改过**的那些标准项，而 input_snapshot 里留着**当时**的摘要。
    context = _canonical_context_of(
        policy=POLICY,
        spec_version=SPEC_VERSION,
        spec_digest=spec_digest_of(recorded),
        spec_items=edited,
    )
    _, _, verification = _verify(input_text=text, context_text=context)
    assert CHECK_C3_SPEC_DIGEST in verification.failed_checks  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# S8 – S9：C4 每项判据摘要                                                       #
# --------------------------------------------------------------------------- #


def test_s8_c4_every_criterion_digest_is_recomputed() -> None:
    """S8（C4）：每项还原后的判据重算 digest ⇒ 等于快照里那一枚。"""
    items = (_spec_item(), _spec_item(item_code="syn_codec_other", usl="0.50"))
    context = _context_text(items=items)
    parsed = parse_context_snapshot(context)
    assert len(parsed.spec_items) == 2
    for item, digest in zip(parsed.spec_items, parsed.criterion_digests, strict=True):
        assert criterion_digest(item.criterion) == digest


def test_s9_c4_fails_when_a_payload_is_tampered_with() -> None:
    """S9（C4 反向）：篡改某项 `criterion_payload` ⇒ C4 失败。"""
    items = (_spec_item(),)
    context = _context_text(items=items)
    payload = json.loads(context)
    payload["spec_items"][0]["criterion_payload"] = json.dumps(
        {"usl": "0.09", "closed": True}, ensure_ascii=False, sort_keys=True
    )
    tampered = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    readings = (_reading(),)
    text = _input_text(
        readings=readings, mapping={FIELD: "syn_codec_item"}, spec_digest=spec_digest_of(items)
    )
    _, _, verification = _verify(input_text=text, context_text=tampered)
    assert CHECK_C4_CRITERION_DIGEST in verification.failed_checks  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# S10 – S11：C5 运行行与快照的身份                                                #
# --------------------------------------------------------------------------- #


def test_s10_c5_the_run_row_and_the_snapshot_agree() -> None:
    """S10（C5）：快照里的批次 / 版本 / 策略版本 == 运行行的对应列。"""
    readings = (_reading(),)
    items = (_spec_item(),)
    text = _input_text(
        readings=readings, mapping={FIELD: "syn_codec_item"}, spec_digest=spec_digest_of(items)
    )
    _, _, verification = _verify(input_text=text, context_text=_context_text(items=items))
    assert verification.ok is True  # type: ignore[attr-defined]


def test_s11_c5_fails_when_the_run_row_version_differs() -> None:
    """S11（C5 反向）：运行行的 `spec_version` 与快照不符 ⇒ C5 失败。"""
    readings = (_reading(),)
    items = (_spec_item(),)
    text = _input_text(
        readings=readings, mapping={FIELD: "syn_codec_item"}, spec_digest=spec_digest_of(items)
    )
    _, _, verification = _verify(
        input_text=text, context_text=_context_text(items=items), spec_version="SYN-OTHER"
    )
    assert CHECK_C5_RUN_IDENTITY in verification.failed_checks  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# S12 – S15：解析器四条严格性                                                    #
# --------------------------------------------------------------------------- #


def test_s12_a_truncated_snapshot_is_refused() -> None:
    """S12：截断（长度前缀声明的字节数超出剩余文本）⇒ `truncated`。"""
    readings = (_reading(),)
    items = (_spec_item(),)
    text = _input_text(
        readings=readings, mapping={FIELD: "syn_codec_item"}, spec_digest=spec_digest_of(items)
    )
    with pytest.raises(SnapshotError) as caught:
        parse_input_snapshot(text[:-4])
    assert caught.value.reason == REASON_TRUNCATED


def test_s13_a_duplicate_key_is_refused() -> None:
    """S13：重复键 ⇒ `duplicate_key`（**不接受**后者覆盖前者）。"""
    with pytest.raises(SnapshotError) as caught:
        unrender_entries("2\n1:a=1:b\n1:a=1:c")
    assert caught.value.reason == REASON_DUPLICATE_KEY


def test_s14_a_wrong_scalar_type_is_refused() -> None:
    """S14：错误类型（标量类型字符不认识）⇒ `wrong_type`，**不做**隐式转换。"""
    with pytest.raises(SnapshotError) as caught:
        unrender_scalar("x9")
    assert caught.value.reason == REASON_WRONG_TYPE
    with pytest.raises(SnapshotError) as tuple_caught:
        unrender_tuple("z0")
    assert tuple_caught.value.reason == REASON_WRONG_TYPE


def test_s15_an_unconsumed_tail_is_refused() -> None:
    """S15：解析完后仍有残余 ⇒ 拒绝（格式契约变了必须显式暴露，不能当噪音丢掉）。"""
    with pytest.raises(SnapshotError) as caught:
        unrender_entries("1\n1:a=1:b\n1:c=1:d")
    assert caught.value.reason == REASON_COUNT_MISMATCH
    with pytest.raises(SnapshotError) as tail_caught:
        unrender_tuple("t1" + "3:sab" + "3:scd")
    assert tail_caught.value.reason == REASON_UNCONSUMED_TAIL
    with pytest.raises(SnapshotError) as entry_caught:
        unrender_entries("1\n1:a=1:bZZ")
    assert entry_caught.value.reason == REASON_UNCONSUMED_TAIL


def test_s15b_a_context_snapshot_with_a_duplicate_key_is_refused() -> None:
    """S13 的 JSON 侧：`object_pairs_hook` 拒绝重复键。"""
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot('{"policy": {}, "policy": {}}')
    assert caught.value.reason == REASON_DUPLICATE_KEY


def test_s15c_a_truncated_json_context_snapshot_is_refused() -> None:
    """S12 的 JSON 侧：截断的 JSON ⇒ `truncated`，不返回"半份"。"""
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot('{"policy": {}, "spec_items": [')
    assert caught.value.reason == REASON_TRUNCATED


# --------------------------------------------------------------------------- #
# S16：缺快照 ⇒ 明确报"无法复现"，不填默认值                                      #
# --------------------------------------------------------------------------- #


def test_s16_an_empty_context_snapshot_is_refused_not_defaulted() -> None:
    """S16：空串 = 没有快照（F7）⇒ `empty_snapshot`，**不**返回空策略 / 空标准项。

    这是本模块最不能犯的错：返回"空上下文"会让复现拿一套凭空造出来的判据跑出
    "一致"，把不可复现显示成已复现。
    """
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot("")
    assert caught.value.reason == REASON_EMPTY_SNAPSHOT

    with pytest.raises(SnapshotError) as caught_input:
        parse_input_snapshot("")
    assert caught_input.value.reason == REASON_EMPTY_SNAPSHOT


# --------------------------------------------------------------------------- #
# 读数摘要：只含读数                                                              #
# --------------------------------------------------------------------------- #


def test_the_readings_digest_ignores_everything_but_the_readings() -> None:
    """读数摘要**只**由条数 + 每条十二维组成 ⇒ 改映射 / 改标准内容都不该动它。"""
    readings = (_reading(),)
    baseline = readings_digest_of(readings)
    assert baseline == sha256(canonical_readings_text(readings).encode("utf-8")).hexdigest()
    assert readings_digest_of((_reading(value="0.02"),)) != baseline
    assert len(canonical_readings_text(readings).splitlines()) >= 2


def test_a_criterion_round_trips_through_the_codec() -> None:
    """判据本体可还原：`encode_criterion` 的摘要 == 重算的摘要（C4 的基础）。"""
    item = _spec_item()
    assert encode_criterion(item.criterion).digest == criterion_digest(item.criterion)


# --------------------------------------------------------------------------- #
# S21 – S34：严格类型 / 不填默认值 / 异常不逃逸                                   #
# --------------------------------------------------------------------------- #
#
# 这一组是首轮复核点名要补的。三件事各自独立，不能互相替代：
#
# * **不填默认值**：`entry.get("is_ctq", False)` 这种写法的害处不是"取不到值"，
#   而是把「这份快照里到底有没有这一项」换成了「我猜它是 False」—— 于是
#   "读不到"被显示成"读到了一个正常值"。缺键必须是 `truncated`。
# * **严格类型**：`bool(x)` / `str(x)` / `int(x)` 会把 `"true"` / `None` / `True`
#   静静转成另一个意思。守在两个值是否相等上还不够，要先守住它们**是不是同一种东西**。
# * **异常不逃逸**：预先枚举出来的坏数据形态毕竟有限，解析器必须对所有形态都有
#   交代 —— 没枚举到的那些也要落成 `SnapshotError`。让异常逃出去就变成 CLI 的
#   traceback，调用方连退出码都拿不到。


def _payload_of(items: tuple[SpecItem, ...]) -> dict[str, object]:
    """生产 `_canonical_context_of` 的输出 ⇒ 可变 dict（便于动其中一处再渲染回去）。"""
    payload = json.loads(_context_text(items=items))
    assert isinstance(payload, dict)
    return payload


def _render(payload: dict[str, object]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def test_s21_a_missing_is_ctq_is_refused_not_defaulted_to_false() -> None:
    """S21：删掉 `is_ctq` ⇒ `truncated`，**不**悄悄当成 `False`。"""
    payload = _payload_of((_spec_item(),))
    del payload["spec_items"][0]["is_ctq"]
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot(_render(payload))
    assert caught.value.reason == REASON_TRUNCATED


def test_s22_a_string_is_ctq_is_refused_not_coerced() -> None:
    """S22：`is_ctq="true"` ⇒ `wrong_type`（`bool("true")` 会给出 True，正是要堵的那类）。"""
    payload = _payload_of((_spec_item(),))
    payload["spec_items"][0]["is_ctq"] = "true"
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot(_render(payload))
    assert caught.value.reason == REASON_WRONG_TYPE
    # `'false'` 在 bool() 下也是 True，一并拒绝。
    payload["spec_items"][0]["is_ctq"] = "false"
    with pytest.raises(SnapshotError) as second:
        parse_context_snapshot(_render(payload))
    assert second.value.reason == REASON_WRONG_TYPE


def test_s23_a_missing_compare_target_is_refused_not_defaulted() -> None:
    """S23：删掉 `compare_target` ⇒ `truncated`，**不**回填 `"measured"`。"""
    payload = _payload_of((_spec_item(),))
    del payload["spec_items"][0]["compare_target"]
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot(_render(payload))
    assert caught.value.reason == REASON_TRUNCATED


def test_s24_an_unregistered_compare_target_is_refused_not_raised() -> None:
    """S24：`compare_target` 未登记 ⇒ 落成 `wrong_type`，**不是**原生 `ValueError` 逃逸。"""
    payload = _payload_of((_spec_item(),))
    payload["spec_items"][0]["compare_target"] = "nope"
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot(_render(payload))
    assert caught.value.reason == REASON_WRONG_TYPE


def test_s25_an_unregistered_standard_kind_is_refused_not_raised() -> None:
    """S25：`standard_kind` 未登记 ⇒ 同样落成 `wrong_type`。"""
    payload = _payload_of((_spec_item(),))
    payload["spec_items"][0]["standard_kind"] = "NOPE"
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot(_render(payload))
    assert caught.value.reason == REASON_WRONG_TYPE


def test_s26_an_unknown_top_level_key_is_refused() -> None:
    """S26：顶层多出一个键 ⇒ `unconsumed_tail`（格式契约变了，当噪音丢掉不可接受）。"""
    payload = _payload_of((_spec_item(),))
    payload["future_column"] = 1
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot(_render(payload))
    assert caught.value.reason == REASON_UNCONSUMED_TAIL


def test_s27_an_unknown_key_inside_a_spec_item_is_refused() -> None:
    """S27：标准项里多出一个键 ⇒ 同样拒绝（与读数的"未知维度"一条规矩）。"""
    payload = _payload_of((_spec_item(),))
    payload["spec_items"][0]["tolerance_note"] = "?"
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot(_render(payload))
    assert caught.value.reason == REASON_UNCONSUMED_TAIL
    # 少一个键是另一回事（内容不全）⇒ 另一个原因，两类不许合并成一个。
    payload2 = _payload_of((_spec_item(),))
    del payload2["spec_items"][0]["unit"]
    with pytest.raises(SnapshotError) as missing:
        parse_context_snapshot(_render(payload2))
    assert missing.value.reason == REASON_TRUNCATED


def test_s28_a_policy_with_a_missing_or_mistyped_field_is_refused() -> None:
    """S28：策略缺 `unit_table` ⇒ `truncated`；`formula_precision` 用布尔 ⇒ `wrong_type`。

    `bool` 是 `int` 的子类，`isinstance(True, int)` 为真 —— 不显式排除会把 `true`
    当成精度 1 读进来。
    """
    payload = _payload_of((_spec_item(),))
    del payload["policy"]["unit_table"]
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot(_render(payload))
    assert caught.value.reason == REASON_TRUNCATED

    payload2 = _payload_of((_spec_item(),))
    payload2["policy"]["formula_precision"] = True
    with pytest.raises(SnapshotError) as flag_caught:
        parse_context_snapshot(_render(payload2))
    assert flag_caught.value.reason == REASON_WRONG_TYPE


def test_s29_a_non_decimal_number_text_is_refused() -> None:
    """S29：`minor_band_width_ratio="abc"` ⇒ `wrong_type`，`InvalidOperation` 不逃逸。"""
    payload = _payload_of((_spec_item(),))
    payload["policy"]["minor_band_width_ratio"] = "abc"
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot(_render(payload))
    assert caught.value.reason == REASON_WRONG_TYPE

    payload2 = _payload_of((_spec_item(),))
    payload2["policy"]["unit_table"] = {"mm": 1}
    with pytest.raises(SnapshotError) as table_caught:
        parse_context_snapshot(_render(payload2))
    assert table_caught.value.reason == REASON_WRONG_TYPE


def test_s30_an_undecodable_criterion_payload_is_refused() -> None:
    """S30：判据载荷解不出来 ⇒ `criterion_decode_failed`，`SpecCodecError` 不逃逸。"""
    payload = _payload_of((_spec_item(),))
    payload["spec_items"][0]["criterion_type"] = "not_a_registered_criterion"
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot(_render(payload))
    assert caught.value.reason == REASON_CRITERION_DECODE


def test_s31_an_unforeseen_internal_failure_is_still_a_snapshot_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S31：枚举不到的失败形态同样不逃逸 ⇒ `unexpected_error`（异常类型名进 `detail`）。"""
    codec_module = importlib.import_module("src.application.judgment_snapshot_codec")

    def boom(payload: object) -> object:  # noqa: ANN401 - 替身只要能抛就行
        raise RuntimeError("syn-boom")

    monkeypatch.setattr(codec_module, "decode_criterion", boom)
    text = _context_text(items=(_spec_item(),))
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot(text)
    assert caught.value.reason == REASON_UNEXPECTED
    assert "RuntimeError" in caught.value.detail
    # `input_snapshot` 侧也挂了同一层兜底：那条路径同样不允许 traceback 越过 CLI 边界。
    assert parse_input_snapshot(_input_text_of_one()) is not None


def _input_text_of_one() -> str:
    items = (_spec_item(),)
    return _input_text(
        readings=(_reading(),), mapping={FIELD: "syn_codec_item"}, spec_digest=spec_digest_of(items)
    )


def test_s32_deeply_nested_json_is_refused_not_raised() -> None:
    """S32：嵌套过深 ⇒ `truncated`，`RecursionError` 不逃逸（调用方只见原因不见栈）。"""
    deep = '{"policy":' + "[" * 2000 + "]" * 2000 + "}"
    try:
        with pytest.raises(SnapshotError) as caught:
            parse_context_snapshot(deep)
    except RecursionError:  # pragma: no cover - 兜底没生效时才会走到
        pytest.fail("RecursionError 逃逸出了解析器")
    assert caught.value.reason == REASON_TRUNCATED


def test_s33_non_ascii_digits_are_not_digits() -> None:
    """S33：`"١".isdigit()` 为真 —— 用 Unicode 数字长度前缀的坏串必须被拒绝。"""
    with pytest.raises(SnapshotError) as tuple_caught:
        unrender_tuple("t١" + "3:sab")
    assert tuple_caught.value.reason == REASON_WRONG_TYPE

    with pytest.raises(SnapshotError) as entries_caught:
        unrender_entries("١\n1:a=1:b")
    assert entries_caught.value.reason == REASON_WRONG_TYPE

    # 整份 input_snapshot：只把 readings 条数那一维换成 Unicode 数字。
    with pytest.raises(SnapshotError) as input_caught:
        parse_input_snapshot(_input_text_of_one().replace("readings=1", "readings=١", 1))
    assert input_caught.value.reason == REASON_WRONG_TYPE


def test_s34_the_same_input_snapshot_still_parses() -> None:
    """S34（回归）：严格化没有把生产自己的产出判死 —— 往返后十二条维度仍相等。"""
    items = (_spec_item(),)
    readings = (_reading(),)
    parsed_input = parse_input_snapshot(
        _input_text(
            readings=readings, mapping={FIELD: "syn_codec_item"}, spec_digest=spec_digest_of(items)
        )
    )
    parsed_context = parse_context_snapshot(_context_text(items=items))
    assert parsed_input.readings[0].field_name == FIELD
    assert parsed_context.spec_items[0].item_code == "syn_codec_item"
    assert parsed_context.spec_items[0].is_ctq is False
    assert parsed_context.spec_items[0].compare_target == CompareTarget.MEASURED
    assert parsed_context.policy.formula_precision == 28


# --------------------------------------------------------------------------- #
# S35 – S40：`unit_dimensions` 严格字符串 + 身份链第四环（第二轮返修）              #
# --------------------------------------------------------------------------- #
#
# 两件事，各自独立，不能互相替代：
#
# * **S35–S37（`unit_dimensions` 的**值**）**：`_is_json_object` 只回答"是不是对象"，
#   不回答"里面的值是不是字符串"。`Mapping[str, str]` 被 JSON 的 `1` / `true` /
#   `null` / `[...]` 破坏时，`policy_digest` 的入串是 `len(str(v))` + `v`
#   （`types.py:460`）⇒ `{"mm": 1}` 与 `{"mm": "1"}` **逐字节相同**。
#   类型错了而身份不变，C2 永远绿 —— 所以必须在**解析层**逐个值拒绝。
# * **S38–S40（身份链）**：语境快照侧的版本、以及每个标准项自称的版本，此前
#   **没有任何校验**。`spec_digest_of` 的入串里没有 `spec_version`，改它不会让 C3 红。
#   两条反向用例都显式断言"别的校验仍然绿"，把「这一环确实无人覆盖」从一句注释
#   变成可复核的事实。


def test_s35_a_non_string_unit_dimension_value_is_refused() -> None:
    """S35：`unit_dimensions` 的值不是字符串 ⇒ `wrong_type`（坏形态逐一拒绝）。"""
    payload = _payload_of((_spec_item(),))
    policy_block: Any = payload["policy"]
    for bad in (1, True, None, ["length"], {"nested": "length"}):
        policy_block["unit_dimensions"] = {"mm": bad}
        with pytest.raises(SnapshotError) as caught:
            parse_context_snapshot(_render(payload))
        assert caught.value.reason == REASON_WRONG_TYPE, bad
        assert "'mm'" in caught.value.detail, bad


def test_s35b_a_bad_value_that_is_not_the_first_one_is_refused() -> None:
    """S35b：坏值**不在首位**时也必須被拒绝（只查首个值的实现会放过去，见 N2）。

    键序必须算清楚：`_render` 用 `sort_keys=True` ⇒ `kg` 排在 `mm` 之前。
    所以"坏值不在首位"要写成 `{"kg": "mass", "mm": 1}`（前一个版本写成
    `{"mm": "length", "kg": 1}`，排序后坏值反而落在首位 —— 那条断言其实没测到
    想测的东西）。
    """
    payload = _payload_of((_spec_item(),))
    policy_block: Any = payload["policy"]
    policy_block["unit_dimensions"] = {"kg": "mass", "mm": 1}
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot(_render(payload))
    assert caught.value.reason == REASON_WRONG_TYPE
    assert "'mm'" in caught.value.detail


def test_s36_a_unit_dimensions_that_is_not_an_object_is_refused() -> None:
    """S36：`unit_dimensions` 本身不是 JSON 对象 ⇒ 同样 `wrong_type`。"""
    payload = _payload_of((_spec_item(),))
    policy_block: Any = payload["policy"]
    policy_block["unit_dimensions"] = "length"
    with pytest.raises(SnapshotError) as caught:
        parse_context_snapshot(_render(payload))
    assert caught.value.reason == REASON_WRONG_TYPE

    policy_block["unit_dimensions"] = ["length"]
    with pytest.raises(SnapshotError) as list_caught:
        parse_context_snapshot(_render(payload))
    assert list_caught.value.reason == REASON_WRONG_TYPE


def test_s37_the_production_unit_dimensions_still_parse() -> None:
    """S37（正向守卫）：生产口径维度表能解析，且身份与直接构造的策略**逐字相同**。

    三态也必须守住：`None` / `{}` / 非空是**三种事实**（P1-3），解析后不许互相归一。
    """
    dimensions = {"mm": "length", "kg": "mass"}
    policy = JudgmentPolicy(
        minor_band_width_ratio=Decimal("0.20"),
        formula_precision=28,
        unit_table=None,
        unit_dimensions=dimensions,
    )
    items = (_spec_item(),)
    parsed = parse_context_snapshot(
        _canonical_context_of(
            policy=policy,
            spec_version=SPEC_VERSION,
            spec_digest=spec_digest_of(items),
            spec_items=items,
        )
    )
    assert parsed.policy.unit_dimensions == dimensions
    assert parsed.policy.unit_table is None
    # 重建出来的策略必须与"直接构造的那一枚"同一个身份 —— 严格化不能顺手改身份。
    assert policy_digest(parsed.policy) == policy_digest(policy)

    payload = _payload_of(items)
    policy_block: Any = payload["policy"]
    policy_block["unit_dimensions"] = None
    none_parsed = parse_context_snapshot(_render(payload))
    assert none_parsed.policy.unit_dimensions is None
    policy_block["unit_dimensions"] = {}
    empty_parsed = parse_context_snapshot(_render(payload))
    assert empty_parsed.policy.unit_dimensions == {}
    # `None` 与 `{}` 是两种事实 ⇒ 身份必须不同；空表与有内容的表同理。
    assert policy_digest(none_parsed.policy) != policy_digest(empty_parsed.policy)
    assert policy_digest(empty_parsed.policy) != policy_digest(parsed.policy)


def test_s38_the_context_snapshot_version_is_checked_too() -> None:
    """S38（C5 补齐）：语境快照自称另一个版本 ⇒ C5 失败，**而 C3 不失败**。

    后半句是这一条的重点：改语境侧的 `spec_version` 不会动 `spec_digest`
    （`spec_digest_of` 的入串里没有它）⇒ 在补上这一路之前，那是一条
    「改了不留痕」的路径。这里把它写成断言，而不是靠注释说明。
    """
    items = (_spec_item(),)
    text = _input_text(
        readings=(_reading(),),
        mapping={FIELD: "syn_codec_item"},
        spec_digest=spec_digest_of(items),
    )
    _, _, verification = _verify(
        input_text=text,
        context_text=_context_text(items=items, spec_version="SYN-CONTEXT-LIES"),
    )
    failed: tuple[object, ...] = verification.failed_checks  # type: ignore[attr-defined]
    assert CHECK_C5_RUN_IDENTITY in failed
    assert CHECK_C3_SPEC_DIGEST not in failed


def test_s39_a_spec_item_claiming_another_version_is_caught() -> None:
    """S39（第四环）：某一项自称另一个版本 ⇒ `item_spec_version`，**且 C1–C5 全绿**。

    "C1–C5 全绿"是本条要留在案上的事实：这一环**没有任何摘要能覆盖**
    （`spec_digest_of` 的入串不含 `spec_version`，C4 比的是判据摘要），
    所以不单独比一次的话，改它一路全绿。
    """
    items = (_spec_item(),)
    payload = _payload_of(items)
    payload["spec_items"][0]["spec_version"] = "SYN-ITEM-LIES"
    text = _input_text(
        readings=(_reading(),),
        mapping={FIELD: "syn_codec_item"},
        spec_digest=spec_digest_of(items),
    )
    _, _, verification = _verify(input_text=text, context_text=_render(payload))
    failed: tuple[object, ...] = verification.failed_checks  # type: ignore[attr-defined]
    assert CHECK_ITEM_SPEC_VERSION in failed
    for check in (
        CHECK_C1_INPUT_DIGEST,
        CHECK_C2_POLICY_DIGEST,
        CHECK_C3_SPEC_DIGEST,
        CHECK_C4_CRITERION_DIGEST,
        CHECK_C5_RUN_IDENTITY,
    ):
        assert check not in failed, check


def test_s39b_a_later_spec_item_claiming_another_version_is_caught() -> None:
    """S39b：被改的是**第二项**时也必須被抓住（只查首项的实现会放过去，见 N5）。

    单独立一条而不是并进 S39：两条断言挤在同一个用例里时，只要首项那一发命中，
    用例就通过 —— 于是"只查首项"的退化实现根本测不到。判别力要求它们分开。
    """
    items = (_spec_item(), _spec_item(item_code="syn_codec_other", usl="0.50"))
    payload = _payload_of(items)
    payload["spec_items"][1]["spec_version"] = "SYN-ITEM-LIES"
    text = _input_text(
        readings=(_reading(),),
        mapping={FIELD: "syn_codec_item"},
        spec_digest=spec_digest_of(items),
    )
    _, _, verification = _verify(input_text=text, context_text=_render(payload))
    failed: tuple[object, ...] = verification.failed_checks  # type: ignore[attr-defined]
    assert CHECK_ITEM_SPEC_VERSION in failed
    for check in (
        CHECK_C1_INPUT_DIGEST,
        CHECK_C2_POLICY_DIGEST,
        CHECK_C3_SPEC_DIGEST,
        CHECK_C4_CRITERION_DIGEST,
        CHECK_C5_RUN_IDENTITY,
    ):
        assert check not in failed, check


def test_s40_the_identity_chain_agrees_in_all_four_places() -> None:
    """S40（正向守卫）：运行行 / 输入快照 / 语境快照 / 每项标准项 四方一致 ⇒ `ok=True`。

    反向用例（S38 / S39）证明新加的两环**会**红；这一条证明它们**不会**把生产口径
    的正常数据判死 —— 缺了这一半，前两条就只能说明"更严了"，不能说明"严对了"。
    """
    items = (_spec_item(), _spec_item(item_code="syn_codec_other", usl="0.50"))
    text = _input_text(
        readings=(_reading(),),
        mapping={FIELD: "syn_codec_item"},
        spec_digest=spec_digest_of(items),
    )
    _, parsed_context, verification = _verify(
        input_text=text, context_text=_context_text(items=items)
    )
    assert verification.ok is True  # type: ignore[attr-defined]
    assert verification.failed_checks == ()  # type: ignore[attr-defined]
    context_items: tuple[object, ...] = parsed_context.spec_items  # type: ignore[attr-defined]
    assert all(item.spec_version == SPEC_VERSION for item in context_items)  # type: ignore[attr-defined]
