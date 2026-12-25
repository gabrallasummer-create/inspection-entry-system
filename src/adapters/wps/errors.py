"""M5-a 错误分类与错误码（范围 §5.4、§6、§9、§10.2）。

**本模块只有分类，没有处置。** 怎么处置由 §5.4「发送阶段 × 错误 × 处置表」决定，
落点在编排（阶段 2）。本单元**不发**任何真实请求，所以下列传输层码
（`RATE_LIMITED` / `SERVER_ERROR` / `BAD_REQUEST` …）只是**命名**，不在本单元产生。

硬约束（§9）：调用方拿到的**不得**是"成功/失败"布尔值；每个错误都要带
`code`，供编排按阶段决定"可重试 / 先对账 / 转人工"。
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 仅为标注；避免与 ports 形成运行时循环导入。
    pass


class ErrorCode(StrEnum):
    """错误码枚举。取值即对外报告里的 `last_error_code`。"""

    # ---- P0 前置校验（未认领、未发送，可直接重试） --------------------------
    MAPPING_MISSING = "MAPPING_MISSING"
    TARGET_IDENTITY_INCOMPLETE = "TARGET_IDENTITY_INCOMPLETE"
    IDENTITY_TYPE_ERROR = "IDENTITY_TYPE_ERROR"
    USAGE_ERROR = "USAGE_ERROR"
    WORKSHEET_NOT_FOUND = "WORKSHEET_NOT_FOUND"
    WORKSHEET_NAME_AMBIGUOUS = "WORKSHEET_NAME_AMBIGUOUS"
    BLOCKED_CANDIDATE_CHECK_UNAVAILABLE = "BLOCKED_CANDIDATE_CHECK_UNAVAILABLE"
    BLOCKED_DUPLICATE_CANDIDATE = "BLOCKED_DUPLICATE_CANDIDATE"
    BLOCKED_NOT_CONFIRMED = "BLOCKED_NOT_CONFIRMED"
    CAPABILITY_UNVERIFIED = "CAPABILITY_UNVERIFIED"
    AUTH_FAILED = "AUTH_FAILED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    # §10.2：附加诊断，不是状态本身，不得覆盖真实发送阶段状态。
    RUN_POINTER_CHANGED = "RUN_POINTER_CHANGED"

    # ---- P1 认领 / 状态机 ---------------------------------------------------
    PAYLOAD_CONFLICT = "PAYLOAD_CONFLICT"
    STALE_CLAIM_TOKEN = "STALE_CLAIM_TOKEN"
    CONFLICTED_IN_FLIGHT = "CONFLICTED_IN_FLIGHT"
    SENT_RESULT_UNKNOWN = "SENT_RESULT_UNKNOWN"
    UNRESOLVED = "UNRESOLVED"
    VERIFY_FAILED = "VERIFY_FAILED"
    REPLAY_REFUSED = "REPLAY_REFUSED"
    OPERATION_KEY_MISMATCH = "OPERATION_KEY_MISMATCH"
    # 返修新增（阶段 1 独立复核 P1-1）：状态机只允许 §5.2 的法定边。
    ILLEGAL_TRANSITION = "ILLEGAL_TRANSITION"
    FIELD_NOT_UPDATABLE = "FIELD_NOT_UPDATABLE"

    # ---- 摘要编码（§5.1.2） -------------------------------------------------
    DIGEST_FIELD_UNKNOWN = "DIGEST_FIELD_UNKNOWN"
    DIGEST_DOMAIN_UNKNOWN = "DIGEST_DOMAIN_UNKNOWN"
    DIGEST_FIELD_NONE = "DIGEST_FIELD_NONE"

    # ---- 载荷快照（返修新增，阶段 1 独立复核 P1-2 / P1-3） -------------------
    # 摘要由调用方提供却与快照/映射版本不自洽 ⇒ 拒绝，不得返回旧成功。
    DIGEST_SNAPSHOT_MISMATCH = "DIGEST_SNAPSHOT_MISMATCH"
    # 快照形状错误：非法 JSON / 非对象 / 键或值不是字符串。
    PAYLOAD_SNAPSHOT_INVALID = "PAYLOAD_SNAPSHOT_INVALID"
    # 快照里同一键出现多次：不得静默取最后一个值。
    PAYLOAD_SNAPSHOT_DUPLICATE_KEY = "PAYLOAD_SNAPSHOT_DUPLICATE_KEY"

    # ---- 传输层（仅命名；真实形态归 M5-b） ----------------------------------
    RATE_LIMITED = "RATE_LIMITED"
    SERVER_ERROR = "SERVER_ERROR"
    BAD_REQUEST = "BAD_REQUEST"


class WpsSyncError(Exception):
    """所有 M5-a 错误的基类。

    `code` 供编排按 §5.4 分派；`detail` 只写可对外披露的定位信息，
    **不得**写入 token 原文（§7 硬约束）。
    """

    def __init__(self, code: ErrorCode, detail: str = "") -> None:
        super().__init__(f"{code.value}: {detail}" if detail else code.value)
        self.code = code
        self.detail = detail


class WpsIdentityError(WpsSyncError):
    """四标识混用 / 目标身份不完整（§4.1、§4.3）。"""


class WpsUsageError(WpsSyncError):
    """调用方把一个标识当另一个用（§4.2：任何一步失败都不得猜测）。"""


class WpsCapabilityUnverified(WpsSyncError):
    """能力矩阵里标 ⚠️ 的格子被请求（§3.1、§3.2 第 3 条、§4.4）。

    `disposition` 是该能力缺失时**必须给出**的处置：按 §3.2 第 3 条与 §4.4，
    `UNVERIFIED` / 不支持一律 `UNRESOLVED`，**不得**退化为"按坐标覆盖"。
    """

    def __init__(self, code: ErrorCode, detail: str = "", disposition: str = "") -> None:
        super().__init__(code, detail)
        self.disposition = disposition


class WpsPayloadConflict(WpsSyncError):
    """同 `operation_key` 但 `payload_digest` 不同（§5.3）。"""


class WpsStaleClaimToken(WpsSyncError):
    """持过期 / 不匹配的 `claim_token` 提交状态更新（§5.7 第 4 条）。"""


class WpsDigestFieldUnknown(WpsSyncError):
    """字段清单与 `domain_tag` 版本不符（§5.1.2 规则 1：版本 bump，不静默并入）。"""


class WpsDigestDomainUnknown(WpsSyncError):
    """未登记的 `domain_tag`（不得按 v1 静默处理）。"""


class WpsDigestFieldNone(WpsSyncError):
    """字段值为 `None`（§5.1.2 规则 6：`None` 与空串必须区分）。"""


class WpsPayloadInvalid(WpsSyncError):
    """载荷快照的形状不合法（阶段 1 独立复核 P1-3，返修新增）。

    覆盖四类形态，统一这一类"可定位的载荷错误"，不再混用摘要字段错误，
    **更不许**用 `str()` 兜底造出一个"看起来能返回"的结果：
    `{"x":true}` 不是 `{"x":"True"}`，重复键也不是"取最后一个就行"。
    """


# ============================================================================
# 以下为**阶段 2 限定解冻**追加的内容（2026-10-09）
# 裁定依据：《M5-a 阶段2-接口缺口与限定解冻请求》方案 B：
#   "errors.py 追加异常类，mock_adapter.py 里的定义移除，生产编排的 import 改指 errors.py"。
# 追加范围：**两个新类**。`ErrorCode` 与既有异常类的成员、签名、字节**均未改动**。
# ============================================================================


class TransportCode(StrEnum):
    """传输层故障码（阶段 2 限定解冻追加）。

    为什么另立一份而不并进 `ErrorCode`：`ErrorCode` 里那几个传输层码
    （`RATE_LIMITED` / `SERVER_ERROR` / `BAD_REQUEST`）按本文件 docstring 的声明是
    **仅命名、不在本单元产生**；下面这三个却是**会真的被抛出**的，且每一个都必须
    伴随 `possibly_delivered` 判据（§5.4）。把它们并进 `ErrorCode` 等于**改既有成员**，
    超出本次解冻的授权范围，故不并、另立。
    """

    TIMEOUT = "TIMEOUT"
    SERVER_ERROR = "SERVER_ERROR"
    CONNECTION_REFUSED = "CONNECTION_REFUSED"


class WpsTransportError(WpsSyncError):
    """传输层故障（阶段 2 限定解冻追加）。

    `possibly_delivered` 是 §5.4 分派的**唯一**依据：`True` ⇒ 必须先对账；
    `False` ⇒ 有明确证据未送达。`evidence` 记下"凭什么这么判"，写进报告供人工复核
    —— **没有证据的 `False` 不接受**。

    关于 `code`：基类 `WpsSyncError.code` 的类型是 `ErrorCode`，本类**不覆写**它，
    一律落 `SERVER_ERROR`（§5.4 把这三种形态归在同一格）；细分码另挂在
    `transport_code` 上 —— 这样既保住了细分的**可定位性**，又做到了
    **既有成员一个字节都没改**。对外本类仍是一个 `WpsSyncError`，
    能被 `except WpsSyncError` 兜住。
    """

    def __init__(
        self,
        transport_code: TransportCode,
        *,
        possibly_delivered: bool,
        evidence: str,
    ) -> None:
        super().__init__(ErrorCode.SERVER_ERROR, evidence)
        self.transport_code = transport_code
        self.possibly_delivered = possibly_delivered
        self.evidence = evidence
