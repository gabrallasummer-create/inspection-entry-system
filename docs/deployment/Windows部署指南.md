# Windows 部署指南

本系统支持在 Windows 10 / 11（64 位）上完整部署，推荐使用 **Docker Desktop（WSL2 后端）+ 跨平台离线 PaddleOCR**。

> 注意：macOS 的 Apple Vision OCR（`OCR_PROVIDER=vision`）仅可在 macOS 宿主机运行；在 Windows 与 Linux Docker 环境中，请使用 **`OCR_PROVIDER=paddle`（跨平台离线 PaddleOCR）**。

---

## 前置依赖

1. 安装 **Docker Desktop for Windows** 并启用 **WSL2 后端**（设置 → General → Use the WSL 2 based engine）。
2. 安装 **Git for Windows**（可选：OpenSSL；若未安装，引导脚本会自动使用临时 `alpine/openssl` 容器生成自签证书）。
3. 如需在宿主机使用 CLI 工具导入主数据或发布角色快照，建议安装 **`uv`**：
   ```powershell
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
   ```

---

## 方案 A：一键启动 5 服务生产栈（推荐，含离线 PaddleOCR）

该方案启动完整 5 容器隔离栈：`proxy-nginx`（HTTPS 反代，零查询参数日志）+ `app`（FastAPI + 前端 `web/dist`）+ `postgres`（PostgreSQL 17）+ `redis`（Redis 7 共享会话）+ `minio`（S3 对象存储）。

### 1. 拉取仓库并运行引导脚本

```powershell
git clone <你的仓库地址>
cd <仓库目录>

# 启用跨平台离线 PaddleOCR 模式（支持直接上传真实扫描 PNG 图片）
powershell -ExecutionPolicy Bypass -File .\deploy\windows\bootstrap.ps1 `
  -UsePaddleOcr `
  -WpsAppId "<你的 WPS_APP_ID>" `
  -WpsRedirectUri "https://127.0.0.1:8443/auth/wps/callback"
```

> 若暂不启用真实扫描件 OCR（仅验证 WPS 登录、主数据、双标准判定与告警卡片），去掉 `-UsePaddleOcr` 参数即可大幅缩短首次镜像构建时间。

引导脚本会自动完成：
1. 生成 365 天自签 SAN TLS 证书（含 `localhost`、`127.0.0.1` 与本机局域网 IP）；
2. 渲染 `nginx.conf`（严格保留 `log_format x20_no_query`，绝不记录 OAuth `code`/`state` 查询串）；
3. 生成强随机数据库/Redis/MinIO 密码，并以掩码方式提示输入 `WPS_APP_SECRET`（绝不打印、绝不入库）；
4. 创建 MinIO 桶与最小权限账号，执行 `alembic upgrade head` 建表；
5. 启动全部 5 服务并等待全部 `healthy`。

所有私密配置默认写入 **`$HOME\.x20-prod-local\`**（仓库外部，确保 `git status` 干净）。

### 2. 日常运维命令

```powershell
# 查看状态
powershell -ExecutionPolicy Bypass -File .\deploy\windows\stack.ps1 status

# 查看应用日志
powershell -ExecutionPolicy Bypass -File .\deploy\windows\stack.ps1 logs app

# 重启 / 停止 / 启动
powershell -ExecutionPolicy Bypass -File .\deploy\windows\stack.ps1 restart
powershell -ExecutionPolicy Bypass -File .\deploy\windows\stack.ps1 down
powershell -ExecutionPolicy Bypass -File .\deploy\windows\stack.ps1 up
```

### 3. PaddleOCR 离线模型说明

`deploy/proxy/docker-compose.paddle.yml` 将模型缓存持久化到命名卷 `paddle_cache`（挂载点 `/var/cache/paddle`），应用根文件系统仍保持只读（`read_only: true`）：
- **首次识别**：若环境可联网，PaddleOCR 会自动下载轻量中英文模型至 `paddle_cache`；
- **纯内网离线环境**：先在联网机器导出/复制 PaddleOCR 模型目录至该 Docker 卷即可完全断网运行。

---

## 方案 B：Windows 本机 `uv` 直跑（开发/轻量调试）

```powershell
uv sync --frozen
uv pip install -r .\deploy\requirements-paddle.txt

cd web
npm ci
npm run build
cd ..

$env:OCR_PROVIDER = "paddle"
$env:APP_ENV = "dev"
$env:DB_URL = "sqlite:///./var/inspection.db"
uv run --frozen alembic upgrade head
uv run --frozen python -m uvicorn src.api.main:create_app --factory --host 127.0.0.1 --port 8000
```

---

## WPS 365 接入与角色授权

1. 在 WPS 开放平台「安全设置 → 用户授权回调配置」中添加：`https://127.0.0.1:8443/auth/wps/callback`（正式上线改为实际域名）。
2. 如需启用企业告警消息卡片推送（`POST https://openapi.wps.cn/v7/messages/create`）：
   - 申请应用授权 `kso.chat_message.readwrite`；
   - 开启「应用能力 → WPS协作机器人」；
   - 配置「可用范围」包含目标部门/成员并提交管理员审批发布。
3. 用户首次登录后，可通过 `scripts.wps_role_snapshot` 发布角色快照 CSV（`company_id,user_id,role`），随后执行 `.\deploy\windows\stack.ps1 up` 挂载生效：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\deploy\windows\stack.ps1 publish-roles `
     -SourceCsv "$HOME\.x20-prod-local\roles_source.csv"
   ```

---

## 常见问题

- **浏览器提示自签证书不受信任**：本地/局域网试用时选择「高级 → 继续访问」；正式生产环境请将真实域名证书写入 `$HOME\.x20-prod-local\certs\{fullchain.pem,privkey.pem}`。
- **局域网其他电脑无法访问 `8443`**：在 Windows Defender 防火墙添加入站 TCP 规则放行端口 `8443`（仅限专用网络/公司内网）。
- **MinIO 镜像拉取失败**：可通过 `-MinioImage <私有仓库镜像>` 参数指定可信 MinIO 镜像。
- **上传格式限制**：`OCR_PROVIDER=paddle` 与 `OCR_PROVIDER=vision` 当前接受受限真实 PNG 图片（单页上限 8 MB、像素上限 2000 万）。
