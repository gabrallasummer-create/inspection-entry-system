# 0033 - WPS 在线 OAuth 与实时传输装配

- 状态：已接受（离线契约已验证；真实线上 OAuth 登录 / 写入与签名需外部凭据和授权）
- 日期：2026-12-20

## 背景

在完成 PostgreSQL 17 兼容与运行时修复（PR #7 / PR #8）、生产基础设施装配（ADR 0031，PR #9）以及本机 Apple Vision OCR 装配（ADR 0032，PR #10）之后，`config/settings.py` 已支持 `WPS_MODE=live` 与 `WPS_APP_ID` / `WPS_APP_SECRET` / `WPS_REDIRECT_URI` 校验，但 `src/api/main.py` 仍无条件拒绝 `wps_mode != "mock"`。

同时，段 A 离线安全组件（`MockUserOAuth`、`HttpxBindingClient`、`build_wps_http_factory`）显式强制 `httpx2.MockTransport`，并有多组契约测试依赖其保持零网络能力、不可放松。

## 决策

1. **新增独立在线适配模块，不放宽段 A Mock 守卫**：
   - 新增 `src/adapters/wps/live_user_oauth.py`，提供 `LiveUserOAuth` 与不依赖 `config.settings` 的显式参数构建函数 `build_live_login_service(wps_mode=..., app_id=..., app_secret=..., redirect_uri=..., client=...)`。
   - 新增 `src/adapters/wps/live_http_client.py`，提供 `LiveHttpxBindingClient` 与 `build_wps_live_http_factory(...)`。
   - `src/adapters/wps/user_oauth.py`、`src/adapters/wps/et_http_client.py`、`src/adapters/wps/http_factory.py` 保持 100% 不变。
   - 两个新模块均采用 `trust_env=False`、`follow_redirects=False`、显式四项超时、流式响应字节上限、禁用非空 `event_hooks`（构造与每次发送前复核）、固定脱敏异常与 `__repr__`，并由调用方/组合根在关闭时释放自建 `httpx2.Client`。
2. **组合根按 `WPS_MODE=live` 显式装配**：
   - `src/api/main.py` 在 `settings.wps_mode == "live"` 时，拒绝同时传入 `login_service`；在 `mock` 模式下拒绝传入 `wps_oauth_client`。
   - `settings.wps_mode == "live"` 时从 `settings` 解包参数调用 `build_live_login_service(...)`，在 `lifespan` `finally` 中调用 `live_oauth.close()`。若后续 `confirmation_runtime.check_login(login_service)` 失败，立即关闭已创建的客户端避免泄漏。
   - 不新增任何 `Settings` 字段，不引入新生产依赖（复用已在 `pyproject.toml` 中的 `httpx2>=2.13.1,<3`）。
3. **入口守卫与就绪探针**：
   - `src/api/access_guard.py` 为 `check_access` / `AccessGuard` 增加可选关键字参数 `allowed_hosts`、`allowed_origins`、`require_loopback_peer`（默认值与现有本机演示策略完全一致）。
   - `WPS_MODE=live` 时，`AccessGuard` 仅放行既有回环 Host 与 `wps_redirect_uri` 对应 Host，Origin 仅允许 `wps_redirect_uri` 对应 HTTPS Origin；`app_env in {"staging", "prod"}` 时允许反向代理非回环 peer 转发的无 Origin 请求。
   - `src/api/health.py` 的 `/readyz` 在 `mock` 模式下保持 `integrations["wps"] = "not_implemented"` 与 `external_calls_enabled = false` 不变；仅在 `wps_mode == "live"` 时返回 `external_calls_enabled = true`，并在登录服务已装配且应用已初始化时报告 `integrations["wps"] = "live_oauth_configured"`。

## 明确边界

- 本文档及对应契约测试通过注入 `httpx2.MockTransport` 完成离线验证，**不宣称真实线上 WPS 登录、工作簿回写、KSO-1 签名或通讯录同步已在 CI/生产完成验收**。
- 真实线上启用仍需外部提供与配置：
  - HTTPS 反向代理与正式域名回调地址（与 WPS 开放平台配置一致，且禁止在代理/应用日志记录回调 query string）；
  - `WPS_MODE=live`、`WPS_APP_ID`、`WPS_APP_SECRET`、`WPS_REDIRECT_URI` 与角色映射文件；
  - 获授权的测试工作簿 `file_id`（用于实时回写验收）以及（若后续启用）KSO-1 签名与通讯录 API 凭据。
