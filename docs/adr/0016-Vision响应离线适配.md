# ADR 0016: Vision 响应离线适配

- 状态：采纳（绑定 OCR 协议适配合同 v1.2 / Codex 实施解释 v1）
- 日期：2026-10-21
- 范围：本机 OCR 接入中“纯响应→OcrResult”适配层，不含真实 OCR 进程调用、真实样本、上传与业务映射接线。

## 背景

真实工程已存在 `OcrProvider` 协议（`src/domain/extraction/ports.py`）、默认注入 `SyntheticOcrProvider`（`src/api/deps.py`）、上传注册守卫（`src/api/uploads.py`）与 fixture 级字段映射（`src/application/ingestion_service.py`）。为在不启动 Vision、不读真实样本、不接生产链路的前提下，把“已规范化的合成 Vision 响应”转换为既有 `OcrResult`，新增一个薄适配层，而非改造既有默认链路。

## 决策

1. **单一适配入口**：`decode_vision_response(payload, page)` 纯函数 + `VisionResponseAdapter`（`OcrProvider` 薄包装）。transport 由外部注入，`extract(page)` 取响应后再解码；本层不实现 Swift 启动 / 文件读取 / 网络 / 真实 OCR，不调用 `SyntheticOcrProvider`，不产生任何 fallback。
2. **固定规范化 schema（schema=1）**：要求 `bbox_space=ORIG`、`orientation=up`。原 probe 未输出 `bbox_space`、orientation 文字不同；真实 transport 未来需单独规范化并验证已定向原图，本层不为其猜测 transform。PROC / 未知空间**拒绝**而非猜测。
3. **固定元信息**：`provider="apple-vision-offline"`、`provider_version="1.0.0-response-adapter"`——仅标注适配格式版本，**不冒称模型版本**；模型版本未知仍 `unknown`，不伪造追溯。`OcrResult.transform_ref=None`。
4. **严格校验、失败关闭、不返回部分结果**：schema 须 int(拒 bool)、status 须 `"PASS"`；`page_no/width/height` 须正 int(拒 bool)、页尺寸 ≤20000、总像素 ≤2e7、响应尺寸与 page 精确一致；`observations` 须 list(≤10000)；`raw_text` 须 str(每项≤4096、总≤1e6)；`confidence` 仅 int/float(拒 bool、非有限、越界 [0,1])；`bbox` 严格 4 元素(拒 bool、非有限、正 w/h、∈[0,1])。越限在遍历/构造前拒绝。空白 `[]` 合法。
5. **bbox 语义**：左下归一化 `(x,y,w,h)` → ORIG 左上像素 `(x*W, (1-y-h)*H, w*W, h*H)`，**严格、不四舍五入**；仅接受已定向原图尺寸。
6. **原文不改**：`raw_text` 逐字透传——不 O0 纠正、不数值解析、不生成 `field_n` 或检验项目。`domain` 仅返回 tokens，人工核验状态接线不在本层。
7. **异常脱敏**：统一 `VisionAdapterError`（稳定 `reason` 字段），消息不拼入原始 text / `image_ref` / 整个 payload；transport 失败抛 `VisionAdapterTransportError` 并链原异常（不传播原始内容）。
8. **验证范围**：仅隔离合成 JSON + 假 transport 的定向 pytest / lint / 稳定一次 full / 两代码变异；不含 Vision / Swift 编译 / OCR / 真实样本 / 外网 / 新依赖。

## 未接续（不宣称已能读扫描件）

真实 OCR 进程调用（Swift Vision 启动）、真实样本读取、上传与业务映射接线均未接续；`needs_review` 落到现有业务链不在本层承诺；接线前未映射不能自动消费为后继门禁。

## 后果

- 正向：把“离线纯响应→OcrResult”与真实识别链路解耦，可用合成数据验证坐标翻转、原文保留与失败关闭语义。
- 反向：本层不解决真实图像获取、真实模型版本溯源、字段识别与落库；这些留待后续具体批准。
