# Inspection Entry System（检测数据录入系统）

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

面向制造业质检场景的开源数据录入与双标准判定系统。支持从纸质检测记录图像中离线 OCR 识别、原图坐标追溯、人工校对与确认、客户/内控双标准自动判定、追加式防篡改审计日志，以及可选的 WPS 365 OAuth 登录、表格写回与告警卡片推送。

> **隐私与安全**：本仓库不包含任何真实企业/客户数据、密钥或私有提交历史。所有演示型号、企业 ID 与工作表名称均为脱敏占位示例；生产部署时请通过环境变量注入实际配置。

---

## 核心特性

- **离线 OCR（零上云）**
  - **Windows / Linux（Docker）**：跨平台离线 **PaddleOCR**（`OCR_PROVIDER=paddle`，兼容 PaddleOCR 2.x 与 3.x 输出格式，支持内存字节解码与只读根文件系统模型缓存卷）。
  - **macOS 宿主机**：原生离线 **Apple Vision** 沙盒探针（`OCR_PROVIDER=vision`，断网 `sandbox-exec` + 二进制 SHA-256 校验）。
  - **开发/CI 演示**：内置确定性合成夹具模式（`OCR_PROVIDER=mock`）。
- **人工复核与证据追溯**：原图归档（本地或 S3/MinIO）、识别字段 `bbox` 与置信度保留、型号候选确认、标准草稿发布与人工二次确认门禁。
- **双标准判定引擎**：同时支持客户标准与内控标准（双边公差、单边上下限、区间、公式 `FormulaCriterion`、枚举、布尔、等级），判定与写入状态严格分离，核心领域层覆盖率 100%。
- **生产基础设施**：FastAPI + React/Vite 前端、PostgreSQL 17（Alembic 迁移 + 追加式 `audit_log` 防篡改触发器）、Redis 7 共享会话（`WATCH`/`MULTI`/`EXEC`）、MinIO/S3 对象存储、Nginx/Caddy 零查询参数日志 HTTPS 反向代理。
- **WPS 365 可选集成**：OAuth 登录（`WPS_MODE=live`）、`RedisLoginStore` 多 worker 共享会话、只读角色快照热挂载（`roles.json`）、实时工作簿写入与告警消息卡片推送适配器（`/v7/messages/create`）。

---

## 快速启动

### Windows（Docker Desktop + WSL2，推荐）

```powershell
git clone https://github.com/gabrallasummer-create/inspection-entry-system.git
cd inspection-entry-system

# 启用跨平台离线 PaddleOCR 的 5 服务 HTTPS 生产栈
powershell -ExecutionPolicy Bypass -File .\deploy\windows\bootstrap.ps1 `
  -UsePaddleOcr `
  -WpsAppId "<你的 WPS_APP_ID>" `
  -WpsRedirectUri "https://127.0.0.1:8443/auth/wps/callback"
```

日常启停与角色快照发布：

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy\windows\stack.ps1 status
powershell -ExecutionPolicy Bypass -File .\deploy\windows\stack.ps1 logs app
powershell -ExecutionPolicy Bypass -File .\deploy\windows\stack.ps1 restart
```

详见 [docs/deployment/Windows部署指南.md](docs/deployment/Windows部署指南.md)。

### Linux / macOS（Docker Compose）

```bash
cp .env.prod.example .env.prod   # 或参考 docs/deployment/私有化部署指南.md 创建 0600 配置文件
docker compose \
  -f docker-compose.yml \
  -f deploy/proxy/docker-compose.proxy.yml \
  -f deploy/proxy/docker-compose.paddle.yml \
  --env-file .env.prod --profile nginx up -d --build
```

详见 [docs/deployment/私有化部署指南.md](docs/deployment/私有化部署指南.md) 与 [docs/ops/运维手册.md](docs/ops/运维手册.md)。

### 本地开发与测试

```bash
uv sync --frozen
make lint
make test
make frontend-check
```

### 导入示例主数据（脱敏演示）

仓库 `examples/sample_master_data/` 提供了一组完全虚构的示例 CSV：

```bash
uv run --frozen python -m scripts.import_models --kind master --file examples/sample_master_data/model_master.csv --apply
uv run --frozen python -m scripts.import_models --kind alias --file examples/sample_master_data/model_alias.csv --apply
uv run --frozen python -m scripts.import_models --kind field_template --file examples/sample_master_data/field_template.csv --apply
```

---

## WPS 365 自定义配置环境变量

部署到真实 WPS 365 企业租户时，可通过以下环境变量覆盖默认演示占位符：

| 环境变量 | 说明 | 默认占位值 |
| --- | --- | --- |
| `WPS_MODE` | `mock`（离线）或 `live`（在线） | `mock` |
| `WPS_APP_ID` / `X20_WPS_APP_ID` | WPS 开放平台应用 App ID | `WPS_DEMO_APP_ID` |
| `WPS_APP_SECRET` | WPS 应用密钥（仅运行时注入，严禁入库） | 空 |
| `WPS_REDIRECT_URI` | OAuth 回调地址（须与开放平台白名单一致） | 空 |
| `X20_WPS_COMPANY_ID` | 规范企业 ID | `900000009` |
| `WPS_ROLE_MAPPING_PATH` | 只读 `roles.json` 角色快照路径 | 空 |

> `WPS_V7_COMPANY_ID`（`src/adapters/wps/live_user_oauth.py`）与 `FILE_ID`（`src/adapters/wps/readonly_headers.py`）为显式参数/模块常量占位符，按隔离守卫不直接读取 `os.environ`。

---

## 目录结构

- `src/domain/`：纯领域逻辑（规范化、双标准判定、统计 SPC/Ppk、OCR 契约端口）
- `src/application/`：应用服务（摄入、复核、判定、审计、WPS 登录与写入编排）
- `src/infrastructure/`：数据库迁移、S3/MinIO 存储、Redis 会话、PaddleOCR 与 Apple Vision 适配
- `src/adapters/wps/`：WPS 365 OAuth、工作簿读写与告警卡片适配器
- `src/api/`：FastAPI 路由与鉴权守卫
- `web/`：React + TypeScript + Vite 前端工作台
- `deploy/`：Nginx/Caddy 反代模板、Docker Compose 覆盖、PaddleOCR 与 Windows PowerShell 部署脚本
- `examples/sample_master_data/`：脱敏演示主数据 CSV

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
