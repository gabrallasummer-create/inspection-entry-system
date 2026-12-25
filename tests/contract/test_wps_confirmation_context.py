"""M-2 上游确认上下文契约测试（依据《方案申请 v3》§4 示例与 §10 矩阵逐行落码）。

命名口径：本仓 pytest 未配置 `python_functions`，默认只收集 `test_*`，因此矩阵里的场景名
`t<组><序>_<行为>` 一律加 `test_` 前缀落码；矩阵点名的固定用例名（`t_never_human_confirmed`
等）同样按这一前缀保留，便于逐字对照检索。

分工与证据来源：
* §4 五例（例 1/2/3、反例 4/5）连断言逐字照抄方案 v3 正文；四段 `input_snapshot` 文本与
  摘要逐字钉死，并由 `test_tharn01` 用既有 `_canonical_input_of` 现生成后逐字节复验。
* 其余场景用同一生成器现造快照文本。解析档变异件**先重算 sha256 再作为 `input_digest`
  传入**（否则必先命中摘要档），摘要档变异件**保持 `input_digest` 不变** —— 两档分开设
  断言（A4）。
* 本文件只 import 纯函数与既有编码器：不建 session/engine、不联网、不读业务文件；
  纯度按 §10.3 分「名字档（辅助）+ 行为档（证明）」两档，不互换。
"""

import ast
import builtins
import dataclasses
import inspect
import re
import socket
import sys
import time
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.adapters.wps.errors import WpsDigestFieldNone
from src.adapters.wps.idempotency import canonical, digest_hex
from src.application import judgment_service as js
from src.application import judgment_snapshot_codec as codec
from src.application import wps_confirmation_context as wcc
from src.application.judgment_service import Reading, _canonical_input_of, _wrap_text
from src.application.judgment_snapshot_codec import parse_input_snapshot, unwrap_all
from src.application.wps_confirmation_context import (
    SUBJECT_SEGMENTS,
    ConfirmationContext,
    ConfirmationModuleError,
    ConfirmationPolicy,
    ConfirmationScope,
    ConfirmationSubject,
    ContextInvariantViolation,
    ContextState,
    ContextUnavailable,
    RiskCategory,
    SyncRequestConfirmationFields,
    SyncRequestFieldsInputTypeInvalid,
    SyncRequestFieldsValueInvalid,
    UnavailableReason,
    build_confirmation_context,
    build_confirmation_subject,
    confirmation_subject_digest,
    to_sync_request_fields,
)

# --------------------------------------------------------------------------- #
# §4 逐字钉住的快照样本与摘要（方案 v3 §4 正文，非手写虚构）                      #
# --------------------------------------------------------------------------- #

SNAPSHOT_RISK = (
    "16:batch_id=batch-110:readings=2273:12\n10:field_name=8:sfield_2\n9:group_key=1:n\n12:ne"
    "eds_review=2:b1\n16:normalized_value=5:s1.23\n7:page_no=2:s1\n8:raw_text=5:s1.23\n9:reco"
    "rd_no=1:n\n14:review_reasons=20:t115:slow_confidence\n19:uncertainty_invalid=2:b0\n4:uni"
    "t=3:smm\n15:value_qualifier=1:s\n17:value_uncertainty=1:n254:12\n10:field_name=8:sfield_"
    "5\n9:group_key=1:n\n12:needs_review=2:b0\n16:normalized_value=5:s1.23\n7:page_no=2:s1\n8"
    ":raw_text=5:s1.23\n9:record_no=1:n\n14:review_reasons=2:t0\n19:uncertainty_invalid=2:b0\n"
    "4:unit=3:smm\n15:value_qualifier=1:s\n17:value_uncertainty=1:n16:field_item_map=017:spec"
    "_version=sv-179:policy_version=pd0000000000000000000000000000000000000000000000000000000"
    "000000076:spec_digest=sd00000000000000000000000000000000000000000000000000000000000000"
)
DIGEST_RISK = "debee4b23466b594d683dce9c3d4792f6b5754c873434d34221ae51549413d4e"

SNAPSHOT_CLEAN = (
    "16:batch_id=batch-110:readings=2254:12\n10:field_name=8:sfield_2\n9:group_key=1:n\n12:ne"
    "eds_review=2:b0\n16:normalized_value=5:s1.23\n7:page_no=2:s1\n8:raw_text=5:s1.23\n9:reco"
    "rd_no=1:n\n14:review_reasons=2:t0\n19:uncertainty_invalid=2:b0\n4:unit=3:smm\n15:value_q"
    "ualifier=1:s\n17:value_uncertainty=1:n254:12\n10:field_name=8:sfield_5\n9:group_key=1:n\n"
    "12:needs_review=2:b0\n16:normalized_value=5:s1.23\n7:page_no=2:s1\n8:raw_text=5:s1.23\n9"
    ":record_no=1:n\n14:review_reasons=2:t0\n19:uncertainty_invalid=2:b0\n4:unit=3:smm\n15:va"
    "lue_qualifier=1:s\n17:value_uncertainty=1:n16:field_item_map=017:spec_version=sv-179:pol"
    "icy_version=pd0000000000000000000000000000000000000000000000000000000000000076:spec_dige"
    "st=sd00000000000000000000000000000000000000000000000000000000000000"
)
DIGEST_CLEAN = "a1c3915ba827ea6adbc14784f232ac8e6c4c57c9814031dbc82557cbfe46880d"

SNAPSHOT_UNCLASSIFIED = (
    "16:batch_id=batch-110:readings=2285:12\n10:field_name=8:sfield_2\n9:group_key=1:n\n12:ne"
    "eds_review=2:b1\n16:normalized_value=5:s1.23\n7:page_no=2:s1\n8:raw_text=5:s1.23\n9:reco"
    "rd_no=1:n\n14:review_reasons=32:t127:snot_validated:require_unit\n19:uncertainty_invalid"
    "=2:b0\n4:unit=3:smm\n15:value_qualifier=1:s\n17:value_uncertainty=1:n254:12\n10:field_na"
    "me=8:sfield_5\n9:group_key=1:n\n12:needs_review=2:b0\n16:normalized_value=5:s1.23\n7:pag"
    "e_no=2:s1\n8:raw_text=5:s1.23\n9:record_no=1:n\n14:review_reasons=2:t0\n19:uncertainty_i"
    "nvalid=2:b0\n4:unit=3:smm\n15:value_qualifier=1:s\n17:value_uncertainty=1:n16:field_item"
    "_map=017:spec_version=sv-179:policy_version=pd000000000000000000000000000000000000000000"
    "0000000000000000000076:spec_digest=sd000000000000000000000000000000000000000000000000000"
    "00000000000"
)
DIGEST_UNCLASSIFIED = "39677f656c6fa72d80e529ca9a007bfe61551362085ed6e154e7a9fc7680e6d1"

SNAPSHOT_TWO_RECORDS = (
    "16:batch_id=batch-110:readings=2273:12\n10:field_name=8:sfield_2\n9:group_key=1:n\n12:ne"
    "eds_review=2:b1\n16:normalized_value=5:s1.23\n7:page_no=2:s1\n8:raw_text=5:s1.23\n9:reco"
    "rd_no=1:n\n14:review_reasons=20:t115:slow_confidence\n19:uncertainty_invalid=2:b0\n4:uni"
    "t=3:smm\n15:value_qualifier=1:s\n17:value_uncertainty=1:n254:12\n10:field_name=8:sfield_"
    "9\n9:group_key=1:n\n12:needs_review=2:b0\n16:normalized_value=5:s1.23\n7:page_no=2:s2\n8"
    ":raw_text=5:s1.23\n9:record_no=1:n\n14:review_reasons=2:t0\n19:uncertainty_invalid=2:b0\n"
    "4:unit=3:smm\n15:value_qualifier=1:s\n17:value_uncertainty=1:n16:field_item_map=017:spec"
    "_version=sv-179:policy_version=pd0000000000000000000000000000000000000000000000000000000"
    "000000076:spec_digest=sd00000000000000000000000000000000000000000000000000000000000000"
)
DIGEST_TWO_RECORDS = "889cc24e7e97807438660ae5919f099970e49f80503cbefc9dc28d2d23b6e1ad"

POLICY = ConfirmationPolicy(
    version="confirm-policy-1",
    scopes=frozenset({ConfirmationScope.REVIEW_REASONS}),
    risk_review_reasons=frozenset({"low_confidence", "unparseable_numeric", "unresolved_record"}),
    risk_model_states=frozenset({"pending_model", "human_review"}),
    known_model_states=frozenset({"auto", "pending_model", "human_review"}),
)

POLICY_MODEL = ConfirmationPolicy(
    version="confirm-policy-1",
    scopes=frozenset({ConfirmationScope.REVIEW_REASONS, ConfirmationScope.MODEL_STATE}),
    risk_review_reasons=POLICY.risk_review_reasons,
    risk_model_states=frozenset({"pending_model", "human_review"}),
    known_model_states=frozenset({"auto", "pending_model", "human_review"}),
)

SNAPSHOT_EMPTY_DIGEST = sha256(b"").hexdigest()
HEX64_SEGMENTS = ("input_digest", "payload_digest")

SUBJECT_KWARGS: dict[str, str] = {
    "platform": "kdocs",
    "principal_id": "principal-1",
    "batch_id": "batch-1",
    "file_ref": "file-1",
    "sheet_id": "sheet-1",
    "judgment_run_id": "run-1",
    "input_digest": DIGEST_CLEAN,
    "record_key": "p:1",
    "op_kind": "append",
    "operation_discriminator": "d1",
    "mapping_version": "map-v1",
    "payload_digest": "b" * 64,
}

#: `judgment_snapshot_codec.py:86-95` 的 8 个真实 `SnapshotError.reason` 取值。
PARSE_REASONS = frozenset(
    {
        "empty_snapshot",
        "truncated",
        "unconsumed_tail",
        "duplicate_key",
        "wrong_type",
        "count_mismatch",
        "criterion_decode_failed",
        "unexpected_error",
    }
)

REASON_ORDER = tuple(UnavailableReason)
ROW_LEVEL_CODES = (
    UnavailableReason.RECORD_NOT_IN_SNAPSHOT,
    UnavailableReason.EVIDENCE_CONTRADICTION,
    UnavailableReason.RISK_REASON_UNCLASSIFIED,
)
SNAPSHOT_CODES = (
    UnavailableReason.SNAPSHOT_EMPTY,
    UnavailableReason.SNAPSHOT_DIGEST_MISMATCH,
    UnavailableReason.SNAPSHOT_UNPARSEABLE,
    UnavailableReason.SNAPSHOT_BATCH_MISMATCH,
)


# --------------------------------------------------------------------------- #
# 生成器与变异小工具                                                            #
# --------------------------------------------------------------------------- #


def _reading(
    page_no: int,
    field_name: str,
    *,
    needs_review: bool = False,
    review_reasons: tuple[str, ...] = (),
    group_key: str | None = None,
    record_no: int | None = None,
) -> Reading:
    """与 §4 四样本同形的读数（`raw_text`/`normalized_value`="1.23"、`unit`="mm"）。"""
    return Reading(
        page_no=page_no,
        field_name=field_name,
        raw_text="1.23",
        normalized_value="1.23",
        unit="mm",
        value_qualifier="",
        value_uncertainty=None,
        uncertainty_invalid=False,
        needs_review=needs_review,
        review_reasons=review_reasons,
        group_key=group_key,
        record_no=record_no,
    )


def _snapshot(readings: list[Reading], *, batch_id: str = "batch-1") -> str:
    """用既有纯函数 `_canonical_input_of` 生成真实形状的 `input_snapshot` 文本。"""
    return _canonical_input_of(
        batch_id=batch_id,
        readings=readings,
        field_item_map={},
        spec_version="sv-1",
        policy_version="pd" + "0" * 62,
        spec_digest="sd" + "0" * 62,
    )


def _digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _subject(**overrides: str) -> ConfirmationSubject:
    merged = dict(SUBJECT_KWARGS)
    merged.update(overrides)
    subject = build_confirmation_subject(**merged)
    assert isinstance(subject, ConfirmationSubject), subject
    return subject


def _build(
    text: str,
    *,
    policy: ConfirmationPolicy = POLICY,
    **subject_overrides: str,
) -> ConfirmationContext | ContextUnavailable:
    overrides = dict(subject_overrides)
    digest = overrides.pop("input_digest", None) or _digest(text)
    return build_confirmation_context(
        subject=_subject(input_digest=digest, **overrides),
        input_snapshot=text,
        policy=policy,
    )


def _render_chunk(entries: list[str]) -> str:
    return f"{len(entries)}\n" + "\n".join(entries)


def _chunk_entries(chunk: str) -> list[str]:
    _, _, body = chunk.partition("\n")
    return body.split("\n")


def _drop_dimension(chunk: str, dim: str) -> str:
    entries = _chunk_entries(chunk)
    kept = [item for item in entries if not item.startswith(f"{len(dim)}:{dim}=")]
    assert len(kept) == len(entries) - 1, entries
    return _render_chunk(kept)


def _add_dimension(chunk: str, dim: str, value: str) -> str:
    return _render_chunk([*_chunk_entries(chunk), f"{len(dim)}:{dim}={len(value)}:{value}"])


def _duplicate_dimension(chunk: str, dim: str) -> str:
    entries = _chunk_entries(chunk)
    original = next(item for item in entries if item.startswith(f"{len(dim)}:{dim}="))
    return _render_chunk([*entries, original])


def _replace_in_chunk(chunk: str, old: str, new: str) -> str:
    assert chunk.count(old) == 1, chunk
    return chunk.replace(old, new)


def _rebuild(chunks: list[str]) -> str:
    """块流重新串接：改过某一块正文后必须重算它自己的长度前缀。"""
    return "".join(_wrap_text(chunk) for chunk in chunks)


def _mutate_first_reading(text: str, mutate) -> str:
    chunks = list(unwrap_all(text))
    chunks[2] = mutate(chunks[2])
    return _rebuild(chunks)


def _readings_count(text: str, count: int) -> str:
    chunks = list(unwrap_all(text))
    key, _, _ = chunks[1].partition("=")
    chunks[1] = f"{key}={count}"
    return _rebuild(chunks)


BASE_TEXT = _snapshot(
    [
        _reading(1, "field_2", needs_review=True, review_reasons=("low_confidence",)),
        _reading(1, "field_5"),
    ]
)
EXTRA_DIM_TEXT = _mutate_first_reading(
    BASE_TEXT, lambda chunk: _add_dimension(chunk, "bogus", "sx")
)
MISSING_DIM_TEXT = _mutate_first_reading(BASE_TEXT, lambda chunk: _drop_dimension(chunk, "unit"))


def _build_clean(**overrides: str) -> ConfirmationContext | ContextUnavailable:
    return build_confirmation_context(
        subject=_subject(input_digest=DIGEST_CLEAN, **overrides),
        input_snapshot=SNAPSHOT_CLEAN,
        policy=POLICY,
    )


def _risk_outcome() -> ConfirmationContext | ContextUnavailable:
    return build_confirmation_context(
        subject=_subject(input_digest=DIGEST_RISK),
        input_snapshot=SNAPSHOT_RISK,
        policy=POLICY,
    )


def _unclassified_outcome() -> ConfirmationContext | ContextUnavailable:
    return build_confirmation_context(
        subject=_subject(input_digest=DIGEST_UNCLASSIFIED),
        input_snapshot=SNAPSHOT_UNCLASSIFIED,
        policy=POLICY,
    )


def _model_unbound_outcome() -> ConfirmationContext | ContextUnavailable:
    return build_confirmation_context(
        subject=_subject(input_digest=DIGEST_CLEAN),
        input_snapshot=SNAPSHOT_CLEAN,
        policy=POLICY_MODEL,
    )


def _digest_mismatch_outcome() -> ConfirmationContext | ContextUnavailable:
    return build_confirmation_context(
        subject=_subject(input_digest=DIGEST_CLEAN),
        input_snapshot=SNAPSHOT_CLEAN[:-1],
        policy=POLICY,
    )


#: 三态穷举与出口恒保守要逐个跑过的五类结果（§10「判定与出口」组）。
_OUTCOMES: dict[str, Callable[[], object]] = {
    "clean": _build_clean,
    "risk": _risk_outcome,
    "unavailable": _unclassified_outcome,
    "model-unbound": _model_unbound_outcome,
    "digest-mismatch": _digest_mismatch_outcome,
}


# --------------------------------------------------------------------------- #
# 组 · 生成器自验（钉住文本与现生成文本逐字节一致）                              #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("pinned_text", "pinned_digest", "readings"),
    [
        (
            SNAPSHOT_RISK,
            DIGEST_RISK,
            [
                _reading(1, "field_2", needs_review=True, review_reasons=("low_confidence",)),
                _reading(1, "field_5"),
            ],
        ),
        (SNAPSHOT_CLEAN, DIGEST_CLEAN, [_reading(1, "field_2"), _reading(1, "field_5")]),
        (
            SNAPSHOT_UNCLASSIFIED,
            DIGEST_UNCLASSIFIED,
            [
                _reading(
                    1,
                    "field_2",
                    needs_review=True,
                    review_reasons=("not_validated:require_unit",),
                ),
                _reading(1, "field_5"),
            ],
        ),
        (
            SNAPSHOT_TWO_RECORDS,
            DIGEST_TWO_RECORDS,
            [
                _reading(1, "field_2", needs_review=True, review_reasons=("low_confidence",)),
                _reading(2, "field_9"),
            ],
        ),
    ],
    ids=["risk", "clean", "unclassified", "two-records"],
)
def test_tharn01_generated_snapshot_equals_pinned_text(pinned_text, pinned_digest, readings):
    """本文件的生成器与 §4 逐字钉住的样本同源：文本逐字节相等、摘要复算相等。"""
    assert _snapshot(readings) == pinned_text
    assert _digest(pinned_text) == pinned_digest


# --------------------------------------------------------------------------- #
# 组 · §4 五例（断言逐字照抄方案 v3 正文）                                      #
# --------------------------------------------------------------------------- #


def _subject_for(*, record_key: str, input_digest: str) -> ConfirmationSubject:
    subject = build_confirmation_subject(
        platform="kdocs",
        principal_id="principal-1",
        batch_id="batch-1",
        file_ref="file-1",
        sheet_id="sheet-1",
        judgment_run_id="run-1",
        input_digest=input_digest,
        record_key=record_key,
        op_kind="append",
        operation_discriminator="d1",
        mapping_version="map-v1",
        payload_digest="b" * 64,
    )
    assert isinstance(subject, ConfirmationSubject)
    return subject


def test_tex01_risk_example_one():
    outcome = build_confirmation_context(
        subject=_subject_for(record_key="p:1", input_digest=DIGEST_RISK),
        input_snapshot=SNAPSHOT_RISK,
        policy=POLICY,
    )
    assert isinstance(outcome, ConfirmationContext)
    assert outcome.state is ContextState.RISK_PRESENT
    assert outcome.scope == frozenset({ConfirmationScope.REVIEW_REASONS})
    assert outcome.risk_categories == (RiskCategory.LOW_CONFIDENCE,)
    assert outcome.matched == ((1, "field_2", "low_confidence"),)
    assert outcome.evidence_rows == 2 and outcome.snapshot_row_count == 2
    assert to_sync_request_fields(outcome) == SyncRequestConfirmationFields(True, False, "")


def test_tex02_clean_example_two():
    outcome = build_confirmation_context(
        subject=_subject_for(record_key="p:1", input_digest=DIGEST_CLEAN),
        input_snapshot=SNAPSHOT_CLEAN,
        policy=POLICY,
    )
    assert isinstance(outcome, ConfirmationContext)
    assert outcome.state is ContextState.CLEAN
    assert outcome.scope == frozenset({ConfirmationScope.REVIEW_REASONS})
    assert outcome.risk_categories == () and outcome.matched == ()
    # A1/A2：分析态 CLEAN 也不打开门禁，写回出口仍是保守三元组。
    assert to_sync_request_fields(outcome) == SyncRequestConfirmationFields(True, False, "")


def test_tex03_unclassified_example_three():
    outcome = build_confirmation_context(
        subject=_subject_for(record_key="p:1", input_digest=DIGEST_UNCLASSIFIED),
        input_snapshot=SNAPSHOT_UNCLASSIFIED,
        policy=POLICY,
    )
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.RISK_REASON_UNCLASSIFIED,)
    assert "not_validated:require_unit" in outcome.detail[0]
    assert not isinstance(outcome, ConfirmationContext)
    assert to_sync_request_fields(outcome) == SyncRequestConfirmationFields(True, False, "")


def test_tex04_cross_record_counter_example_four():
    clean = build_confirmation_context(
        subject=_subject_for(record_key="p:2", input_digest=DIGEST_TWO_RECORDS),
        input_snapshot=SNAPSHOT_TWO_RECORDS,
        policy=POLICY,
    )
    risk = build_confirmation_context(
        subject=_subject_for(record_key="p:1", input_digest=DIGEST_TWO_RECORDS),
        input_snapshot=SNAPSHOT_TWO_RECORDS,
        policy=POLICY,
    )
    assert isinstance(clean, ConfirmationContext) and clean.state is ContextState.CLEAN
    assert clean.evidence_rows == 1 and clean.snapshot_row_count == 2
    assert isinstance(risk, ConfirmationContext) and risk.state is ContextState.RISK_PRESENT
    assert risk.evidence_rows == 1 and risk.matched == ((1, "field_2", "low_confidence"),)

    tampered = SNAPSHOT_TWO_RECORDS.replace("b1", "b0", 1)
    bad = build_confirmation_context(
        subject=_subject_for(record_key="p:1", input_digest=DIGEST_TWO_RECORDS),
        input_snapshot=tampered,
        policy=POLICY,
    )
    assert isinstance(bad, ContextUnavailable)
    assert bad.reasons[0] is UnavailableReason.SNAPSHOT_DIGEST_MISMATCH


def test_tex05_model_state_counter_example_five():
    outcome = build_confirmation_context(
        subject=_subject_for(record_key="p:1", input_digest=DIGEST_CLEAN),
        input_snapshot=SNAPSHOT_CLEAN,
        policy=POLICY_MODEL,
    )
    assert isinstance(outcome, ContextUnavailable)
    assert UnavailableReason.MODEL_STATE_UNBOUND in outcome.reasons


# --------------------------------------------------------------------------- #
# 组 · 主体（12 段）                                                            #
# --------------------------------------------------------------------------- #


def test_tsubj00_all_segments_present():
    names = tuple(field.name for field in dataclasses.fields(ConfirmationSubject))
    assert names == SUBJECT_SEGMENTS
    subject = _subject()
    assert subject.platform == "kdocs" and subject.payload_digest == "b" * 64


@pytest.mark.parametrize("segment", SUBJECT_SEGMENTS)
def test_tsubj01_each_segment_blanked_is_incomplete(segment):
    outcome = build_confirmation_subject(**{**SUBJECT_KWARGS, segment: ""})
    assert isinstance(outcome, ContextUnavailable)
    expected = (UnavailableReason.SUBJECT_INCOMPLETE,)
    if segment in HEX64_SEGMENTS:
        # 空摘要段同时是「空」与「形状不对」，两码都据实给出（声明序）。
        expected += (UnavailableReason.SUBJECT_SEGMENT_SHAPE_INVALID,)
    assert outcome.reasons == expected
    assert segment in outcome.detail[0]
    assert outcome.evidence_rows == 0 and outcome.snapshot_row_count == 0


@pytest.mark.parametrize(
    ("segment", "bad_value"),
    [
        ("input_digest", "A" * 64),
        ("input_digest", "0" * 63),
        ("input_digest", "g" * 64),
        ("input_digest", "z" * 63),
        ("payload_digest", "b" * 65),
        ("payload_digest", "b" * 63),
        ("payload_digest", "Bc" * 32),
    ],
)
def test_tsubj02_digest_segment_shape(segment, bad_value):
    outcome = build_confirmation_subject(**{**SUBJECT_KWARGS, segment: bad_value})
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.SUBJECT_SEGMENT_SHAPE_INVALID,)
    assert segment in outcome.detail[0]


def test_tsubj03_incomplete_and_shape_report_both_codes():
    outcome = build_confirmation_subject(
        **{**SUBJECT_KWARGS, "record_key": "", "input_digest": "x"}
    )
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (
        UnavailableReason.SUBJECT_INCOMPLETE,
        UnavailableReason.SUBJECT_SEGMENT_SHAPE_INVALID,
    )
    assert "record_key" in outcome.detail[0] and "input_digest" in outcome.detail[1]


@pytest.mark.parametrize("segment", SUBJECT_SEGMENTS)
def test_tsubj04_none_is_not_blank_but_raises(segment):
    """`None` 由既有编码器抛出，本模块不捕获、不折叠成空串（规则 6 同口径）。"""
    with pytest.raises(WpsDigestFieldNone):
        build_confirmation_subject(**{**SUBJECT_KWARGS, segment: None})


@pytest.mark.parametrize(
    "permuted",
    [
        ("batch_id", *SUBJECT_SEGMENTS[1:2], *SUBJECT_SEGMENTS[:1], *SUBJECT_SEGMENTS[2:]),
        tuple(reversed(SUBJECT_SEGMENTS)),
    ],
    ids=["swap-first-two", "reversed"],
)
def test_tsubj05_segment_order_mismatch_raises(monkeypatch, permuted):
    monkeypatch.setattr(wcc, "SUBJECT_SEGMENTS", permuted)
    with pytest.raises(ConfirmationModuleError):
        confirmation_subject_digest(_subject())


def test_tsubj06_digest_refuses_manually_incomplete_subject():
    illegal = ConfirmationSubject(**{**SUBJECT_KWARGS, "sheet_id": ""})
    with pytest.raises(ContextInvariantViolation):
        confirmation_subject_digest(illegal)


# --------------------------------------------------------------------------- #
# 组 · 策略（口径唯一）                                                         #
# --------------------------------------------------------------------------- #


def _policy_outcome(policy: ConfirmationPolicy) -> ContextUnavailable:
    outcome = _build(SNAPSHOT_CLEAN, policy=policy, input_digest=DIGEST_CLEAN)
    assert isinstance(outcome, ContextUnavailable)
    return outcome


def test_tpol00_valid_policy_is_not_rejected():
    assert isinstance(_build(SNAPSHOT_CLEAN, input_digest=DIGEST_CLEAN), ConfirmationContext)


@pytest.mark.parametrize(
    ("field", "value", "needle"),
    [
        ("version", "", "version 为空"),
        ("scopes", frozenset(), "scopes 为空集"),
        ("risk_review_reasons", frozenset(), "激活 REVIEW_REASONS"),
    ],
)
def test_tpol01_empty_sets_are_not_configured(field, value, needle):
    outcome = _policy_outcome(dataclasses.replace(POLICY, **{field: value}))
    assert outcome.reasons == (UnavailableReason.POLICY_NOT_CONFIGURED,)
    assert needle in outcome.detail[0]


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        # `∅ ⊆ 任何集合` 恒成立 ⇒ 这一例只可能命中第 3 条，就是 v3 §3 P1 第 4 条钉的「唯一口径」。
        ("risk_model_states", (UnavailableReason.POLICY_NOT_CONFIGURED,)),
        # known 为空而 risk 非空：第 3 条（激活维度未登记集合为空）与第 4 条（子集不满足）
        # 描述的是两条**不同**事实，按阶段总则在本阶段内一并给出，不互相覆盖。
        (
            "known_model_states",
            (UnavailableReason.POLICY_NOT_CONFIGURED, UnavailableReason.POLICY_INCONSISTENT),
        ),
    ],
)
def test_tpol02_model_state_sets_empty_when_activated_is_not_configured(field, expected):
    """裁定原文：激活 MODEL_STATE 而策略集合为空 ⇒ `NOT_CONFIGURED` 并停（不是 UNBOUND）。"""
    outcome = _policy_outcome(dataclasses.replace(POLICY_MODEL, **{field: frozenset()}))
    assert outcome.reasons == expected
    assert len(outcome.detail) == len(expected)
    assert UnavailableReason.MODEL_STATE_UNBOUND not in outcome.reasons


def test_tpol03_risk_model_states_not_subset_is_inconsistent():
    policy = dataclasses.replace(
        POLICY_MODEL,
        risk_model_states=frozenset({"auto"}),
        known_model_states=frozenset({"pending_model"}),
    )
    outcome = _policy_outcome(policy)
    assert outcome.reasons == (UnavailableReason.POLICY_INCONSISTENT,)
    assert "auto" in outcome.detail[0]


def test_tpol04_blank_reason_item_is_inconsistent():
    policy = dataclasses.replace(
        POLICY, risk_review_reasons=frozenset({"low_confidence", "", "  "})
    )
    outcome = _policy_outcome(policy)
    assert outcome.reasons == (UnavailableReason.POLICY_INCONSISTENT,)


def test_tpol05_scope_out_of_domain_is_inconsistent():
    policy = dataclasses.replace(
        POLICY, scopes=frozenset({ConfirmationScope.REVIEW_REASONS, "review_reason"})
    )
    outcome = _policy_outcome(policy)
    assert outcome.reasons == (UnavailableReason.POLICY_INCONSISTENT,)
    assert "域外" in outcome.detail[0]


def test_tpol06_one_input_maps_to_exactly_one_empty_set_code():
    """口径唯一：v3 §3 P1 第 1–3 条的空集合类输入只对应 `NOT_CONFIGURED`，不再对应 `INCONSISTENT`。

    `known_model_states=∅` 而 `risk_model_states` 非空**不在**本钉子内：那条输入同时命中第 3 条
    与第 4 条两条不同事实，其合并口径由 `test_tpol02` 钉死。
    """
    policies = (
        dataclasses.replace(POLICY, version=""),
        dataclasses.replace(POLICY, scopes=frozenset()),
        dataclasses.replace(POLICY, risk_review_reasons=frozenset()),
        dataclasses.replace(POLICY_MODEL, risk_model_states=frozenset()),
    )
    for policy in policies:
        outcome = _policy_outcome(policy)
        assert outcome.reasons == (UnavailableReason.POLICY_NOT_CONFIGURED,), policy
        assert UnavailableReason.POLICY_INCONSISTENT not in outcome.reasons


def test_tpol07_both_policy_codes_merge_in_declaration_order():
    policy = dataclasses.replace(
        POLICY_MODEL,
        version="",
        risk_model_states=frozenset({"not_in_known"}),
    )
    outcome = _policy_outcome(policy)
    assert outcome.reasons == (
        UnavailableReason.POLICY_NOT_CONFIGURED,
        UnavailableReason.POLICY_INCONSISTENT,
    )
    assert len(outcome.detail) == 2


# --------------------------------------------------------------------------- #
# 组 · 阶段边界（多因只聚合已安全判定项）                                        #
# --------------------------------------------------------------------------- #


def test_tphase01_p1_failure_does_not_run_later_phases():
    """P1 命中即停：返回体不得出现任何 `SNAPSHOT_*` 或行级码（后续阶段确实没跑）。"""
    outcome = build_confirmation_context(
        subject=_subject(input_digest="0" * 64),  # 摘要故意不符：本阶段无权报告它
        input_snapshot=SNAPSHOT_CLEAN,
        policy=dataclasses.replace(POLICY, version=""),
    )
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.POLICY_NOT_CONFIGURED,)
    assert not any(code in outcome.reasons for code in SNAPSHOT_CODES + ROW_LEVEL_CODES)


def test_tphase02_p1_inconsistent_does_not_run_later_phases():
    policy = dataclasses.replace(POLICY_MODEL, risk_model_states=frozenset({"not_in_known"}))
    outcome = build_confirmation_context(
        subject=_subject(input_digest="0" * 64),
        input_snapshot=SNAPSHOT_CLEAN,
        policy=policy,
    )
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.POLICY_INCONSISTENT,)
    assert UnavailableReason.MODEL_STATE_UNBOUND not in outcome.reasons


@pytest.mark.parametrize(
    ("text", "digest", "expected"),
    [
        ("", SNAPSHOT_EMPTY_DIGEST, UnavailableReason.SNAPSHOT_EMPTY),
        (SNAPSHOT_CLEAN[:-1], DIGEST_CLEAN, UnavailableReason.SNAPSHOT_DIGEST_MISMATCH),
        (MISSING_DIM_TEXT, _digest(MISSING_DIM_TEXT), UnavailableReason.SNAPSHOT_UNPARSEABLE),
        (BASE_TEXT, _digest(BASE_TEXT), UnavailableReason.SNAPSHOT_BATCH_MISMATCH),
    ],
    ids=["empty", "digest", "unparseable", "batch"],
)
def test_tphase03_p2_failure_does_not_run_row_checks(text, digest, expected):
    overrides: dict[str, str] = {}
    if expected is UnavailableReason.SNAPSHOT_BATCH_MISMATCH:
        overrides["batch_id"] = "batch-2"
    outcome = build_confirmation_context(
        subject=_subject(input_digest=digest, **overrides),
        input_snapshot=text,
        policy=POLICY,
    )
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (expected,)
    assert not any(code in outcome.reasons for code in ROW_LEVEL_CODES)


def test_tphase04_model_state_unbound_merges_with_row_code():
    """唯一可跨阶段合并的码：`MODEL_STATE_UNBOUND` 与 P4 行级码按声明序合并、都不吞。"""
    outcome = _build(SNAPSHOT_UNCLASSIFIED, policy=POLICY_MODEL, input_digest=DIGEST_UNCLASSIFIED)
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (
        UnavailableReason.MODEL_STATE_UNBOUND,
        UnavailableReason.RISK_REASON_UNCLASSIFIED,
    )
    assert [REASON_ORDER.index(item) for item in outcome.reasons] == sorted(
        REASON_ORDER.index(item) for item in outcome.reasons
    )
    assert len(outcome.detail) == 2


def test_tphase05_model_state_unbound_merges_with_snapshot_codes():
    cases = [
        ("", {}, (UnavailableReason.SNAPSHOT_EMPTY, UnavailableReason.MODEL_STATE_UNBOUND)),
        (
            BASE_TEXT,
            {"batch_id": "batch-2"},
            (UnavailableReason.SNAPSHOT_BATCH_MISMATCH, UnavailableReason.MODEL_STATE_UNBOUND),
        ),
        (
            SNAPSHOT_CLEAN[:-1],
            {"input_digest": DIGEST_CLEAN},
            (UnavailableReason.SNAPSHOT_DIGEST_MISMATCH, UnavailableReason.MODEL_STATE_UNBOUND),
        ),
    ]
    for text, overrides, expected in cases:
        digest = overrides.pop("input_digest", None) or _digest(text)
        outcome = build_confirmation_context(
            subject=_subject(input_digest=digest, **overrides),
            input_snapshot=text,
            policy=POLICY_MODEL,
        )
        assert isinstance(outcome, ContextUnavailable)
        assert outcome.reasons == expected


def test_tphase06_unbound_detail_names_the_policy_sets():
    outcome = _build(SNAPSHOT_CLEAN, policy=POLICY_MODEL, input_digest=DIGEST_CLEAN)
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.MODEL_STATE_UNBOUND,)
    assert "risk_model_states" in outcome.detail[0]
    assert not isinstance(outcome, ConfirmationContext)


# --------------------------------------------------------------------------- #
# 组 · 快照 · 摘要档（`input_digest` 保持不变，文本变异）                        #
# --------------------------------------------------------------------------- #


def test_tsum01_empty_snapshot_text():
    outcome = _build("", input_digest=SNAPSHOT_EMPTY_DIGEST)
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.SNAPSHOT_EMPTY,)
    assert UnavailableReason.SNAPSHOT_UNPARSEABLE not in outcome.reasons


def test_tsum02_empty_text_precedes_digest_check():
    outcome = _build("", input_digest="f" * 64)
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.SNAPSHOT_EMPTY,)
    assert UnavailableReason.SNAPSHOT_DIGEST_MISMATCH not in outcome.reasons


@pytest.mark.parametrize(
    ("text", "digest"),
    [
        (SNAPSHOT_RISK.replace("b1", "b0", 1), DIGEST_RISK),
        (SNAPSHOT_CLEAN[:-1], DIGEST_CLEAN),
        (SNAPSHOT_CLEAN[: len(SNAPSHOT_CLEAN) // 2], DIGEST_CLEAN),
        ("16:batch_id=batch-1", DIGEST_CLEAN),
        (EXTRA_DIM_TEXT, DIGEST_CLEAN),
    ],
    ids=["flag-flip", "tail-cut", "head-cut", "short-random", "extra-dimension"],
)
def test_tsum03_text_mutated_digest_unchanged(text, digest):
    outcome = build_confirmation_context(
        subject=_subject(input_digest=digest),
        input_snapshot=text,
        policy=POLICY,
    )
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.SNAPSHOT_DIGEST_MISMATCH,)
    assert UnavailableReason.SNAPSHOT_UNPARSEABLE not in outcome.reasons
    assert UnavailableReason.SNAPSHOT_EMPTY not in outcome.reasons


def test_tsum04_detail_has_two_digests_and_no_snapshot_text():
    outcome = _build(SNAPSHOT_CLEAN[:-1], input_digest=DIGEST_CLEAN)
    assert isinstance(outcome, ContextUnavailable)
    message = outcome.detail[0]
    assert SNAPSHOT_CLEAN not in message and SNAPSHOT_CLEAN[:-1] not in message
    assert _digest(SNAPSHOT_CLEAN[:-1]) in message and DIGEST_CLEAN in message
    assert re.findall(r"[0-9a-f]{64}", message) == [_digest(SNAPSHOT_CLEAN[:-1]), DIGEST_CLEAN]


# --------------------------------------------------------------------------- #
# 组 · 快照 · 解析档（变异后先重算 sha256，再作为 `input_digest` 传入）           #
# --------------------------------------------------------------------------- #


def _parse_layer(text: str) -> ContextUnavailable:
    outcome = _build(text)
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.SNAPSHOT_UNPARSEABLE,)
    assert outcome.detail[0].startswith("reason=")
    reported = outcome.detail[0].removeprefix("reason=").split(" ", 1)[0]
    assert reported in PARSE_REASONS
    assert UnavailableReason.SNAPSHOT_DIGEST_MISMATCH not in outcome.reasons
    return outcome


@pytest.mark.parametrize(
    ("text", "expected_reason"),
    [
        (BASE_TEXT[:-5], "truncated"),
        ("hello-there-not-a-snapshot", "truncated"),
        (
            _mutate_first_reading(BASE_TEXT, lambda chunk: _duplicate_dimension(chunk, "page_no")),
            "duplicate_key",
        ),
        (
            _mutate_first_reading(
                BASE_TEXT,
                lambda chunk: _replace_in_chunk(
                    chunk, "12:needs_review=2:b1", "12:needs_review=2:x1"
                ),
            ),
            "wrong_type",
        ),
        (MISSING_DIM_TEXT, "truncated"),
        (EXTRA_DIM_TEXT, "unconsumed_tail"),
        (_readings_count(BASE_TEXT, 3), "count_mismatch"),
    ],
    ids=["cut", "random", "dup-key", "wrong-type", "missing-dim", "extra-dim", "count"],
)
def test_tpar01_parse_failures_reach_the_parse_branch(text, expected_reason):
    outcome = _parse_layer(text)
    assert f"reason={expected_reason}" in outcome.detail[0]


def test_tpar02_summary_and_parse_channels_are_independent():
    """A4：同一处变异，摘要不变时只走摘要档、摘要重算后只走解析档。"""
    keep_digest = _build(MISSING_DIM_TEXT, input_digest=_digest(BASE_TEXT))
    recompute_digest = _build(MISSING_DIM_TEXT)
    assert isinstance(keep_digest, ContextUnavailable)
    assert keep_digest.reasons == (UnavailableReason.SNAPSHOT_DIGEST_MISMATCH,)
    assert isinstance(recompute_digest, ContextUnavailable)
    assert recompute_digest.reasons == (UnavailableReason.SNAPSHOT_UNPARSEABLE,)


def test_tpar03_parse_reason_value_set_is_the_real_eight():
    """值域按 `judgment_snapshot_codec.py:86-95` 的 8 个常量写死，不继承 `:125` 的「六个」措辞。"""
    declared = frozenset(
        value
        for name, value in vars(codec).items()
        if name.startswith("REASON_") and isinstance(value, str)
    )
    assert declared == PARSE_REASONS
    assert len(PARSE_REASONS) == 8


# --------------------------------------------------------------------------- #
# 组 · 记录归属                                                                 #
# --------------------------------------------------------------------------- #


def test_town01_record_absent_from_snapshot():
    outcome = _build(BASE_TEXT, record_key="p:9")
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.RECORD_NOT_IN_SNAPSHOT,)
    assert "p:1" in outcome.detail[0]
    assert outcome.evidence_rows == 0 and outcome.snapshot_row_count == 2


def test_town02_group_and_record_preferred_key():
    text = _snapshot(
        [
            _reading(2, "field_2", needs_review=True, review_reasons=("low_confidence",)),
            _reading(2, "field_5", group_key="g1", record_no=1),
        ]
    )
    hit = build_confirmation_context(
        subject=_subject(input_digest=_digest(text), record_key="p:2|g:g1|r:1"),
        input_snapshot=text,
        policy=POLICY,
    )
    assert isinstance(hit, ConfirmationContext)
    assert hit.evidence_rows == 1 and hit.snapshot_row_count == 2
    assert hit.matched == ()  # 优先分支那一行没有 reason ⇒ 本记录清洁

    fallback = build_confirmation_context(
        subject=_subject(input_digest=_digest(text), record_key="p:2"),
        input_snapshot=text,
        policy=POLICY,
    )
    assert isinstance(fallback, ConfirmationContext)
    assert fallback.evidence_rows == 1
    assert fallback.matched == ((2, "field_2", "low_confidence"),)


def test_town03_only_this_records_rows_are_evidence():
    text = _snapshot(
        [
            _reading(1, "field_a", needs_review=True, review_reasons=("low_confidence",)),
            _reading(1, "field_b", needs_review=True, review_reasons=("unresolved_record",)),
            _reading(2, "field_c", needs_review=True, review_reasons=("low_confidence",)),
        ]
    )
    outcome = _build(text, record_key="p:1")
    assert isinstance(outcome, ConfirmationContext)
    assert outcome.evidence_rows == 2 and outcome.snapshot_row_count == 3
    assert outcome.matched == (
        (1, "field_a", "low_confidence"),
        (1, "field_b", "unresolved_record"),
    )
    assert outcome.risk_categories == (
        RiskCategory.LOW_CONFIDENCE,
        RiskCategory.UNRESOLVED_RECORD,
    )


def test_town04_snapshot_scope_is_visible_in_counts():
    outcome = _build(SNAPSHOT_TWO_RECORDS, input_digest=DIGEST_TWO_RECORDS, record_key="p:2")
    assert isinstance(outcome, ConfirmationContext)
    assert outcome.evidence_rows < outcome.snapshot_row_count


def test_town05_same_page_two_rows_are_all_this_record():
    text = _snapshot(
        [
            _reading(1, "field_a", needs_review=True, review_reasons=("low_confidence",)),
            _reading(1, "field_b"),
        ]
    )
    outcome = _build(text, record_key="p:1")
    assert isinstance(outcome, ConfirmationContext)
    assert outcome.evidence_rows == 2 and outcome.snapshot_row_count == 2
    assert outcome.matched == ((1, "field_a", "low_confidence"),)


# --------------------------------------------------------------------------- #
# 组 · 跨批 / 跨 run                                                            #
# --------------------------------------------------------------------------- #


def test_tbatc01_cross_batch_snapshot_rejected():
    outcome = _build(BASE_TEXT, batch_id="batch-2")
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.SNAPSHOT_BATCH_MISMATCH,)
    assert "batch-2" in outcome.detail[0] and "batch-1" in outcome.detail[0]


def test_tbatc02_run_id_is_bound_but_never_claimed_proved():
    """本单元证明不了 run↔快照出处（G1）：换 run id 判定不变，契约里也没有「已证」字段。"""
    other = _build(SNAPSHOT_CLEAN, input_digest=DIGEST_CLEAN, judgment_run_id="run-OTHER")
    same = _build(SNAPSHOT_CLEAN, input_digest=DIGEST_CLEAN, judgment_run_id="run-1")
    assert isinstance(other, ConfirmationContext) and isinstance(same, ConfirmationContext)
    judgement = dataclasses.replace(other, subject=same.subject)
    assert judgement == same
    names = {field.name for field in dataclasses.fields(ConfirmationContext)}
    assert names.isdisjoint({"run_verified", "source_verified", "run_association_proved"})
    assert other.subject.judgment_run_id == "run-OTHER"


# --------------------------------------------------------------------------- #
# 组 · 矛盾输入                                                                 #
# --------------------------------------------------------------------------- #


def test_tcont01_false_with_reason_is_contradiction():
    text = _snapshot(
        [_reading(1, "field_2", needs_review=False, review_reasons=("low_confidence",))]
    )
    outcome = _build(text)
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.EVIDENCE_CONTRADICTION,)
    message = outcome.detail[0]
    assert "1|field_2|0|" in message
    assert "needs_review=False" in message and "low_confidence" in message


def test_tcont02_true_without_reason_is_contradiction():
    text = _snapshot([_reading(1, "field_3", needs_review=True, review_reasons=())])
    outcome = _build(text)
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.EVIDENCE_CONTRADICTION,)
    assert "needs_review=True" in outcome.detail[0]


def test_tcont03_both_kinds_collected_into_one_code():
    text = _snapshot(
        [
            _reading(1, "field_a", needs_review=False, review_reasons=("low_confidence",)),
            _reading(1, "field_b", needs_review=True, review_reasons=()),
        ]
    )
    outcome = _build(text)
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.EVIDENCE_CONTRADICTION,)
    assert "1|field_a|0|" in outcome.detail[0] and "1|field_b|1|" in outcome.detail[0]


def test_tcont04_detail_is_bounded_and_counts_omitted():
    text = _snapshot(
        [_reading(1, f"field_{index}", needs_review=True, review_reasons=()) for index in range(5)]
    )
    outcome = _build(text)
    assert isinstance(outcome, ContextUnavailable)
    assert "共 5 处，余下省略" in outcome.detail[0]


# --------------------------------------------------------------------------- #
# 组 · 未登记类别                                                               #
# --------------------------------------------------------------------------- #


def test_tunc01_mixed_registered_and_unregistered_still_unavailable():
    text = _snapshot(
        [
            _reading(1, "field_a", needs_review=True, review_reasons=("low_confidence",)),
            _reading(
                1, "field_b", needs_review=True, review_reasons=("not_validated:require_unit",)
            ),
        ]
    )
    outcome = _build(text)
    assert isinstance(outcome, ContextUnavailable)
    assert not isinstance(outcome, ConfirmationContext)
    assert outcome.reasons == (UnavailableReason.RISK_REASON_UNCLASSIFIED,)
    assert "not_validated:require_unit" in outcome.detail[0]


def test_tunc02_registered_risk_does_not_swallow_unregistered():
    """变异 M-3 的靶心：已登记命中存在时，未登记值仍判不可用而不是 `RISK_PRESENT`。"""
    text = _snapshot(
        [
            _reading(1, "field_a", needs_review=True, review_reasons=("unparseable_numeric",)),
            _reading(1, "field_b", needs_review=True, review_reasons=("mystery",)),
        ]
    )
    outcome = _build(text)
    assert isinstance(outcome, ContextUnavailable)
    assert not isinstance(outcome, ConfirmationContext)
    assert not hasattr(outcome, "state")
    assert outcome.reasons == (UnavailableReason.RISK_REASON_UNCLASSIFIED,)


def test_tunc03_unclassified_and_contradiction_merge():
    text = _snapshot([_reading(1, "field_a", needs_review=False, review_reasons=("mystery",))])
    outcome = _build(text)
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (
        UnavailableReason.RISK_REASON_UNCLASSIFIED,
        UnavailableReason.EVIDENCE_CONTRADICTION,
    )


def test_tunc04_other_registered_reason_is_classified_not_unclassified():
    text = _snapshot([_reading(1, "field_a", needs_review=True, review_reasons=("other_known",))])
    policy = dataclasses.replace(
        POLICY, risk_review_reasons=frozenset({"low_confidence", "other_known"})
    )
    outcome = _build(text, policy=policy)
    assert isinstance(outcome, ConfirmationContext)
    assert outcome.risk_categories == (RiskCategory.OTHER_REGISTERED,)


# --------------------------------------------------------------------------- #
# 组 · 模型状态维度                                                             #
# --------------------------------------------------------------------------- #


def test_tmod01_clean_snapshot_with_model_scope_is_unavailable():
    outcome = _build(BASE_TEXT, policy=POLICY_MODEL)
    assert isinstance(outcome, ContextUnavailable)
    assert outcome.reasons == (UnavailableReason.MODEL_STATE_UNBOUND,)
    assert not isinstance(outcome, ConfirmationContext)


def test_tmod02_review_only_scope_can_reach_clean():
    outcome = _build(SNAPSHOT_CLEAN, input_digest=DIGEST_CLEAN)
    assert isinstance(outcome, ConfirmationContext)
    assert outcome.state is ContextState.CLEAN
    assert to_sync_request_fields(outcome) == SyncRequestConfirmationFields(True, False, "")


def test_tmod03_risk_category_api_is_closed_and_model_state_only_unavailable():
    """公开 `RiskCategory` 集合封闭为本单元实际能产出的四个值；型号状态维度只会走不可用出口。

    「不产出」不能靠引用一个预留成员来证明：引用被删除的枚举即等于把它留在公开 API 里。
    这里改为直接钉死声明集合，再逐个校验产出的类别只能是声明成员，
    最后用 `POLICY_MODEL` 证明型号状态绑不上运行时只得到 `MODEL_STATE_UNBOUND`。
    """
    assert {category.value for category in RiskCategory} == {
        "low_confidence",
        "unparseable_numeric",
        "unresolved_record",
        "other_registered",
    }
    declared = frozenset(RiskCategory)
    seen = []
    for text in (SNAPSHOT_RISK, SNAPSHOT_CLEAN, SNAPSHOT_TWO_RECORDS, BASE_TEXT):
        for record_key in ("p:1", "p:2"):
            outcome = build_confirmation_context(
                subject=_subject(input_digest=_digest(text), record_key=record_key),
                input_snapshot=text,
                policy=POLICY,
            )
            if isinstance(outcome, ConfirmationContext):
                seen.append(outcome)
    assert seen, "遍历应至少产出一个分析上下文"
    for outcome in seen:
        assert frozenset(outcome.risk_categories) <= declared

    unavailable = _build(SNAPSHOT_CLEAN, policy=POLICY_MODEL)
    assert isinstance(unavailable, ContextUnavailable)
    assert unavailable.reasons == (UnavailableReason.MODEL_STATE_UNBOUND,)


def test_tmod04_any_collected_reason_never_returns_context():
    """「只要收集到任一原因就绝不返回 `ConfirmationContext`」的穷举式钉子。"""
    failing_inputs = [
        (SNAPSHOT_CLEAN, {"input_digest": DIGEST_CLEAN}, dataclasses.replace(POLICY, version="")),
        (SNAPSHOT_CLEAN, {"input_digest": "0" * 64}, POLICY),
        ("", {"input_digest": SNAPSHOT_EMPTY_DIGEST}, POLICY),
        (SNAPSHOT_CLEAN, {"input_digest": DIGEST_CLEAN}, POLICY_MODEL),
        (SNAPSHOT_UNCLASSIFIED, {"input_digest": DIGEST_UNCLASSIFIED}, POLICY),
        (BASE_TEXT, {"record_key": "p:9"}, POLICY),
        (BASE_TEXT, {"batch_id": "batch-2"}, POLICY),
    ]
    for text, overrides, policy in failing_inputs:
        if text and "input_digest" not in overrides:
            overrides = {**overrides, "input_digest": _digest(text)}
        outcome = build_confirmation_context(
            subject=_subject(**overrides), input_snapshot=text, policy=policy
        )
        assert isinstance(outcome, ContextUnavailable), (text[:16], overrides, policy)
        assert outcome.reasons and len(outcome.detail) == len(outcome.reasons)


# --------------------------------------------------------------------------- #
# 组 · 判定与出口（三态穷举 + 反射）                                            #
# --------------------------------------------------------------------------- #


def _outcome(name: str):
    return _OUTCOMES[name]()


@pytest.mark.parametrize("name", sorted(_OUTCOMES))
def test_texit01_three_state_exhaustion_gives_same_triple(name):
    fields = to_sync_request_fields(_outcome(name))
    assert dataclasses.astuple(fields) == (True, False, "")


@pytest.mark.parametrize("name", sorted(_OUTCOMES))
def test_t_never_human_confirmed(name):
    fields = to_sync_request_fields(_outcome(name))
    assert fields.requires_human_confirmation is True
    assert fields.human_confirmed is False
    assert fields.confirmation_ref == ""


def test_texit02_all_triples_are_identical():
    results = [dataclasses.astuple(to_sync_request_fields(_outcome(name))) for name in _OUTCOMES]
    assert len(results) == len(_OUTCOMES)
    assert all(item == (True, False, "") for item in results)
    assert len(set(results)) == 1


def test_t_no_credential_parameter():
    """出口签名里没有凭据/绑定/时钟入参：无法构造「带凭据 ⇒ True」的正例。"""
    parameters = list(inspect.signature(to_sync_request_fields).parameters)
    assert parameters == ["outcome"]
    varnames = to_sync_request_fields.__code__.co_varnames
    for forbidden in ("credential", "binding", "now", "token", "actor"):
        assert forbidden not in varnames
    for forbidden in (
        "ConfirmationCredential",
        "ConfirmationBinding",
        "confirmation_binding",
        "binding_is_live",
        "credential",
    ):
        assert not hasattr(wcc, forbidden)


def test_t_init_rejects_illegal_values():
    for args in (
        (True, True, "x"),
        (True, False, "ref"),
        (False, False, ""),
        (0, False, ""),
        (True, 0, ""),
        (True, False, None),
    ):
        with pytest.raises(SyncRequestFieldsValueInvalid):
            SyncRequestConfirmationFields(*args)


class ExitValueMismatch(Exception):
    """出口值断言层专用异常：与构造守卫层分开归因，不用 `assert` 混证。"""


def _exit_triple(fields) -> tuple[object, object, object]:
    return (
        fields.requires_human_confirmation,
        fields.human_confirmed,
        fields.confirmation_ref,
    )


def _require_conservative_exit(triple: tuple[object, object, object]) -> None:
    """只比对三元组实际值：`is`/`==` 都用严格比较，0 与 "" 之类假值等价物一律算不一致。"""
    if triple != (True, False, "") or not (
        triple[0] is True and triple[1] is False and triple[2] == ""
    ):
        raise ExitValueMismatch(f"出口三元组不保守：{triple!r}")


def test_texit04_exit_value_layer_is_independent_of_constructor_guard(monkeypatch):
    """分层出口测试：守卫层与出口值断言层各证一次，绝不合并成同一个「已测事实」。

    第 1 层（`SyncRequestConfirmationFields.__post_init__`）只在正常构造路径上拦非法值，
    见 `test_t_init_rejects_illegal_values`。本测试在测试驱动内临时摘掉该守卫
    （`monkeypatch` 结束时自动还原，真实工程代码路径不经此绕过），
    再单独证明第 2 层——出口三元组的值断言——仍能把 `requires=False` 拦下：
    也就是说即使守卫被绕过，翻转出口值也不会静默通过。
    """
    normal = to_sync_request_fields(_build(SNAPSHOT_CLEAN, input_digest=DIGEST_CLEAN))
    _require_conservative_exit(_exit_triple(normal))

    # 第 1 层在位：非法构造在 `__post_init__` 就抛，根本走不到值断言。
    with pytest.raises(SyncRequestFieldsValueInvalid):
        SyncRequestConfirmationFields(False, False, "")

    # 仅测试驱动摘掉第 1 层（`monkeypatch` 结束时自动还原，真实代码路径不经此绕过）：
    # 同一次构造此刻能成功产出实例，说明两层的触发点确实不同。
    monkeypatch.setattr(SyncRequestConfirmationFields, "__post_init__", lambda self: None)
    flipped = SyncRequestConfirmationFields(False, False, "")

    # 第 2 层独立成立：值断言不回看守卫，仍拦住 requires=False。
    with pytest.raises(ExitValueMismatch):
        _require_conservative_exit(_exit_triple(flipped))


def test_t_context_has_no_requires_field():
    names = tuple(field.name for field in dataclasses.fields(ConfirmationContext))
    assert "requires_human_confirmation" not in names
    assert "human_confirmed" not in names
    assert "confirmation_ref" not in names
    assert names == (
        "state",
        "scope",
        "policy_version",
        "risk_categories",
        "matched",
        "evidence_rows",
        "snapshot_row_count",
        "subject",
    )
    assert tuple(field.name for field in dataclasses.fields(SyncRequestConfirmationFields)) == (
        "requires_human_confirmation",
        "human_confirmed",
        "confirmation_ref",
    )


def test_t_context_carries_policy_and_scope():
    outcome = _build(SNAPSHOT_CLEAN, input_digest=DIGEST_CLEAN)
    assert isinstance(outcome, ConfirmationContext)
    assert outcome.policy_version == POLICY.version
    assert outcome.scope == POLICY.scopes
    assert outcome.subject == _subject(input_digest=DIGEST_CLEAN)


def test_t_unknown_state_raises_not_clean():
    """绕过构造守卫（`object.__setattr__`）造出未知 state ⇒ 显式抛错，不回落清洁出口。"""
    outcome = _build(SNAPSHOT_CLEAN, input_digest=DIGEST_CLEAN)
    assert isinstance(outcome, ConfirmationContext)
    object.__setattr__(outcome, "state", "clean_sir")
    with pytest.raises(SyncRequestFieldsInputTypeInvalid):
        to_sync_request_fields(outcome)


def test_t_unknown_outcome_type_raises_not_clean():
    with pytest.raises(SyncRequestFieldsInputTypeInvalid):
        to_sync_request_fields(SimpleNamespace(state="clean"))
    with pytest.raises(SyncRequestFieldsInputTypeInvalid):
        to_sync_request_fields("clean")


def test_texit03_converter_never_reads_authorization_fields():
    """保证来源①：函数体从不回读 `human_confirmed`/`confirmation_ref`，只构造常量。"""
    assert "human_confirmed" not in to_sync_request_fields.__code__.co_names
    assert "confirmation_ref" not in to_sync_request_fields.__code__.co_names
    assert "risk_categories" not in to_sync_request_fields.__code__.co_names
    for name in sorted(_OUTCOMES):
        assert dataclasses.astuple(to_sync_request_fields(_outcome(name))) == (True, False, "")


# --------------------------------------------------------------------------- #
# 组 · 构造守卫（与出口断言分层，变异报告按这两层分别归因）                      #
# --------------------------------------------------------------------------- #


def _ctx(**overrides):
    kwargs = {
        "state": ContextState.CLEAN,
        "scope": frozenset({ConfirmationScope.REVIEW_REASONS}),
        "policy_version": "confirm-policy-1",
        "risk_categories": (),
        "matched": (),
        "evidence_rows": 1,
        "snapshot_row_count": 2,
        "subject": _subject(),
    }
    kwargs.update(overrides)
    return ConfirmationContext(**kwargs)


def test_tguard01_context_rejects_bad_state_type():
    with pytest.raises(ContextInvariantViolation):
        _ctx(state="clean_sir")


def test_tguard02_context_rejects_empty_or_foreign_scope():
    with pytest.raises(ContextInvariantViolation):
        _ctx(scope=frozenset())
    with pytest.raises(ContextInvariantViolation):
        _ctx(scope=frozenset({"review_reasons"}))


def test_tguard03_context_rejects_blank_policy_version():
    with pytest.raises(ContextInvariantViolation):
        _ctx(policy_version="")


@pytest.mark.parametrize("rows", [(-1, 2), (2, -1), (3, 2)])
def test_tguard04_context_rejects_impossible_rows(rows):
    with pytest.raises(ContextInvariantViolation):
        _ctx(evidence_rows=rows[0], snapshot_row_count=rows[1])


def test_tguard05_context_rejects_clean_with_risk_and_risk_without_categories():
    with pytest.raises(ContextInvariantViolation):
        _ctx(risk_categories=(RiskCategory.LOW_CONFIDENCE,))
    with pytest.raises(ContextInvariantViolation):
        _ctx(matched=((1, "field_2", "low_confidence"),))
    with pytest.raises(ContextInvariantViolation):
        _ctx(state=ContextState.RISK_PRESENT, risk_categories=())


def test_tguard06_unavailable_rejects_empty_duplicate_and_foreign_reasons():
    valid = ContextUnavailable(
        reasons=(UnavailableReason.SNAPSHOT_EMPTY,),
        detail=("x",),
        evidence_rows=0,
        snapshot_row_count=0,
    )
    assert valid.reasons[0] is UnavailableReason.SNAPSHOT_EMPTY
    with pytest.raises(ContextInvariantViolation):
        ContextUnavailable(reasons=(), detail=(), evidence_rows=0, snapshot_row_count=0)
    with pytest.raises(ContextInvariantViolation):
        ContextUnavailable(
            reasons=(UnavailableReason.SNAPSHOT_EMPTY, UnavailableReason.SNAPSHOT_EMPTY),
            detail=("x", "y"),
            evidence_rows=0,
            snapshot_row_count=0,
        )
    with pytest.raises(ContextInvariantViolation):
        ContextUnavailable(
            reasons=(UnavailableReason.SNAPSHOT_EMPTY, "snapshot_empty"),
            detail=("x", "y"),
            evidence_rows=0,
            snapshot_row_count=0,
        )


def test_tguard07_unavailable_rejects_wrong_order_and_detail_skew():
    with pytest.raises(ContextInvariantViolation):
        ContextUnavailable(
            reasons=(
                UnavailableReason.EVIDENCE_CONTRADICTION,
                UnavailableReason.RISK_REASON_UNCLASSIFIED,
            ),
            detail=("a", "b"),
            evidence_rows=1,
            snapshot_row_count=1,
        )
    with pytest.raises(ContextInvariantViolation):
        ContextUnavailable(
            reasons=(UnavailableReason.SNAPSHOT_EMPTY,),
            detail=("a", "b"),
            evidence_rows=1,
            snapshot_row_count=1,
        )
    with pytest.raises(ContextInvariantViolation):
        ContextUnavailable(
            reasons=(UnavailableReason.SNAPSHOT_EMPTY,),
            detail=("a",),
            evidence_rows=-1,
            snapshot_row_count=0,
        )


def test_tguard08_valid_illegal_free_constructions_stand():
    assert _ctx().state is ContextState.CLEAN
    unbound = ContextUnavailable(
        reasons=(
            UnavailableReason.SNAPSHOT_BATCH_MISMATCH,
            UnavailableReason.MODEL_STATE_UNBOUND,
        ),
        detail=("a", "b"),
        evidence_rows=0,
        snapshot_row_count=3,
    )
    assert [REASON_ORDER.index(item) for item in unbound.reasons] == [7, 9]


#: 非整数行数：`bool` 是 `int` 子类、`nan` 让全部比较恒为 False，两者都必须显式拒绝。
NON_INT_ROW_VALUES = (True, False, 1.0, 0.0, float("nan"), float("inf"), "1", None)


@pytest.mark.parametrize("value", NON_INT_ROW_VALUES)
def test_tguard09_context_rejects_non_integer_row_values(value):
    with pytest.raises(ContextInvariantViolation):
        _ctx(evidence_rows=value, snapshot_row_count=2)
    with pytest.raises(ContextInvariantViolation):
        _ctx(evidence_rows=1, snapshot_row_count=value)


def test_tguard10_context_requires_one_to_n_evidence_rows():
    """成功上下文契约 `1 <= evidence_rows <= snapshot_row_count`：下界 0 与越界都要拒。"""
    with pytest.raises(ContextInvariantViolation):
        _ctx(evidence_rows=0, snapshot_row_count=2)
    with pytest.raises(ContextInvariantViolation):
        _ctx(evidence_rows=0, snapshot_row_count=0)
    with pytest.raises(ContextInvariantViolation):
        _ctx(evidence_rows=3, snapshot_row_count=2)
    with pytest.raises(ContextInvariantViolation):
        _ctx(evidence_rows=2, snapshot_row_count=1)
    for evidence, total in ((1, 1), (1, 2), (5, 5)):
        assert _ctx(evidence_rows=evidence, snapshot_row_count=total).evidence_rows == evidence


def test_tguard11_unavailable_requires_zero_to_n_evidence_rows():
    """不可用结果契约 `0 <= evidence_rows <= snapshot_row_count`：合法 0 行语义不变。"""
    for evidence, total in ((0, 0), (0, 5), (5, 5)):
        built = ContextUnavailable(
            reasons=(UnavailableReason.SNAPSHOT_EMPTY,),
            detail=("x",),
            evidence_rows=evidence,
            snapshot_row_count=total,
        )
        assert (built.evidence_rows, built.snapshot_row_count) == (evidence, total)
    with pytest.raises(ContextInvariantViolation):
        ContextUnavailable(
            reasons=(UnavailableReason.SNAPSHOT_EMPTY,),
            detail=("x",),
            evidence_rows=6,
            snapshot_row_count=5,
        )


@pytest.mark.parametrize("value", NON_INT_ROW_VALUES)
def test_tguard12_unavailable_rejects_non_integer_row_values(value):
    with pytest.raises(ContextInvariantViolation):
        ContextUnavailable(
            reasons=(UnavailableReason.SNAPSHOT_EMPTY,),
            detail=("x",),
            evidence_rows=value,
            snapshot_row_count=5,
        )
    with pytest.raises(ContextInvariantViolation):
        ContextUnavailable(
            reasons=(UnavailableReason.SNAPSHOT_EMPTY,),
            detail=("x",),
            evidence_rows=0,
            snapshot_row_count=value,
        )
    with pytest.raises(ContextInvariantViolation):
        ContextUnavailable(
            reasons=(UnavailableReason.SNAPSHOT_EMPTY,),
            detail=("x",),
            evidence_rows=-1,
            snapshot_row_count=5,
        )


def test_tguard13_negative_evidence_is_rejected_by_the_shared_guard():
    """两个结果类共用同一条下限检查：`evidence_rows=-1` 在成功侧同样要拒。"""
    with pytest.raises(ContextInvariantViolation):
        _ctx(evidence_rows=-1, snapshot_row_count=2)


# --------------------------------------------------------------------------- #
# 组 · 不变式（不改入参、不定序、不折叠）                                        #
# --------------------------------------------------------------------------- #


def test_tinv01_inputs_are_not_mutated():
    text = SNAPSHOT_RISK
    subject = _subject(input_digest=DIGEST_RISK)
    policy = POLICY
    before = (text, dataclasses.astuple(subject), dataclasses.astuple(policy))
    build_confirmation_context(subject=subject, input_snapshot=text, policy=policy)
    after = (text, dataclasses.astuple(subject), dataclasses.astuple(policy))
    assert before == after


def test_tinv02_matched_order_is_snapshot_order():
    text = _snapshot(
        [
            _reading(1, "field_9", needs_review=True, review_reasons=("low_confidence",)),
            _reading(1, "field_2", needs_review=True, review_reasons=("unresolved_record",)),
            _reading(1, "field_5", needs_review=True, review_reasons=("unparseable_numeric",)),
        ]
    )
    parsed_order = [
        (reading.page_no, reading.field_name) for reading in parse_input_snapshot(text).readings
    ]
    outcome = _build(text)
    assert isinstance(outcome, ConfirmationContext)
    assert [(page, name) for page, name, _ in outcome.matched] == parsed_order
    assert outcome.matched == (
        (1, "field_2", "unresolved_record"),
        (1, "field_5", "unparseable_numeric"),
        (1, "field_9", "low_confidence"),
    )
    assert outcome.risk_categories == (
        RiskCategory.LOW_CONFIDENCE,
        RiskCategory.UNPARSEABLE_NUMERIC,
        RiskCategory.UNRESOLVED_RECORD,
    )  # 类别按枚举声明序，不随命中顺序变


def test_tinv03_duplicate_rows_and_reasons_are_not_folded():
    text = _snapshot(
        [
            _reading(1, "field_a", needs_review=True, review_reasons=("low_confidence",) * 2),
            _reading(1, "field_a", needs_review=True, review_reasons=("low_confidence",)),
        ]
    )
    outcome = _build(text)
    assert isinstance(outcome, ConfirmationContext)
    assert outcome.evidence_rows == 2
    assert len(outcome.matched) == 3
    assert outcome.risk_categories == (RiskCategory.LOW_CONFIDENCE,)


def test_tinv04_returned_objects_are_frozen():
    outcome = _build(SNAPSHOT_CLEAN, input_digest=DIGEST_CLEAN)
    assert isinstance(outcome, ConfirmationContext)
    with pytest.raises(dataclasses.FrozenInstanceError):
        outcome.state = ContextState.RISK_PRESENT  # type: ignore[misc]
    fields = to_sync_request_fields(outcome)
    with pytest.raises(dataclasses.FrozenInstanceError):
        fields.confirmation_ref = "x"  # type: ignore[misc]


def test_tinv05_builder_row_counts_are_bounded_plain_ints():
    """真实构造路径的行数满足守卫契约：成功侧 `1<=evidence<=total`，不可用侧允许 0 但不得越界。

    守卫只拦手工构造，本测试证明生产代码自身的产出也落在同一区间内，
    且计数是普通 `int`（非 `bool`）——否则新守卫会把已通过的老路径变成假绿。
    """
    contexts = 0
    unavailables = 0
    for text in (SNAPSHOT_RISK, SNAPSHOT_CLEAN, SNAPSHOT_TWO_RECORDS, BASE_TEXT):
        for record_key in ("p:1", "p:2"):
            outcome = build_confirmation_context(
                subject=_subject(input_digest=_digest(text), record_key=record_key),
                input_snapshot=text,
                policy=POLICY,
            )
            assert isinstance(outcome.evidence_rows, int) and not isinstance(
                outcome.evidence_rows, bool
            )
            assert isinstance(outcome.snapshot_row_count, int) and not isinstance(
                outcome.snapshot_row_count, bool
            )
            assert 0 <= outcome.evidence_rows <= outcome.snapshot_row_count
            if isinstance(outcome, ConfirmationContext):
                assert outcome.evidence_rows >= 1
                contexts += 1
            else:
                unavailables += 1
                if UnavailableReason.RECORD_NOT_IN_SNAPSHOT in outcome.reasons:
                    assert outcome.evidence_rows == 0
    assert contexts and unavailables, "遍历应同时产出成功上下文与不可用结果"


# --------------------------------------------------------------------------- #
# 组 · 纯度（名字档 = 辅助；行为档 = 证明）                                      #
# --------------------------------------------------------------------------- #

_NAME_LAYER_FORBIDDEN = frozenset(
    {"sqlalchemy", "Session", "sessionmaker", "create_engine", "socket", "http", "requests"}
)


def _module_import_names(tree: ast.Module) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module.split(".")[0])
            found.update(alias.name for alias in node.names)
    return found


def _raise_io(*args, **kwargs):
    raise AssertionError(f"业务逻辑发起了 IO：{args[:1]!r}")


def _raise_uuid(*args, **kwargs):
    raise AssertionError("业务逻辑取了随机身份")


def test_tpure01_name_layer_has_no_io_or_clock_symbols():
    """名字档（辅助，不证明闭包无 IO）：本模块 AST 内没有 IO/网络/DB/时钟符号。"""
    tree = ast.parse(Path(wcc.__file__).read_text(encoding="utf-8"))
    names = _module_import_names(tree)
    assert names.isdisjoint(_NAME_LAYER_FORBIDDEN)
    assert "datetime" not in names and "time" not in names
    attribute_roots = {
        node.value.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
    }
    for forbidden in ("open", "datetime", "time", "socket", "requests", "sqlalchemy"):
        assert forbidden not in attribute_roots
    assert "Session" not in names and "create_engine" not in names


def test_tpure02_closure_is_not_stdlib_only():
    """G11 如实登记：导入闭包里有 `sqlalchemy`（本模块只 import，不使用它）。"""
    assert js.Session.__module__.startswith("sqlalchemy")
    assert "sqlalchemy" in sys.modules


def test_tpure03_build_makes_no_db_socket_or_file_calls(monkeypatch):
    """行为档（证明）：把闭包可见的 DB/文件/网络入口换成抛错实现，五类调用全部通过。"""
    for name in ("Session", "sessionmaker", "create_engine", "engine_from_config"):
        if hasattr(js, name):
            monkeypatch.setattr(js, name, _raise_io)
    import sqlalchemy

    monkeypatch.setattr(sqlalchemy, "create_engine", _raise_io)
    monkeypatch.setattr(sqlalchemy, "create_engine_from_connection", _raise_io, raising=False)
    monkeypatch.setattr(builtins, "open", _raise_io)
    monkeypatch.setattr(socket, "socket", _raise_io)

    for name in sorted(_OUTCOMES):
        outcome = _outcome(name)
        assert isinstance(outcome, ConfirmationContext | ContextUnavailable)


def test_tpure04_no_business_clock_or_random_id_calls(monkeypatch):
    """时钟区分：只把「归属到被测闭包」的时钟调用计为失败，框架/解释器自身计时放行。"""
    watched = {
        "src.application.wps_confirmation_context",
        "src.application.judgment_service",
        "src.application.judgment_snapshot_codec",
    }
    attributed: set[str] = set()
    framework = {"count": 0}

    def _wrap(original):
        def probe(*args, **kwargs):
            frame = sys._getframe(1)
            chain: set[str] = set()
            while frame is not None:
                module = frame.f_globals.get("__name__", "")
                if module in watched:
                    chain.add(module)
                frame = frame.f_back
            if chain:
                attributed.update(chain)
            else:
                framework["count"] += 1
            return original(*args, **kwargs)

        return probe

    for name in ("time", "monotonic", "perf_counter"):
        monkeypatch.setattr(time, name, _wrap(getattr(time, name)))

    class _NoClockDatetime:
        @staticmethod
        def now(*args, **kwargs):
            attributed.add("src.application.judgment_service.datetime")
            raise AssertionError("闭包内的 datetime 桩被调用")

        @staticmethod
        def today(*args, **kwargs):
            return _NoClockDatetime.now()

    monkeypatch.setattr(js, "datetime", _NoClockDatetime)
    monkeypatch.setattr(js, "uuid4", _raise_uuid)

    for name in sorted(_OUTCOMES):
        _outcome(name)
    assert attributed == set()
    assert framework["count"] >= 0  # 框架自身计时只记录归属，不据此判失败


# --------------------------------------------------------------------------- #
# 组 · 编码                                                                     #
# --------------------------------------------------------------------------- #


def test_tenc01_subject_digest_is_idempotent():
    subject = _subject()
    assert confirmation_subject_digest(subject) == confirmation_subject_digest(subject)
    assert re.fullmatch(r"[0-9a-f]{64}", confirmation_subject_digest(subject))


@pytest.mark.parametrize("segment", SUBJECT_SEGMENTS)
def test_tenc02_any_segment_change_changes_digest(segment):
    base = _subject()
    value = getattr(base, segment)
    changed_value = "c" * 64 if segment.endswith("digest") else f"{value}-x"
    changed = _subject(**{segment: changed_value})
    assert confirmation_subject_digest(base) != confirmation_subject_digest(changed)


def test_tenc03_lpf_is_prefix_free_for_category_lists():
    tag = b"wps-confirm-risk-categories-v1"
    joined = digest_hex(canonical(tag, [b"ab"]))
    split = digest_hex(canonical(tag, [b"a", b"b"]))
    empty = digest_hex(canonical(tag, []))
    trailing_empty = digest_hex(canonical(tag, [b"ab", b""]))
    assert len({joined, split, empty, trailing_empty}) == 4


def test_tenc04_payload_digest_is_binding_only():
    """换 `payload_digest` 而其它不变 ⇒ 主体摘要变、判定不变（模块只绑定，不复算它）。"""
    base = _subject(input_digest=DIGEST_CLEAN)
    changed = _subject(input_digest=DIGEST_CLEAN, payload_digest="c" * 64)
    assert confirmation_subject_digest(base) != confirmation_subject_digest(changed)
    for subject in (base, changed):
        outcome = build_confirmation_context(
            subject=subject, input_snapshot=SNAPSHOT_CLEAN, policy=POLICY
        )
        assert isinstance(outcome, ConfirmationContext)
        assert outcome.state is ContextState.CLEAN


#: §5 编码表的独立转录：逐段自己声明编码器，不复用 `wcc._SEGMENT_ENCODERS`（否则自证）。
_LOCAL_SEGMENT_ENCODERS: dict[str, Callable[[str], bytes]] = {
    "platform": wcc.normalize_identity_bytes,
    "principal_id": wcc.normalize_identity_bytes,
    "batch_id": wcc.normalize_identity_bytes,
    "file_ref": wcc.opaque_id_bytes,
    "sheet_id": wcc.opaque_id_bytes,
    "judgment_run_id": wcc.normalize_identity_bytes,
    "input_digest": wcc.opaque_id_bytes,
    "record_key": wcc.normalize_identity_bytes,
    "op_kind": wcc.normalize_identity_bytes,
    "operation_discriminator": wcc.normalize_identity_bytes,
    "mapping_version": wcc.normalize_identity_bytes,
    "payload_digest": wcc.opaque_id_bytes,
}


def test_tenc05_subject_digest_binds_domain_tag():
    subject = _subject()
    assert wcc.SUBJECT_DOMAIN_TAG == b"wps-confirm-subject-v1"
    assert tuple(_LOCAL_SEGMENT_ENCODERS) == SUBJECT_SEGMENTS
    assert confirmation_subject_digest(subject) == digest_hex(
        canonical(
            wcc.SUBJECT_DOMAIN_TAG,
            [_LOCAL_SEGMENT_ENCODERS[name](getattr(subject, name)) for name in SUBJECT_SEGMENTS],
        )
    )
