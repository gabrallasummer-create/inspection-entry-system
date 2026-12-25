# ADR 0019：Vision 输入按页字节绑定

状态：step-16 实施，待 Muse 审核。

背景：HTTP 图片/PDF入口传入的是合成身份键，并非物理路径。摄入阶段已有通过 bundle 验证的不可变页面字节；旧 Vision 回调却直接 open(image_ref)，同时把 runner 暂存根误当潜在文件根。路径核查已由 Muse 在 step-15 审核通过。

备选：一是从落盘 orig 相对路径建立新映射，再通过目录 FD 与禁止符号链接的同 FD 读取；二是直接绑定已有 bundle 页字节。前者需要新存储读能力、根身份和竞态处理，会增加本步范围。

结论：采用第二种。增加可选 PageBytesOcrProvider 端口，原 OcrProvider 不变。摄入仅对声明该能力的 provider 传 bundle.page.data，保留原 image_ref 身份语义；普通 mock 仍走 extract(page)。真实 Vision 装配为 BoundBytesOcrProvider，每页以不可变 bytes 闭包构建独立 runner 和 adapter。回调只交字节，不查 key、不 open 输入文件、不使用 runner 根作图像根。未绑定、空/非bytes/超限输入明确失败，无回退。

代价：每页创建独立 runner；不复用旧 runner 的可变计数与状态，避免并发串页。端口增加纯类型声明及固定输入异常，无 IO/配置侵入 domain。没有改变几何、样本允许清单和 WPS 守卫。

边界：此决策关闭真实 OCR 输入中 image_ref 导致任意文件读取的路径；不改 LocalStorage 其他读写、二进制可执行文件校验，也不宣称解决存储写入竞态。测试用合成字节/桩验证输入绑定，不执行真实 OCR 或生产服务。PDF/图片在同一摄入提取阶段获得绑定，后续真实 OCR 准确率仍须独立受批准样本验证。
