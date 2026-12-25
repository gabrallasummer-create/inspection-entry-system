"""M5-a 幂等身份与规范化编码（范围 §5.1、§5.1.2、§8.2）。

**全仓只有这一份编码定义**（X5 / D-17）：

    LPF(x)                  = str(len(x)).encode("ascii") + b":" + x
    canonical(tag, fields)  = LPF(tag) + b"".join(LPF(f) for f in fields)
    digest(tag, fields)     = sha256(canonical(tag, fields))

`operation_key` 与 `payload_digest` **共用**它，区别只在 `domain_tag` 与字段清单。
实现**不得**再写第二套（"裸前缀 + 拼接"已被删除）。

**归一 vs 保真（X4 / D-17）—— 这是本模块最容易做错的地方**：

* 归一**只用于算摘要**，**不得**悄悄改变待写值；
* 内部身份字段 ✅ 归一（同语义不同编码形式应落到同一操作身份）；
* **外部 opaque ID** ❌ 不归一（要原样填进请求路径与回读查询）；
* **实际待写单元格值** ❌ 不归一（发送内容必须等于快照内容，
  不得把两份实际写了不同内容的载荷算成同一份）。
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from src.adapters.wps.errors import (
    ErrorCode,
    WpsDigestDomainUnknown,
    WpsDigestFieldNone,
    WpsDigestFieldUnknown,
    WpsPayloadConflict,
    WpsPayloadInvalid,
)

# domain_tag 内含 kind 与版本；字段清单/顺序变更 ⇒ 版本号 bump（规则 1）。
OP_KEY_DOMAIN_TAG = b"wps-sync-op-v1"
PAYLOAD_DOMAIN_TAG = b"wps-sync-payload-v1"
CANDIDATE_DOMAIN_TAG = b"wps-sync-candidate-v1"

# 每个 domain_tag 的**固定字段清单与固定顺序**（版本号的一部分）。
DOMAIN_FIELD_SPECS: dict[bytes, tuple[str, ...]] = {
    OP_KEY_DOMAIN_TAG: (
        "platform",
        "principal_id",
        "file_ref",
        "sheet_id",
        "judgment_run_id",
        "record_key",
        "op_kind",
        "operation_discriminator",
    ),
    PAYLOAD_DOMAIN_TAG: ("payload_bytes", "mapping_version_bytes"),
    CANDIDATE_DOMAIN_TAG: ("file_ref", "sheet_id", "batch_value", "package_value"),
}


def lpf(value: bytes) -> bytes:
    """长度前缀字段（LPF）。分隔符注入、空串、字段边界错位全部因此可区分。"""
    return str(len(value)).encode("ascii") + b":" + value


def canonical(tag: bytes, fields: Sequence[bytes]) -> bytes:
    """**唯一权威**的规范化编码：`LPF(tag) ‖ LPF(field_1) ‖ … ‖ LPF(field_n)`。"""
    return lpf(tag) + b"".join(lpf(field) for field in fields)


def digest_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_named(tag: bytes, fields: Mapping[str, bytes]) -> bytes:
    """按 `DOMAIN_FIELD_SPECS` 校验字段清单与顺序后调用 `canonical`。

    字段增减 / 改名 / 改序与未登记的 `domain_tag` 一律**报错**，不静默并入（规则 1）。
    """
    spec = DOMAIN_FIELD_SPECS.get(tag)
    if spec is None:
        raise WpsDigestDomainUnknown(
            ErrorCode.DIGEST_DOMAIN_UNKNOWN, f"未登记的 domain tag：{tag!r}（字段变更须 bump 版本）"
        )
    for name, value in fields.items():
        if value is None:
            # 规则 6：None 在该字段上非法，不得与空串/缺失同义。
            raise WpsDigestFieldNone(ErrorCode.DIGEST_FIELD_NONE, f"字段 {name!r} 为 None")
    missing = [name for name in spec if name not in fields]
    unknown = [name for name in fields if name not in spec]
    if missing or unknown:
        raise WpsDigestFieldUnknown(
            ErrorCode.DIGEST_FIELD_UNKNOWN, f"missing={missing} unknown={unknown}"
        )
    return canonical(tag, [fields[name] for name in spec])


def digest_named(tag: bytes, fields: Mapping[str, bytes]) -> str:
    return digest_hex(canonical_named(tag, fields))


def normalize_identity_bytes(value: str) -> bytes:
    """内部身份字段：NFC 归一后 UTF-8（规则 3 第 1 行）。"""
    if value is None:
        raise WpsDigestFieldNone(ErrorCode.DIGEST_FIELD_NONE, "身份字段为 None")
    return unicodedata.normalize("NFC", value).encode("utf-8")


def opaque_id_bytes(value: str) -> bytes:
    """**外部 opaque ID**：原样 UTF-8，**不归一**。

    这些串要原样填进请求路径与回读查询；归一可能改变字节形态，
    导致摘要与实际请求不一致（规则 3 第 2 行）。
    """
    if value is None:
        raise WpsDigestFieldNone(ErrorCode.DIGEST_FIELD_NONE, "opaque ID 为 None")
    return value.encode("utf-8")


def payload_value_bytes(value: str) -> bytes:
    """**实际待写单元格值**：原值保真，不做 NFC（规则 3 第 3 行）。"""
    if value is None:
        raise WpsDigestFieldNone(ErrorCode.DIGEST_FIELD_NONE, "待写单元格值为 None")
    return value.encode("utf-8")


def canonical_json(value: Any) -> str:
    """确定性 JSON（规则 5）。`allow_nan=False` 防止 NaN/Infinity 产出非标准字面量。"""
    return json.dumps(
        value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False
    )


def build_payload_snapshot(values: Mapping[str, str]) -> str:
    """不可变载荷快照。待写单元格值**原样**进入，不做归一、不做脱敏替换（§8.4）。

    构造侧与解析侧共用**同一套**严格校验（P1-3）：键与值都必须是 `str`。
    以前解析侧用 `{str(k): str(v)}` 兜底，会把 `true` 变成 `"True"`、
    把重复键静默取最后一个值 —— 与"不可变载荷、原值保真"直接冲突。
    """
    for key, value in values.items():
        if not isinstance(key, str):
            raise WpsPayloadInvalid(
                ErrorCode.PAYLOAD_SNAPSHOT_INVALID, f"快照键不是字符串：{key!r}"
            )
        if not isinstance(value, str):
            raise WpsPayloadInvalid(
                ErrorCode.PAYLOAD_SNAPSHOT_INVALID,
                f"快照键 {key!r} 的值不是字符串：{type(value).__name__}；不得用 str() 兜底",
            )
    return canonical_json(dict(values))


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """JSON 对象钩子：同一键出现两次 ⇒ 直接拒，不留"取最后一个"的静默路径。"""
    seen: set[str] = set()
    for key, _ in pairs:
        if key in seen:
            raise WpsPayloadInvalid(
                ErrorCode.PAYLOAD_SNAPSHOT_DUPLICATE_KEY,
                f"快照出现重复键 {key!r}：两份候选值无法判定谁生效",
            )
        seen.add(key)
    return dict(pairs)


def parse_payload_snapshot(snapshot: str) -> dict[str, str]:
    """严格解析载荷快照：**对象 + 字符串键 + 字符串值**，重复键拒绝。

    四类失败形态统一抛 `WpsPayloadInvalid`（带可定位 `code`）：
    非法 JSON / 非对象 / 值不是字符串 / 重复键。
    **不返回猜出来的内容** —— "尽力恢复"会把错误类型制造成看似合法的值。

    **为什么不校验"键不是字符串"**：`json.loads` 对 JSON 对象给出的键**必然**是 `str`
    （这是 `json` 的契约），所以解析侧的这条分支对任何入参都不可达。
    本轮覆盖率正是因此出现 1 条缺口（99% 而非 100%）——与其留一条永不为真的判断，
    不如把它放在**真正可能出错**的一侧：构造侧 `build_payload_snapshot`
    会同时校验键与值的类型，且该分支有 `test_p1_3_build_snapshot_rejects_non_string_members` 覆盖。
    """
    try:
        loaded: object = json.loads(snapshot, object_pairs_hook=_reject_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise WpsPayloadInvalid(
            ErrorCode.PAYLOAD_SNAPSHOT_INVALID, f"快照不是合法 JSON：{exc}"
        ) from exc
    if not isinstance(loaded, dict):
        raise WpsPayloadInvalid(
            ErrorCode.PAYLOAD_SNAPSHOT_INVALID, f"快照顶层不是对象：{type(loaded).__name__}"
        )
    restored: dict[str, str] = {}
    for key, value in loaded.items():
        if not isinstance(value, str):
            raise WpsPayloadInvalid(
                ErrorCode.PAYLOAD_SNAPSHOT_INVALID,
                f"快照键 {key!r} 的值不是字符串：{type(value).__name__}；不得用 str() 兜底",
            )
        restored[key] = value
    return restored


def restore_written_values(snapshot: str) -> dict[str, str]:
    """从快照恢复待写值，供重放使用（I2 保真：与发送值逐字节相等）。"""
    return parse_payload_snapshot(snapshot)


def expected_payload_digest(payload_snapshot: str, mapping_version: str) -> str:
    """按**权威编码**复算 `payload_digest`（P1-2：不再信任调用方给的摘要）。

    两步，顺序不能换：
    ① 先用 `parse_payload_snapshot` 验形状（与 P1-3 共用一套口径）；
    ② 再对**快照原始字节**取摘要。

    为什么是原始字节而不是"解析后重新序列化一遍"：
    `canonical_json` 用 `ensure_ascii=True`，`"粒径"` 会被转成 `\\u7c92\\u5f84`，
    重新序列化的字节与入库快照不同 ⇒ 摘要对不上 ⇒ 合法重复提交会被误判成冲突。
    """
    parse_payload_snapshot(payload_snapshot)
    return build_payload_digest(payload_snapshot.encode("utf-8"), mapping_version)


def assert_payload_digest_matches(
    *, payload_snapshot: str, mapping_version: str, payload_digest: str
) -> None:
    """`payload_digest` 必须由本模块的权威编码从这两个输入复算得来。

    不自洽 ⇒ `WpsPayloadConflict(DIGEST_SNAPSHOT_MISMATCH)`：
    **不新增认领、不返回旧成功、不给发送许可**（P1-2 的三条红线）。
    """
    expected = expected_payload_digest(payload_snapshot, mapping_version)
    if expected == payload_digest:
        return
    raise WpsPayloadConflict(
        ErrorCode.DIGEST_SNAPSHOT_MISMATCH,
        f"payload_digest 与快照/映射版本不自洽：期望 {expected[:16]}… 实得 {payload_digest[:16]}…",
    )


def build_payload_digest(payload_bytes: bytes, mapping_version: str) -> str:
    """`payload_digest`（I1）。两段各自带长度前缀，不得裸拼接（规则 7）。"""
    return digest_named(
        PAYLOAD_DOMAIN_TAG,
        {
            "payload_bytes": payload_bytes,
            "mapping_version_bytes": normalize_identity_bytes(mapping_version),
        },
    )


@dataclass(frozen=True)
class OperationKeyInputs:
    """`operation_key` 的八个构成字段（§5.1 ③）。

    **不含** `payload_digest`（否则检不出同键异载荷），**不含**批号/包号
    （系统侧无列承载，且映射未核实）。复测/更正靠 `op_kind` +
    `operation_discriminator` 区分。
    """

    platform: str
    principal_id: str
    file_ref: str
    sheet_id: str
    judgment_run_id: str
    record_key: str
    op_kind: str
    operation_discriminator: str


def build_operation_key(inputs: OperationKeyInputs) -> str:
    """某一明确同步操作的稳定身份；重试时**保持不变**。"""
    return digest_named(
        OP_KEY_DOMAIN_TAG,
        {
            "platform": normalize_identity_bytes(inputs.platform),
            "principal_id": normalize_identity_bytes(inputs.principal_id),
            # 外部 opaque ID：不归一。
            "file_ref": opaque_id_bytes(inputs.file_ref),
            "sheet_id": opaque_id_bytes(inputs.sheet_id),
            "judgment_run_id": normalize_identity_bytes(inputs.judgment_run_id),
            "record_key": normalize_identity_bytes(inputs.record_key),
            "op_kind": normalize_identity_bytes(inputs.op_kind),
            "operation_discriminator": normalize_identity_bytes(inputs.operation_discriminator),
        },
    )


def build_duplicate_candidate_key(
    *, file_ref: str, sheet_id: str, batch_value: str, package_value: str
) -> str:
    """业务重复候选键（§5.1 ②）。

    **只用于转人工**，`不得`据此得出"本次已完成"、`不得`作为操作幂等键。
    批号/包号是**业务载荷中的值**，按原值参与（§8.4：业务标识不得替换）。
    """
    return digest_named(
        CANDIDATE_DOMAIN_TAG,
        {
            "file_ref": opaque_id_bytes(file_ref),
            "sheet_id": opaque_id_bytes(sheet_id),
            "batch_value": payload_value_bytes(batch_value),
            "package_value": payload_value_bytes(package_value),
        },
    )
