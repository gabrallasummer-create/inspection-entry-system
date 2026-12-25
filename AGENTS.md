AGENTS.md
项目
制造型企业「检测数据自动录入与判定系统」：扫描件 → OCR → 型号自动识别 → 按标准自动判定 → 写回 WPS 365 企业协作表格。
 
需求规格（只读，不要修改）：检测数据自动录入系统_Codex主提示词.md 阶段拆解与验收：里程碑计划_PLAN.md
 
命令
make install          # 安装后端依赖（poetry/uv sync）+ 前端依赖

make dev              # 启动后端(FastAPI)与前端(Vite)

make lint             # ruff check + ruff format --check + mypy

make test             # pytest -q（单测+契约测试，毫秒级，必须全绿）

make test-e2e         # 用 docs/samples/ 跑全流程（外部依赖走 mock）

make migrate          # alembic upgrade head

make migration msg="..."   # alembic revision --autogenerate

 
改动任何 Python 文件后必须跑 make lint && make test；改前端后必须跑 cd web && npm run lint && npx tsc --noEmit。回复里贴真实输出，禁止写"应该通过"。
 
目录与依赖方向
src/api → src/application → src/domain

                          ↘ src/infrastructure（含 adapters/wps）

 
● src/domain/：纯逻辑，零 IO。禁止 import fastapi/sqlalchemy/requests/httpx/datetime.now/配置文件。判定引擎与型号识别器在这里。
● src/adapters/wps/：唯一允许出现 WPS API 调用、token、限流、重试的目录。业务层禁止直接 httpx 调 WPS。
● src/infrastructure/ocr/：所有 OCR 走 OcrProvider 协议，实现 paddle/ tencent/ mock/。
● 依赖方向只能自上而下，domain 反向 import 任何上层即视为破坏架构，立即停止并报告。
 
硬规则（违反即返工）
1. 型号不允许静默猜测：识别置信度 < MODEL_CONFIDENCE_REVIEW（默认 0.60）或命中空库时，记录必须进 pending_model 挂起队列，经人工确认后才能进入判定与写回。
2. 判定引擎是纯函数：evaluate(measurement, spec) -> Judgment，不得读写 DB / 配置 / 网络 / 当前时间。判定结果必须携带 spec_version 与人类可读的 reason。
3. 缺标准不允许默认判合格：型号找不到对应 spec_item 时抛 SpecNotFoundError 并阻断流程。
4. 写 WPS 必须幂等：每次写入带 idempotency_key（默认 batch_id + record_no），先查重再写；写后 read-after-write 校验；同一 file_id 串行化写入。
5. 禁止整表覆盖写：只允许追加行或按 row_key 更新指定行。
6. 每个抽取字段必须落 bbox 与 confidence：无 bbox 的字段前端无法回溯原图，视为未完成。
7. 单位必须显式转换：任何数值字段带 unit，跨单位比较前必须走 domain/extraction/units.py，禁止裸数值比较。
8. 禁止 eval / exec：公式判定用安全求值器。
9. 对话式查询只生成只读 SELECT：白名单表与字段，强制租户与时间范围过滤，任何写操作直接拒绝。
10. 所有人工修改记审计：edited_by_human=True 且写 audit_log（before/after/actor/trace_id）。
 
测试要求
● src/domain/ 覆盖率必须 100%，新加判定类型必须配边界值单测（等于上下限、空值、单位错、负数、科学计数法）。
● 外部依赖（WPS / OCR / LLM）用 respx/responses/mock 固定响应做契约测试，禁止在 CI 里打真实网络。
● 无真实凭据时，明确声明"未验证"，并补 mock 契约测试作为替代证据，不要假装通过。
 
边界（未经批准不得改动）
● 不要修改 docs/samples/ 下的样例数据。
● 不要修改 检测数据自动录入系统_Codex主提示词.md 与 里程碑计划_PLAN.md（如需变更，说明原因交给人来改）。
● 不要新增生产依赖（尤其 OCR/LLM SDK），先说明理由并等待批准。
● 不要提交任何密钥、access_token、真实 .env；只提交 .env.example。
● 不要动 Alembic 已生成的迁移文件，只能新增。
 
工作方式
● 一次会话 = 一个可独立验证的改动单元，不跨里程碑混做。
● 改动前先列出"预计修改的文件清单"，超出范围就停下来说明。
● 需求冲突或信息缺失：停下来问，不要猜型号编码规则、不要猜标准字段含义。
● 每个重要选型写一份 docs/adr/NNNN-决策.md（背景/备选/结论/代价）。
● 完成后总结：改了什么、验证了什么、哪些没验证。
 
常见坑（WPS 365）
● 分享链接 /l/{link_id} 不是 file_id，需 GET /v7/links/{link_id}/meta 取 data.file_id。
● access_token 仅 7200 秒，集中托管 + refresh_token 续期 + 并发刷新加锁。
● 未开启接口签名时不要携带 X-Kso-* 头。
● 写单元格用 range_data/batch_update 的 formula 字段传值，不要与 xf/image 混在同一对象。
● 传统表格用 /v7/sheets（et），智能表格用 developer.kdocs.cn/api/v1/openapi/ksheet/（beta），两套权限点不同，由 WPS_SHEET_BACKEND 切换。

## 已确认的实现边界
用户后续答复优先于原规格；参见 docs/业务规则确认记录.md。M1仅骨架；后续里程碑须另行推进。真实服务未验证不得宣称通过。
