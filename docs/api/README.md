# API文档

启动后访问后端 `/docs` 查看Swagger文档，`/openapi.json`为自动生成契约。

## 探测端点

- `GET /healthz`：存活，恒 200。
- `GET /readyz`：未就绪时 503，就绪后 200。`scope` 恒为 `application_skeleton`，**不是**业务就绪声明。
  `integrations` 里 `database` / `ocr` / `storage` 是**真实**状态（数据库取迁移版本校验结果，OCR 取 mock provider 名与版本），`wps` / `llm` 仍为 `not_implemented` / `disabled`。

## M3-a3 端点（合成演示，前缀 `/api/v1`）

上传与查询都是**受限的本地合成演示**能力：只接受已注册的合成 PNG 页，全程只读展示，不接真实 OCR/WPS，不开放人工修改、retry 或恢复接口。

- `POST /uploads`：`application/json`，`{"detection_date": "YYYY-MM-DD", "pages": [{"file_name", "data_base64"}]}`。
  成功新建 201，复用或编排失败 200。身份与布局字段由服务端决定，客户端传入会被拒绝。
- `GET /synthetic-pages`：已注册合成页清单（元数据）。
- `GET /synthetic-pages/{key}/bytes`：合成页图片字节。
- `GET /batches/{batch_id}`、`/batches/{batch_id}/documents`、`/batches/{batch_id}/pages`、`/batches/{batch_id}/pages/{page_no}/fields`：只读关联查询。
- `GET /batches/{batch_id}/pages/{page_no}/orig`：原图（路径只来自服务端记录）。
- `GET /batches/{batch_id}/pages/{page_no}/derived`：当前记录的派生物；未产生时 404。

错误一律为统一信封：`{code, message, hint, detail?, conflict_reason?, existing_batch_id?, existing_detection_date?, requested_detection_date?, request_trace_id, batch_trace_id?}`。
不回传原始异常、磁盘路径或所有权 token。

## 访问限制

仅回环：Host 只接受 `127.0.0.1:8000` / `localhost:8000`，浏览器 Origin 只接受 `http://127.0.0.1:5173` / `http://localhost:5173`，
无 Origin 的请求只在**真实连接来源**为回环时放行（不信任 `X-Forwarded-For`）。这不是企业鉴权，只是本地演示入口限制。

## 启动

演示库必须独立且经现有 Alembic 迁移初始化（禁止 `create_all` 绕过，也不迁移任何既有库）：

```sh
uv run --frozen python -m scripts.demo_env      # 建一次性演示库与 storage，写 env 文件
set -a; . var/demo/demo.env; set +a              # 父 shell 加载（--factory 无参调用 create_app，只能经环境变量注入）
uv run --frozen alembic upgrade head             # 初始化演示库
uv run --frozen python -m scripts.dev            # 8000 + 5173
```
