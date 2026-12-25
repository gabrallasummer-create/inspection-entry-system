# ADR 0017 — 真实 Vision 响应规范化与几何证据

## 状态
已批准（R2 v1.4 合同 + 实施解释 v1，用户具体批准单 v1）。仅离线 / 合成，不含真实 Vision、子进程、私有样本、网络、新依赖。

## 背景
R1 适配器（`vision_response_adapter.py`）消费一个**已规范**的 schema-1 响应：含 `schema/status/page_no/width/height/bbox_space/orientation/observations`。真实探针（`probe.swift` recognise 模式）输出的**原始 probe 形状**却缺 `bbox_space` 与 `page_no`，且 `orientation` 为描述串（`"up; pre-oriented pixels only"`）。需要一个纯函数把原始 probe 形状整形为适配器可消费的 dict，并把“几何前提（ORIG 左下归一化、像素已正立）是否已确立”作为显式、可审查的边界。

## 决策
1. **纯函数、无 IO**：`normalize_vision_probe_response(raw, page, *, evidence)` 只做整形与调用 `decode_vision_response`，不调用 Vision、不 spawn、不读文件、不接生产 transport。
2. **透传失败、不洗成功**：`raw` 的 `schema/status/width/height/observations` **原样透传**，交由 R1 严格校验。探针 `status="FAIL"`、非 int schema、非法 bbox 等均保留拒绝；绝不硬编码 `schema/status`，绝不把非 list `observations` 转 `[]`。仅显式合法空 `[]` 才空白成功。
3. **几何证据严格类型守卫**：`GeometryEvidence` 为离线合成专用结构；
   - 先用 `type(evidence) is GeometryEvidence` 严格判断（拒绝鸭子对象、子类、任意自报 `establishes()` 者），**先判型再调方法**；
   - `source` 严格等于 `"synthetic_fixture"`；`fixture_id` 严格非空 `str`（纯空白拒绝）；`asserts_orig`/`asserts_up` 须为真实 `bool`（`is True`，整数 truthy 拒绝）；
   - 仅当严格确立时置 `bbox_space="ORIG"`/`orientation="up"`，否则统一 `VisionAdapterSpaceError`（reason 复用 `bbox_space_unsupported`），不产生 `suspended`。
4. **不发明生产可信入口**：此证据仅是离线合成夹具标记，**不是真实几何证据、不是生产授权**；真实几何证据机制另批。
5. **业务映射不动**：检验项目业务字段（`field_n`/`item_code`）映射继续挂起，本模块不生成、不接续。

## 后果
- 复用 R1 既有 25+ 契约断言（组合 `pytest` 同时跑 R1 与新测试），无需重跑项目 full。
- 两项代码变异（删几何守卫 M1、observations 恒置 `[]` M2）证明守卫/映射有效，变异仅接受行为红。
- 真实 Vision 执行、私有样本、上传 / API 仍分列另批。

## 合规边界
无 full、无真实 Vision / Swift 编译、无被测函数子进程、无私有样本输入、无外网、无新依赖、无上传 / API 接线。自动核查暂停至落源阶段。
