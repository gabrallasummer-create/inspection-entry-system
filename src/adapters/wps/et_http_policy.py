"""S2-a1 · et 传输边界的纯函数 / 值策略（离线，无客户端 / 网络 / 签名 / token / DB）。

本件只承载「构造真实 Transport（S2-a2）之前」的策略校验：

* HTTPS 精确 host / 显式端口 / 禁 userinfo·query·fragment；
* 请求只允许 GET 两种 S1 读取路径（OAuth `/oauth2/**` 退 b）；
* 禁协议相对 / 绝对 URL / 反斜线 / 点段 / 编码逃逸；不用宽松 `startswith`；
* opaque 标识安全单段保真，危险编码别名拒绝且不双重解码；
* timeout 四项（connect / read / write / pool）限 int / float 且 finite>0，
  禁 bool / NaN / Inf / 零 / 负 / 缺失；
* redirect 不跟随为策略，不宣称实际客户端已测；
* 签名三态 fail-closed：未给定报错、开无能力拒绝、关须显式、未知拒绝。

host 必须显式注入，无内建默认真实 host（与 S2-c 配置装配分离）。
所有策略显式注入；本件不产生任何网络请求、不构造 httpx 客户端、不计算签名。

对应 `docs/reports/M5-b-3-WPS365只读接入-S2最小实施申请.md` §2.1 的 a1-1 ~ a1-7。
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

__all__ = (
    "WpsHttpPolicyError",
    "BaseTarget",
    "validate_base_target",
    "assert_s1_read_request",
    "TimeoutPolicy",
    "build_timeout_policy",
    "RedirectPolicy",
    "REDIRECT_NO_FOLLOW",
    "build_redirect_policy",
    "would_follow_redirect",
    "SignatureState",
    "SignaturePolicy",
    "build_signature_policy",
)


class WpsHttpPolicyError(ValueError):
    """策略校验失败（构造前拦截，不是运行期网络错误）。"""


# --------------------------------------------------------------------------- a1-2 / a1-3


@dataclass(frozen=True)
class BaseTarget:
    """经校验的规范 base target：scheme 恒为 https，host 精确等于白名单命中项。"""

    scheme: str
    host: str
    port: int | None
    raw: str


def validate_base_target(
    base_url: str,
    host_whitelist: frozenset[str],
    allowed_ports: object,
) -> BaseTarget:
    """校验 base URL 的 scheme / host / 端口 / userinfo / query / fragment。

    * host **必须显式注入**（白名单），无内建默认真实 host；
    * **未命中白名单 ⇒ 失败**（命中仅通过 host 检查，不绕过其它校验）；
    * 仅允许显式 `https`；协议相对（scheme 空）或 `http` 一律拒绝（无「内网可降级」）；
    * 禁 userinfo / query / fragment；base 不应携带子路径；
    * **端口策略必须显式注入**（`allowed_ports`）：解析端口（缺省 443）必须落在集合内，
      缺失不默认、禁 bool、须为端口集合（set/frozenset[int]）；host 命中不绕过 port。

    `host_whitelist` 命中只过 host 一关，scheme / 端口 / userinfo 等仍须各自独立通过。
    """
    # a1-2：端口策略显式注入纪律（缺失不默认、禁 bool、须为端口集合）。
    if allowed_ports is None:
        raise WpsHttpPolicyError("allowed_ports 必须显式注入，缺失不默认（显式定义允许的端口集合）")
    if isinstance(allowed_ports, bool):
        raise WpsHttpPolicyError("allowed_ports 不能为 bool")
    if not isinstance(allowed_ports, (set, frozenset)):
        raise WpsHttpPolicyError("allowed_ports 必须是端口集合（set/frozenset[int]）")
    if not base_url:
        raise WpsHttpPolicyError("base_url 为空：host 必须显式注入，无内建默认真实 host")
    if "\\" in base_url:
        raise WpsHttpPolicyError("base_url 含反斜线（禁止）")
    parts = urlsplit(base_url)
    if parts.scheme != "https":
        # 协议相对（scheme 空）或 http 或其它 scheme ⇒ 一律拒绝。
        raise WpsHttpPolicyError(
            f"仅允许显式 https，实际 scheme={parts.scheme!r}（协议相对 / 非 https 一律拒绝）"
        )
    if "@" in (parts.netloc or ""):
        raise WpsHttpPolicyError("base_url 含 userinfo（禁止）")
    if parts.query or parts.fragment:
        raise WpsHttpPolicyError("base_url 含 query / fragment（禁止）")
    host = parts.hostname
    if not host:
        raise WpsHttpPolicyError("host 为空：host 必须显式注入")
    if host not in host_whitelist:
        # a1-2：未命中 ⇒ 构造即失败。
        raise WpsHttpPolicyError(f"host {host!r} 不在注入的白名单内")
    try:
        port = parts.port
    except ValueError:
        # urlsplit 在端口越界时直接抛 ValueError；归一为策略错误。
        raise WpsHttpPolicyError("端口越界（解析失败）") from None
    if port is not None and not (1 <= port <= 65535):
        raise WpsHttpPolicyError(f"端口越界：{port}")
    # 显式端口策略：解析端口（缺省 443）必须落在 allowed_ports 内；host 命中不绕过 port。
    resolved = port if port is not None else 443
    if resolved not in allowed_ports:
        raise WpsHttpPolicyError(f"端口 {resolved} 不在显式允许的端口集合内")
    if parts.path not in ("", "/"):
        raise WpsHttpPolicyError(f"base_url 不应携带子路径：{parts.path!r}")
    raw = urlunsplit(("https", parts.netloc, "", "", ""))
    return BaseTarget(scheme="https", host=host, port=port, raw=raw)


# --------------------------------------------------------------------------- a1-4


# opaque 标识段中禁止出现的字符（路径逃逸 / 双重解码隐患）。
_FORBIDDEN_IN_ID = ("/", "\\", "%", "?", "#", "@", ":")


def _require_safe_id_segment(segment: str) -> None:
    # 拒绝控制字符与空白：URL 解析可能静默清理改变 opaque 身份；保真不静默 strip。
    for ch in segment:
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise WpsHttpPolicyError(
                f"opaque 标识含控制字符/空白（禁止，须安全单段保真）：{segment!r}"
            )
    for ch in _FORBIDDEN_IN_ID:
        if ch in segment:
            raise WpsHttpPolicyError(
                f"opaque 标识含非法字符 {ch!r}（须安全单段保真，禁用宽松 startswith）"
            )


def _is_s1_read_shape(segments: list[str]) -> bool:
    """仅两种 S1 读取路径形状；OAuth 等不在 a1 范围（退 b）。"""
    list_shape = (
        len(segments) == 4 and segments[0:2] == ["v7", "sheets"] and segments[3] == "worksheets"
    )
    range_shape = (
        len(segments) == 6
        and segments[0:2] == ["v7", "sheets"]
        and segments[3] == "worksheets"
        and segments[5] == "range_data"
    )
    return list_shape or range_shape


def assert_s1_read_request(method: str, path: str) -> None:
    """校验一次请求是否为允许的 S1 读取请求（纯校验，不出网）。

    * method 必须严格等于 ``"GET"``（不降级、不隐式转换）；
    * 路径必须是相对路径：禁协议相对 / 绝对 URL / 反斜线 / 点段 / 编码点段（%2e）/
      query·fragment；
    * 仅放行两种 S1 读取路径（OAuth 退 b）；按**精确段形状**判定，不用宽松 ``startswith``；
    * 每个 opaque 标识须为安全单路径段。
    """
    if method != "GET":
        raise WpsHttpPolicyError(f"仅允许 GET，实际 {method!r}（不降级、不隐式转换）")
    if "://" in path:
        raise WpsHttpPolicyError("绝对 URL（禁止）")
    if not path.startswith("/"):
        raise WpsHttpPolicyError("请求路径必须是相对路径（以 / 开头）")
    if path.startswith("//"):
        raise WpsHttpPolicyError("协议相对（// 开头）禁止")
    if "\\" in path:
        raise WpsHttpPolicyError("反斜线（禁止）")
    if "%2e" in path.lower():
        raise WpsHttpPolicyError("编码点段 %2e（禁止）")
    if "?" in path or "#" in path:
        raise WpsHttpPolicyError("query / fragment（禁止）")
    segments = path.split("/")
    body = segments[1:]
    if any(seg == "" for seg in body):
        raise WpsHttpPolicyError("双斜线 / 空段（禁止）")
    if any(seg in (".", "..") for seg in body):
        raise WpsHttpPolicyError("点段 . 或 ..（禁止）")
    if not _is_s1_read_shape(body):
        raise WpsHttpPolicyError("非 S1 读取路径（OAuth 等退 b，a1 不放行）")
    # opaque 标识（file_id / worksheet_id）各自须安全单段保真（仅对合法形状校验）。
    if len(body) == 4:
        _require_safe_id_segment(body[2])
    elif len(body) == 6:
        _require_safe_id_segment(body[2])
        _require_safe_id_segment(body[4])


# --------------------------------------------------------------------------- a1-5


@dataclass(frozen=True)
class TimeoutPolicy:
    """四个独立超时的策略值；全部 finite>0。"""

    connect: float
    read: float
    write: float
    pool: float


def _require_finite_positive(name: str, value: object) -> float:
    # bool 是 int 的子类，必须先排除，否则 `True` 会被当成 1。
    if isinstance(value, bool):
        raise WpsHttpPolicyError(f"timeout.{name} 不能为 bool（{value!r}）")
    if not isinstance(value, (int, float)):
        raise WpsHttpPolicyError(f"timeout.{name} 必须是 int / float，实际 {type(value).__name__}")
    number = float(value)
    if not math.isfinite(number):
        raise WpsHttpPolicyError(f"timeout.{name} 必须是有限值，实际 {value!r}（NaN / Inf 禁止）")
    if number <= 0:
        raise WpsHttpPolicyError(f"timeout.{name} 必须 > 0，实际 {value!r}（零 / 负禁止）")
    return number


def build_timeout_policy(
    connect: object,
    read: object,
    write: object,
    pool: object,
) -> TimeoutPolicy:
    """构造 timeout 策略：四项各自限 int/float 且 finite>0，禁 bool/NaN/Inf/零/负/缺失。

    不设默认、不静默取 0。
    """
    return TimeoutPolicy(
        connect=_require_finite_positive("connect", connect),
        read=_require_finite_positive("read", read),
        write=_require_finite_positive("write", write),
        pool=_require_finite_positive("pool", pool),
    )


# --------------------------------------------------------------------------- a1-6


@dataclass(frozen=True)
class RedirectPolicy:
    """跳转策略值。**策略值恒为不跟随**（防 Bearer 被重定向带到第三方主机）。

    `follow` 只允许 False；任何 True / 非 bool 在构造 factory 与消费处均被拒绝。
    """

    follow: bool = False


REDIRECT_NO_FOLLOW = RedirectPolicy(follow=False)


def build_redirect_policy(follow: object) -> RedirectPolicy:
    """构造跳转策略（恒不跟随）。

    构造处拒绝非 bool / 非 False：防直接对象构造旁路把 Bearer 带到第三方主机。
    """
    if not isinstance(follow, bool):
        raise WpsHttpPolicyError(f"redirect.follow 必须是 bool，实际 {type(follow).__name__}")
    if follow is not False:
        raise WpsHttpPolicyError("redirect 策略恒为不跟随：follow 必须为 False")
    return RedirectPolicy(follow=False)


def would_follow_redirect(policy: RedirectPolicy, status_code: int) -> bool:
    """纯函数：给定策略与响应状态码，是否跟随跳转。

    a1 的 `REDIRECT_NO_FOLLOW` 对任何状态码都返回 False（不宣称实际客户端已测）。
    消费处也防御：合法 policy 必为 follow=False；直接构造旁路在此被拒。
    """
    if policy.follow is not False:
        raise WpsHttpPolicyError("非法 redirect 策略（follow 必须为 False），拒绝跟随")
    return False


# --------------------------------------------------------------------------- a1-7


class SignatureState(enum.Enum):
    """签名开关三态。"""

    ON = "on"
    OFF = "off"
    NOT_GIVEN = "not_given"


@dataclass(frozen=True)
class SignaturePolicy:
    state: SignatureState
    has_signer_capability: bool


def build_signature_policy(
    state: object,
    has_signer_capability: object,
) -> SignaturePolicy:
    """构造签名策略（fail-closed）。

    * 非 `SignatureState` 枚举（原始字符串 / None / 未知）⇒ 拒绝；
    * `NOT_GIVEN` ⇒ 报错（不设默认）；
    * `has_signer_capability` 须严格 `bool`（True 唯一可用），不冒充 bool；
    * `ON` 但无签名器能力（即非 True）⇒ 拒绝（a1 只校验，不产生签名）；
    * `OFF` 须显式给出 ⇒ 通过。
    """
    if not isinstance(state, SignatureState):
        raise WpsHttpPolicyError(
            f"签名开关必须是 SignatureState 枚举，实际 {type(state).__name__}（未知状态一律拒绝）"
        )
    if state is SignatureState.NOT_GIVEN:
        raise WpsHttpPolicyError("签名开关未给定 ⇒ 报错（不设默认）")
    if not isinstance(has_signer_capability, bool):
        raise WpsHttpPolicyError(
            f"签名能力必须是严格 bool（True 唯一可用），实际 {type(has_signer_capability).__name__}"
        )
    if state is SignatureState.ON and not has_signer_capability:
        raise WpsHttpPolicyError("签名已开但无签名器能力 ⇒ 拒绝（a1 不产生签名）")
    return SignaturePolicy(state=state, has_signer_capability=has_signer_capability)
