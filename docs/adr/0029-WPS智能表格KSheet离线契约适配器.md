# ADR 0029：WPS 智能表格 KSheet 离线契约适配器

## 背景

M5-KSHEET-1 需要为 KDocs 智能表格提供与 `SheetAdapter` 一致的离线契约，并允许通过显式后端选择器装配。当前没有真实 KSheet 凭据或经验证的线上写回契约。

## 决策

新增 `KSheetAdapter`，只接受注入的 `httpx2.MockTransport`、HTTPS 白名单主机、显式请求头、窄文件/工作表目标 allowlist 与限流器。公开协议严格为列工作表、查行、追加、按行键更新；追加和按行键更新均以 `VIA_NATIVE_APPEND` 标记原生记录接口路径。选择器仅接受 `mock` 模式，ET 继续委托既有离线工厂。

## 代价与未验证项

此适配器不代表线上服务已验收。`developer.kdocs.cn` 的真实 schema 细节、OAuth 凭据与权限、真实追加/更新写回及读后验证均未验证；`VIA_NATIVE_APPEND` 仅说明本地契约选用记录追加路径。
