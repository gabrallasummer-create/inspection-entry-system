# 0036 - Redis 共享登录会话与角色快照容器装配

- 状态：已接受（已完成真实 Docker Redis 7 多 worker 共享会话/即时撤权与 `UID 10001:10001` 只读角色快照原子替换实机验收）
- 日期：2026-12-24

## 背景

截至 PR #13（ADR 0035），生产反代五服务拓扑与实时 WPS 适配均已落地，但核查仓库仍存在三项可独立收口的工程缺口：

1. `APP_ENV in {"staging", "prod"}` 且 `WPS_MODE=live` 时，`create_app` 默认仍使用单进程 `MemoryLoginStore`，无法在多 worker / 多实例间共享 OAuth `state`、会话与即时登出撤权；
2. 既有 Compose 编排尚未提供只读挂载 `roles.json` 并注入 `WPS_ROLE_MAPPING_PATH` 的可选叠加文件；
3. [私有化部署指南](../deployment/私有化部署指南.md) 与 [运维手册](../ops/运维手册.md) 中部分条目仍停留在 PR #9/#10 之前的旧描述。

## 决策

1. **新增 `RedisLoginStore` 并自动接入生产在线登录**：
   - 新增 [redis_login_store.py](../../src/infrastructure/cache/redis_login_store.py)，继承 `MemoryLoginStore` 复用既有安全算法（仅存 SHA-256 摘要，绝不存明文 `state`/`code`/`sid`/token），以 `WATCH`/`MULTI`/`EXEC` 乐观并发执行原子读写，严格校验 schema 版本 `v == 2`、精确 `namespace` 与 JSON 重复键；构造与导入期零网络 IO，异常或冲突耗尽一律 fail-closed 抛出 `LoginStoreUnavailable`，`__repr__` 固定脱敏。
   - [live_user_oauth.py](../../src/adapters/wps/live_user_oauth.py) 的 `build_live_login_service` 与 [main.py](../../src/api/main.py) 的 `create_app` 支持可选 `store`/`login_store`；在 `APP_ENV in {"staging", "prod"}` 且 `WPS_MODE=live`（未显式注入 `login_store`）时自动装配 `RedisLoginStore`，并在启动失败或 `lifespan` 退出时幂等关闭自建客户端。
   - 保持 `config/settings.py`、`pyproject.toml`、`docker-compose.yml` 与 `Dockerfile` 零修改。
2. **新增只读角色快照 Compose 叠加文件**：
   - 新增 [docker-compose.roles.yml](../../deploy/proxy/docker-compose.roles.yml)，只读挂载 `${WPS_ROLE_MAPPING_HOST_DIR}:/run/x20-roles:ro` 并设置 `WPS_ROLE_MAPPING_PATH=/run/x20-roles/roles.json`；与 `docker-compose.yml` + `docker-compose.proxy.yml` 三文件叠加通过 `config --quiet` 校验。
3. **文档与实机验收证据同步**：
   - 刷新 [私有化部署指南](../deployment/私有化部署指南.md) 与 [运维手册](../ops/运维手册.md) 中已过时的状态描述。
   - **真实 Docker Redis 7 + 角色快照实机验收（2026-12-24）**：
     - 对真实 `redis:7.4-bookworm`（`requirepass`）验证两个独立 `LoginService` / `RedisLoginStore` 客户端：Worker A `start()` → Worker B `finish()` → Worker A 重放被拒 → 双端 `me()` 一致 → Worker B `logout()` → Worker A 立即返回 `SESSION_REQUIRED`，Redis 中零明文 `state`/`code`/`sid`、`repr()` 脱敏（`keys_count=1`）。
     - 在 `x20-app:smoke`（`UID 10001:10001`、`read_only: true`、`/run/x20-roles:ro`）中验证 `scripts.wps_role_snapshot publish` 产出的快照可读（`u-op=operator`、`u-rev=reviewer`），宿主机原子替换后**不重启容器**即时生效（`u-op=viewer`、`u-rev=null`）。注：macOS Colima 宿主机绑定挂载在 `os.replace` 后可能出现短暂目录项缓存延迟；生产 Linux 本地文件系统上 `rename(2)` 为原生原子即时可见。

## 明确边界

- `RedisLoginStore` 已解决跨进程登录态共享与即时撤权；单进程 `TargetSerializer` 文件级串行锁与本地 token 刷新锁在多副本并发写入场景仍需后续按部署规模决定是否引入分布式锁。
- 正式上线仅需部署方提供真实生产外部凭据与目标（域名 TLS 证书、`WPS_APP_SECRET`、`WPS_REDIRECT_URI`、正式 `roles.json`，以及获授权的测试工作簿 `file_id` / 消息 `receiver_id`）。
