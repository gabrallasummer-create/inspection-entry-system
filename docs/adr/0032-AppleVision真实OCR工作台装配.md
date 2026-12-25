# ADR 0032 Apple Vision 真实 OCR 工作台装配

## 背景

本机 macOS 已编译并实测通过沙盒隔离的 Apple Vision Swift 探针（`src/infrastructure/ocr/vision_probe/probe.swift`），且 `src/api/deps.py` 已实现 `BoundBytesOcrProvider` 与 `VisionProbeRunner` 装配逻辑。此前 `src/api/main.py` 仅允许 `OCR_PROVIDER=mock`，且 `POST /api/v1/uploads` 强制要求上传图片命中合成夹具注册表。

## 备选与决定

1. **零新增依赖**：复用现有 `BoundBytesOcrProvider` / `VisionProbeRunner`，并在 `src/api/uploads.py` 使用纯标准库 `struct` 解析 PNG 像素尺寸（匹配 `VisionProbeRunner` 的 `text.png` + `decode_png_header` 契约），不引入 Pillow 或云 OCR SDK。
2. **启动期 fail-closed 校验**：将探针文件存在性与 SHA-256 校验提取为 `validate_vision_probe_binary`，在 `create_app()` 与 `build_ocr_provider()` 两处同时执行；`ocr_provider=vision` 时缺失或校验失败直接抛 `ValueError`/`RuntimeError` 拒绝启动，绝不静默回落 `mock`。
3. **双模式隔离**：
   - `OCR_PROVIDER=mock`：行为保持 100% 不变，未登记图片仍返回 `415 SYNTHETIC_FIXTURE_REQUIRED`。
   - `OCR_PROVIDER=vision`：仅由 `build_ocr_provider()` 显式向 `VisionProbeRunner` 传入 `allow_any_png=True`（默认 `False`，既有白名单/固定夹具契约保持不变），接受已登记合成页或受限真实 PNG 图片（单页上限 `8,000,000` 字节，尺寸 `<= 20,000` 且总像素 `<= 20,000,000`）；真实图片响应标记 `synthetic=false`，魔数不符或损坏文件头返回 `415 UNSUPPORTED_INPUT`，超限返回 `413 FILE_TOO_LARGE`。
4. **WPS 边界不变**：`WPS_MODE` 仍要求 `mock`，真实 WPS 写回/消息/目录同步另行接入。

## 代价与边界

- Apple Vision 探针仅在具备 macOS Vision 框架与 `swiftc` 的宿主机运行；Linux Docker 容器仍使用 `OCR_PROVIDER=mock`（或待选定并批准其他引擎）。
- 真实手写扫描件识别准确率仍须以人工逐字段标注样本集为准，所有低置信或未确定字段保持人工复核门禁。
