# ADR 0030：OCR 提供方 Paddle 与 Tencent 边界

## 背景

M3 需要可本地注入的 Paddle OCR 适配器，并明确 Tencent 云 OCR 尚未实现。项目不新增生产依赖，真实扫描件准确率没有实测证据。

## 备选

- 缺少 Paddle 时自动切换合成 mock。
- 缺少 Paddle 时显式报错，并允许注入本地 engine；Tencent 作为显式不可用的边界 stub。

## 结论

采用第二种方案。`PaddleOcrProvider` 只处理调用方已验证的内存页字节，永不解析 `image_ref` 为文件路径；engine 由调用方注入，默认加载器只尝试导入可选的 `paddleocr` 模块。未安装时给出明确 `RuntimeError`，不自动回退到 mock。Tencent 需显式启用云 OCR 才能构造，但 `extract()` 固定抛出 `NotImplementedError`，不发起网络请求。

## 代价与验证状态

部署方需自行在本地提供 PaddleOCR 可选模块，或注入兼容 engine；Tencent 不能用于生产识别。契约测试验证接口、坐标归一化、路由和失败边界。真实扫描件准确率、Paddle 环境行为及 Tencent 服务均未验证。
