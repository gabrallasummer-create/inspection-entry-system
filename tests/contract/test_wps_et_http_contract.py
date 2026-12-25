"""S2-a1 · et 传输边界的纯函数 / 值策略契约（离线，无客户端 / 网络 / 签名 / token / DB）。

对应 `docs/reports/M5-b-3-WPS365只读接入-S2最小实施申请.md` §2.1 的 a1-1 ~ a1-7：

    a1-1  协议契约测试（`Transport` 协议 + 值对象不可变 + 逐字段断言；`runtime_checkable`
          只证明属性存在、不证明签名/语义，须配合实际调用）
    a1-2  主机白名单 / URL 完整约束（host 必须显式注入，无内建默认；**未命中 ⇒ 失败**；
          HTTPS 精确 host / **显式端口策略 allowed_ports** / 无 userinfo·query·fragment）
    a1-3  强制 HTTPS（http / 协议相对一律拒绝，无「内网可降级」）
    a1-4  路径前缀（只校验两种 S1 读取路径；OAuth 退 b；禁协议相对 / 绝对 URL /
          反斜线 / 点段 / 编码逃逸；不用宽松 startswith；**opaque 标识严格拒绝
          控制字符 / 空白，保真不静默 strip**）
    a1-5  timeout 四项（connect/read/write/pool）限 int/float 且 finite>0，
          禁 bool/NaN/Inf/零/负/缺失（不设默认、不静默取 0）
    a1-6  **恒不跟随**（策略值 follow 必须恒为 False；构造 factory 与消费 would_follow_redirect
          双重拒绝非 False / 非 bool，防直接对象构造旁路把 Bearer 带到第三方主机）
    a1-7  签名开关三态 fail-closed（未给定报错、开无能力拒绝、关须显式、未知拒绝；
          **has_signer_capability 须严格 bool，True 唯一可用，不冒充 bool**）

**阶段 1 边界**：本文件只验证策略与协议契约，**不构造 httpx 客户端、不发起任何请求、
不计算签名、不读 token、不连 DB、不改任何既有/冻结文件**。
"""

from __future__ import annotations

import dataclasses

import pytest

from src.adapters.wps.et_http_policy import (
    REDIRECT_NO_FOLLOW,
    BaseTarget,
    RedirectPolicy,
    SignaturePolicy,
    SignatureState,
    TimeoutPolicy,
    WpsHttpPolicyError,
    assert_s1_read_request,
    build_redirect_policy,
    build_signature_policy,
    build_timeout_policy,
    validate_base_target,
    would_follow_redirect,
)
from src.adapters.wps.et_transport import EtRequest, EtResponse, Transport

# a1-2 测试中统一使用的显式端口策略（仅允许默认 443 与显式 8443）。
ALLOWED_PORTS = frozenset({443, 8443})


# --------------------------------------------------------------------------- a1-1


def test_a1_1_runtime_checkable_only_proves_attribute_presence() -> None:
    """runtime_checkable 只查 `send` 属性存在，不查签名/语义；不能替代真实调用。"""

    class WrongSignature:
        # 有 send 属性但签名/语义都不对：runtime_checkable 仍放行。
        def send(self, anything):  # type: ignore[no-untyped-def]
            return anything

    assert isinstance(WrongSignature(), Transport) is True


def test_a1_1_fake_transport_conforms_via_real_call() -> None:
    """真正的行为契约：Fake 必须能接收 EtRequest 并返回 EtResponse。"""

    class FakeTransport:
        def send(self, request: EtRequest) -> EtResponse:
            assert isinstance(request, EtRequest)
            return EtResponse(status_code=200, json_body={"ok": True})

    fake = FakeTransport()
    assert isinstance(fake, Transport) is True
    resp = fake.send(EtRequest(method="GET", path="/v7/sheets/f1/worksheets"))
    assert isinstance(resp, EtResponse)
    assert resp.status_code == 200
    assert resp.json_body == {"ok": True}


def test_a1_1_value_objects_are_frozen_and_typed() -> None:
    """请求/响应值对象不可变（frozen）；逐字段断言。"""
    req = EtRequest(method="GET", path="/x", query={}, headers={})
    assert req.method == "GET"
    assert req.path == "/x"
    assert req.query == {}
    assert req.headers == {}
    with pytest.raises(dataclasses.FrozenInstanceError):
        req.method = "POST"  # type: ignore[misc]

    resp = EtResponse(status_code=200, headers={}, json_body=None)
    assert resp.status_code == 200
    assert resp.json_body is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        resp.status_code = 500  # type: ignore[misc]


# --------------------------------------------------------------------------- a1-2 / a1-3


def test_a1_2_host_not_in_whitelist_fails() -> None:
    """a1-2：白名单**未命中 ⇒ 构造即失败**（命中仅过 host 检查，不绕过其它校验）。"""
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://evil.example.com",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=ALLOWED_PORTS,
        )


def test_a1_2_host_in_whitelist_but_http_scheme_fails() -> None:
    """即便 host 命中白名单，非 https 仍被拒（不绕过其它校验）。"""
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "http://good.wps.cn",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=ALLOWED_PORTS,
        )


def test_a1_2_host_in_whitelist_but_bad_port_fails() -> None:
    """即便 host 命中白名单，端口越界仍被拒。"""
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://good.wps.cn:99999",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=ALLOWED_PORTS,
        )


def test_a1_2_protocol_relative_rejected() -> None:
    """协议相对（scheme 空）一律拒绝；host 必须显式注入，无内建默认。"""
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "//good.wps.cn",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=ALLOWED_PORTS,
        )


def test_a1_2_userinfo_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://user@good.wps.cn",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=ALLOWED_PORTS,
        )


def test_a1_2_query_or_fragment_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://good.wps.cn?x=1",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=ALLOWED_PORTS,
        )
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://good.wps.cn#frag",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=ALLOWED_PORTS,
        )


def test_a1_2_empty_base_url_rejected() -> None:
    """base_url 为空 ⇒ host 未注入 ⇒ 失败（无内建默认真实 host）。"""
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=ALLOWED_PORTS,
        )


def test_a1_2_valid_target_returns_canonical() -> None:
    """命中白名单的规范 https target 通过；返回无 userinfo/query/fragment 的规范串。"""
    t = validate_base_target(
        "https://good.wps.cn:8443/",
        host_whitelist=frozenset({"good.wps.cn"}),
        allowed_ports=ALLOWED_PORTS,
    )
    assert isinstance(t, BaseTarget)
    assert t.scheme == "https"
    assert t.host == "good.wps.cn"
    assert t.port == 8443
    assert t.raw == "https://good.wps.cn:8443"
    # 不带端口的规范串（默认 443 必须显式纳入 allowed_ports 才放行）
    t2 = validate_base_target(
        "https://good.wps.cn",
        host_whitelist=frozenset({"good.wps.cn"}),
        allowed_ports=ALLOWED_PORTS,
    )
    assert t2.port is None
    assert t2.raw == "https://good.wps.cn"


def test_a1_2_backslash_in_base_url_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://good.wps.cn\\evil",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=ALLOWED_PORTS,
        )


def test_a1_2_empty_host_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=ALLOWED_PORTS,
        )


def test_a1_2_zero_port_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://good.wps.cn:0",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=ALLOWED_PORTS,
        )


def test_a1_2_base_url_subpath_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://good.wps.cn/v7",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=ALLOWED_PORTS,
        )


def test_a1_2_allowed_ports_must_be_explicit() -> None:
    """a1-2：端口策略必须显式注入，缺失不默认、禁 bool、须为端口集合。"""
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://good.wps.cn",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=None,  # 缺失不默认
        )
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://good.wps.cn",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=True,  # 禁 bool
        )
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://good.wps.cn",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports="443",  # 须为集合
        )


def test_a1_2_port_outside_allowed_set_rejected() -> None:
    """a1-2：URL 端口（含默认 443 解析）必须落在显式 allowed_ports 集合内；
    任意 1234 不在 {443} 内 ⇒ 拒绝。host 命中不绕过 port。"""
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://good.wps.cn:1234",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=frozenset({443}),
        )
    # 默认 443 也须被显式允许：allowed_ports={8443} 时，无端口 URL 解析为 443 ⇒ 拒绝。
    with pytest.raises(WpsHttpPolicyError):
        validate_base_target(
            "https://good.wps.cn",
            host_whitelist=frozenset({"good.wps.cn"}),
            allowed_ports=frozenset({8443}),
        )


# --------------------------------------------------------------------------- a1-4


def test_a1_4_s1_read_paths_accepted() -> None:
    assert_s1_read_request("GET", "/v7/sheets/f123/worksheets")
    assert_s1_read_request("GET", "/v7/sheets/f123/worksheets/ws456/range_data")


def test_a1_4_non_get_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("POST", "/v7/sheets/f123/worksheets")


def test_a1_4_oauth_path_rejected() -> None:
    """OAuth 退 b：a1 不放行 /oauth2/**。"""
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/oauth2/token")


def test_a1_4_absolute_url_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "https://good.wps.cn/v7/sheets/f123/worksheets")


def test_a1_4_backslash_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/f123\\worksheets")


def test_a1_4_dot_segment_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/f123/worksheets/../evil")
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/./f123/worksheets")
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets//f123/worksheets")


def test_a1_4_encoded_dot_segment_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/f%2e123/worksheets")


def test_a1_4_traversal_within_shape_rejected() -> None:
    """点段即便不破坏形状（仍落在 range_data 形状内）也必须被拒；这是 dot 段守卫的独立锚点。"""
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/f123/worksheets/../range_data")


def test_a1_4_wrong_shape_rejected() -> None:
    """缺少 worksheets 段、或 range_data 形状不完整 ⇒ 拒绝（不用宽松 startswith）。"""
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/f123/range_data")
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/f123/worksheets/ws456")


def test_a1_4_opaque_id_must_be_safe_segment() -> None:
    """opaque 标识含路径逃逸字符 ⇒ 拒绝（须安全单段保真）。"""
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/f/123/worksheets")


def test_a1_4_opaque_id_illegal_char_rejected() -> None:
    """形状合法但标识段含非法字符（@）⇒ 由标识段守卫拒绝（直达 _require_safe_id_segment）。"""
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/f@1/worksheets")


def test_a1_4_control_char_in_id_rejected() -> None:
    """a1-4：opaque 标识含控制字符（换行）⇒ 拒绝；URL 解析可能静默清理改变身份，故显式拒绝。"""
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/f\n123/worksheets")
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/f\t123/worksheets")


def test_a1_4_whitespace_in_id_rejected() -> None:
    """a1-4：opaque 标识含空白（空格）⇒ 拒绝；保真不静默 strip。"""
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/f 123/worksheets")


def test_a1_4_non_relative_path_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "v7/sheets/f123/worksheets")


def test_a1_4_protocol_relative_path_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "//good.wps.cn/v7/sheets/f123/worksheets")


def test_a1_4_query_or_fragment_rejected() -> None:
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/f123/worksheets?x=1")
    with pytest.raises(WpsHttpPolicyError):
        assert_s1_read_request("GET", "/v7/sheets/f123/worksheets#frag")


# --------------------------------------------------------------------------- a1-5


def test_a1_5_valid_timeout_policy() -> None:
    p = build_timeout_policy(connect=5, read=10, write=10, pool=30)
    assert isinstance(p, TimeoutPolicy)
    assert (p.connect, p.read, p.write, p.pool) == (5, 10, 10, 30)


@pytest.mark.parametrize(
    "bad",
    [
        True,  # bool 不是 int/float
        float("nan"),  # NaN
        float("inf"),  # Infinity
        0,  # 零
        -1,  # 负
        "5",  # 缺失/非数值（str）
        None,  # 缺失
    ],
)
def test_a1_5_invalid_timeout_rejected(bad: object) -> None:
    """a1-5：四项各自禁 bool/NaN/Inf/零/负/缺失。"""
    kwargs = {"connect": 5, "read": 10, "write": 10, "pool": 30}
    for key in ("connect", "read", "write", "pool"):
        case = dict(kwargs)
        case[key] = bad  # type: ignore[assignment]
        with pytest.raises(WpsHttpPolicyError):
            build_timeout_policy(**case)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- a1-6


def test_a1_6_redirect_policy_is_no_follow() -> None:
    assert isinstance(REDIRECT_NO_FOLLOW, RedirectPolicy)
    assert REDIRECT_NO_FOLLOW.follow is False


def test_a1_6_no_follow_on_any_3xx() -> None:
    """任何 3xx 都不跟随（防 Bearer 被重定向带到第三方主机）。"""
    for code in (300, 301, 302, 303, 307, 308):
        assert would_follow_redirect(REDIRECT_NO_FOLLOW, code) is False
    # 非 3xx 自然也不跟随
    assert would_follow_redirect(REDIRECT_NO_FOLLOW, 200) is False


def test_a1_6_follow_true_rejected_at_construction() -> None:
    """a1-6：构造处拒绝非 False / 非 bool —— factory 是唯一合法构造入口。"""
    with pytest.raises(WpsHttpPolicyError):
        build_redirect_policy(True)  # 非 False
    with pytest.raises(WpsHttpPolicyError):
        build_redirect_policy("false")  # 非 bool（字符串 'false' 不被当作能力）
    with pytest.raises(WpsHttpPolicyError):
        build_redirect_policy(1)  # 非 bool
    # 合法：显式 False
    p = build_redirect_policy(False)
    assert isinstance(p, RedirectPolicy)
    assert p.follow is False


def test_a1_6_follow_true_rejected_at_consumption() -> None:
    """a1-6：消费处也拒绝非 False —— 即便直接构造 RedirectPolicy(follow=True) 旁路，
    would_follow_redirect 也必须拒绝跟随（防 Bearer 被带到第三方主机）。"""
    with pytest.raises(WpsHttpPolicyError):
        would_follow_redirect(RedirectPolicy(follow=True), 301)
    with pytest.raises(WpsHttpPolicyError):
        would_follow_redirect(RedirectPolicy(follow=True), 200)
    # 合法 policy 消费恒为不跟随
    assert would_follow_redirect(REDIRECT_NO_FOLLOW, 302) is False


# --------------------------------------------------------------------------- a1-7


def test_a1_7_not_given_rejected() -> None:
    """a1-7：未给定 ⇒ 报错（不设默认）。"""
    with pytest.raises(WpsHttpPolicyError):
        build_signature_policy(SignatureState.NOT_GIVEN, has_signer_capability=False)


def test_a1_7_on_without_capability_rejected() -> None:
    """已开但无签名器能力 ⇒ 拒绝（a1 只校验，不产生签名；不能只有 bool 就放行）。"""
    with pytest.raises(WpsHttpPolicyError):
        build_signature_policy(SignatureState.ON, has_signer_capability=False)


def test_a1_7_off_explicit_ok() -> None:
    """关态必须显式给出；显式关 ⇒ 通过。"""
    p = build_signature_policy(SignatureState.OFF, has_signer_capability=False)
    assert isinstance(p, SignaturePolicy)
    assert p.state is SignatureState.OFF


def test_a1_7_unknown_state_rejected() -> None:
    """未知状态（如原始字符串、None）一律拒绝，不靠枚举隐式兜底。"""
    with pytest.raises(WpsHttpPolicyError):
        build_signature_policy("on", has_signer_capability=False)  # type: ignore[arg-type]
    with pytest.raises(WpsHttpPolicyError):
        build_signature_policy(None, has_signer_capability=False)  # type: ignore[arg-type]


def test_a1_7_capability_must_be_strict_bool() -> None:
    """a1-7：has_signer_capability 须严格 bool（True 唯一可用），不冒充 bool——
    字符串 'false' / None / int / list / object 一律拒绝。"""
    for bad in ("false", None, 1, 0, [], {}):
        with pytest.raises(WpsHttpPolicyError):
            build_signature_policy(SignatureState.ON, has_signer_capability=bad)  # type: ignore[arg-type]
    # 非 bool 在 OFF 态同样拒绝（能力必须显式为 bool）。
    with pytest.raises(WpsHttpPolicyError):
        build_signature_policy(SignatureState.OFF, has_signer_capability="false")  # type: ignore[arg-type]
    # 合法：ON + bool True。
    p = build_signature_policy(SignatureState.ON, has_signer_capability=True)
    assert p.has_signer_capability is True
