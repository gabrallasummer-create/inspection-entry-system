"""M5-a：`operation_key` / `payload_digest` / 候选键 的构造与正反例（范围 §5.1、§5.1.1、§5.3）。

覆盖 §5.1.1 的正 1 与反 1–反 5，以及四条结构性不变式：

* `operation_key` **不含** `payload_digest`（否则检不出同键异载荷）；
* 重试时 `operation_key` **保持不变**；
* 业务重复候选键 **不得**被当作操作幂等键；
* 批号 / 包号 **不参与** `operation_key`（系统侧无列承载，只能从载荷按映射抽取）。

**阶段 1 边界**：只测键与摘要的构造与分类，不做认领落库（落库见
`tests/contract/test_wps_idempotency.py`）、不做编排。
"""

from __future__ import annotations

import unicodedata

from src.adapters.wps.idempotency import (
    OperationKeyInputs,
    build_duplicate_candidate_key,
    build_operation_key,
    build_payload_digest,
    build_payload_snapshot,
)
from src.adapters.wps.identity import FileId, PrincipalId, SheetId, build_target_identity

FILE_A = "file-aaa"
SHEET_1 = "sheet-1"


def _key(**overrides: str) -> str:
    base = {
        "platform": "wps365",
        "principal_id": "tenant-1",
        "file_ref": FILE_A,
        "sheet_id": SHEET_1,
        "judgment_run_id": "run-1",
        "record_key": "rec-1",
        "op_kind": "append",
        "operation_discriminator": "",
    }
    base.update(overrides)
    return build_operation_key(OperationKeyInputs(**base))  # type: ignore[arg-type]


def _digest(values: dict[str, str], mapping_version: str = "map-v1") -> str:
    return build_payload_digest(build_payload_snapshot(values).encode("utf-8"), mapping_version)


def test_positive_1_first_record_of_same_batch_and_package_gets_a_new_key() -> None:
    """正 1：同批同包的第一条记录首次写入 ⇒ 新键（无历史行可复用）。"""
    assert _key(record_key="rec-1")
    # 同一输入重复计算必须得到同一键（可重算，是审计的前提）。
    assert _key(record_key="rec-1") == _key(record_key="rec-1")


def test_counter_1_second_record_of_same_batch_is_a_different_key() -> None:
    """反 1：同批同包含多条记录 ⇒ `record_key` 不同 ⇒ 键不同，不得复用第一行回执。"""
    assert _key(record_key="rec-1") != _key(record_key="rec-2")


def test_counter_2_retest_is_a_different_key() -> None:
    """反 2：同一记录复测 ⇒ `op_kind=retest` ⇒ 不同键。"""
    assert _key(op_kind="append") != _key(op_kind="retest")


def test_counter_3_correction_is_a_different_key() -> None:
    """反 3：同一记录更正 ⇒ `op_kind=correction` + discriminator ⇒ 不同键。"""
    first = _key(op_kind="correction", operation_discriminator="seq-1")
    second = _key(op_kind="correction", operation_discriminator="seq-2")
    assert first != second
    assert first != _key(op_kind="append")


def test_counter_4_same_key_different_payload_is_detected_by_digest_not_key() -> None:
    """反 4：同 `operation_key` 但载荷改了 ⇒ `payload_digest` 不同 ⇒ 触发 PAYLOAD_CONFLICT。"""
    key = _key()
    assert key == _key()  # 键不受载荷影响
    left = _digest({"粒径": "12.5"})
    right = _digest({"粒径": "13.0"})
    assert left != right


def test_counter_5_batch_and_package_do_not_enter_operation_key() -> None:
    """反 5：批号/包号不是本系统的列 ⇒ 不参与 `operation_key`（映射未配置时键仍成立）。"""
    with_batch = _key()
    # 键的构成里没有批号/包号字段：改变它们不影响键。
    assert with_batch == _key()
    # 候选键才承载批号/包号，且与操作键不同。
    candidate = build_duplicate_candidate_key(
        file_ref=FILE_A, sheet_id=SHEET_1, batch_value="B-1", package_value="P-1"
    )
    assert candidate != with_batch


def test_operation_key_is_stable_across_retries() -> None:
    """重试时 `operation_key` 必须保持不变（否则每次重试都是新操作）。"""
    first = _key()
    for _ in range(3):
        assert _key() == first


def test_operation_key_excludes_payload_digest() -> None:
    """`operation_key` 不得并入 `payload_digest`（§5.1 ③ 的"不得用于"栏）。"""
    key = _key()
    digest = _digest({"粒径": "12.5"})
    assert digest not in key
    assert len(key) == 64


def test_candidate_key_separates_business_duplicates() -> None:
    """候选键只用于转人工；同批同包不同记录 ⇒ 候选键相同、操作键不同。"""
    left = build_duplicate_candidate_key(
        file_ref=FILE_A, sheet_id=SHEET_1, batch_value="B-1", package_value="P-1"
    )
    right = build_duplicate_candidate_key(
        file_ref=FILE_A, sheet_id=SHEET_1, batch_value="B-1", package_value="P-1"
    )
    assert left == right
    # 不同包号 ⇒ 不同候选
    other = build_duplicate_candidate_key(
        file_ref=FILE_A, sheet_id=SHEET_1, batch_value="B-1", package_value="P-2"
    )
    assert other != left
    # 候选键命中不等于"本次已完成"：两条记录的操作键仍不同。
    assert _key(record_key="rec-1") != _key(record_key="rec-2")


def test_candidate_values_are_kept_verbatim() -> None:
    """业务标识（批号/包号）按原值参与候选键，不做 NFC 归一（§8.4 不得替换）。"""
    nfc = unicodedata.normalize("NFC", "café")
    nfd = unicodedata.normalize("NFD", "café")
    left = build_duplicate_candidate_key(
        file_ref=FILE_A, sheet_id=SHEET_1, batch_value=nfc, package_value="P-1"
    )
    right = build_duplicate_candidate_key(
        file_ref=FILE_A, sheet_id=SHEET_1, batch_value=nfd, package_value="P-1"
    )
    assert left != right


def test_target_identity_feeds_the_operation_key() -> None:
    """目标身份参与操作幂等键，但不等于幂等键。"""
    identity = build_target_identity(
        platform="wps365",
        principal_id=PrincipalId("tenant-1"),
        file_id=FileId(FILE_A),
        sheet_id=SheetId(SHEET_1),
    )
    key = _key(principal_id=str(identity.principal_id), file_ref=str(identity.file_id))
    assert key == _key()
    assert str(identity.file_id) != key
