# 0018 — 受控 runner 契约与纯假 runner

- 状态：已批准（R4 合同 v1.1 + Codex 实施解释 v1，2026-10-22）
- 关联：R1 `decode_vision_response`、R2 `normalize_vision_probe_response`、`OcrTransport` 协议

## 背景
R1/R2 已落地，但 R1 的 `OcrTransport` 协议仅被测试 `FakeTransport` 满足，真实进程桥接（G2）缺失。
本 ADR 仅定稿"受控 runner 接口 + 纯假 runner"的最小单元：把"一次调用 + 超时/取消/错误/输出上限"
语义显式契约化，且**不**默认捆绑真实 subprocess / compile / Vision。

## 决策
1. 三层职责分离：注入 `Runner` Protocol（`run(req)->RunnerResult`）、纯 `FakeRunner`（实现 `run`，
   无进程、确定性、同源合成夹具预制规范 JSON bytes）、`ControlledTransport`（实现 `OcrTransport.extract`，
   构造 request、单次调 runner、严格校验 rc/两字节上限/UTF8/JSON/顶层 Mapping 后返回 R1 规范 mapping）。
2. `RunnerResult` 唯一形态：`rc:int` / `stdout:bytes` / `stderr:bytes`；严格拒 bool rc / 非 bytes /
   未知类型；解析只在 `ControlledTransport`；每次解析新建对象，无共享可变缓存。
3. `ControlledTransport.extract` 在调用 runner **之前**严格校验 page（非法 page → 零次 runner 调用）。
4. 取消/超时是 `FakeRunner` 状态模拟（`RunnerTimeout`/`RunnerCancelled`），非真实 wait/census 证明；
   transport 统一映射为 `transport_failure` 且 `from None` 脱敏。
5. UTF8/JSON 错（含 `RecursionError`）统一脱敏 `TransportError`；JSON 合法但 schema/status 错留 R1 判定。
6. 不经真实几何证明不产生成功业务结果；合成几何不生成真实授权。

## 后果
- 新增三文件：`src/infrastructure/ocr/controlled_runner.py`、`tests/contract/test_controlled_runner.py`、
  `docs/adr/0018-受控runner契约与纯假runner.md`。
- 默认注入/Synthetic/上传守卫/业务 mapper 不变；不接真实子进程 IO / Vision / 私有样本 / 外网。
- 真实 `RealRunner` 受控进程实现、真实几何证据机制为后续独立批准批次。

## 验证
隔离合成定向测试（pytest，含 R1 回归）、ruff、mypy（项目 strict）、两项代码变异（M1 删 rc 拒绝、
M2 删 stdout 长度检查）最终恢复 green 与 SHA；同字节落源 3 新 / 0 改 / 0 删 → `freeze152 + 3 = 155`。
