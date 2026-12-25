"""M4-a2 判定接入层：编排服务 + 输入投影纯函数。

依据：`docs/reports/M4-a2-WorkBuddy实施范围.md` §4 / §5 / §12 / §13 / §14 / §15；
决策记录：`docs/adr/0004-判定接入层.md`。

本模块**不做判定** —— 判定本身在 `src.domain.judgment`（M4-a1 已封存，本单元零改动）。
本模块只回答三件「内核故意不管」的事：

1. **选版本**（§4）：按「型号 + 检测日期」选出唯一生效标准版本；
2. **投影**（§5）：把持久化的 `ExtractedField` 行变成内核要的 `Measurement`；
3. **编排**（§7 / §9 / §15）：调内核、处理三类阻断、两列聚合、落库与幂等。

纯函数与 IO 严格分离（照 `ingestion_service.map_extracted_field` 的先例：映射只造对象、
不碰 session）：本模块导出的五个纯函数 —— `record_key_of` / `project_measurement` /
`missing_reading_measurement` / `duplicate_record_keys` / `formula_environment` ——
**不接 session、不读时钟、不读配置**；`JudgmentService.run_batch` 是唯一的 IO 入口，
按 §15 的三段式走（读事务 → 纯计算 → 写事务）。

三条本模块必须守住的红线：

* **不静默降级**：三类阻断各走各的稳定码，禁止 `except: pass`、禁止降级成 `NOT_JUDGED`、
  禁止舍入后重算（§7）。
* **不猜**：读数 ↔ 标准项的映射由调用方注入（N-7），缺省为空 ⇒ 全项 `NOT_JUDGED`；
  单位与策略由构造注入，模块内不读配置、不 `import os`。
* **先判重再判定**（§13.2）：顺序是硬约束，反了会让「重复录入」被显示成「低置信未确认」。

**一处对范围文档 §7 的如实偏离（本模块不写 `ScanBatch`）**：§7 说三类阻断要落
`ScanBatch.failed_stage` / `failure_reason`。本服务**不写**这两列，理由是
`scan_batch` 的控制态由 ingestion 用 `attempt_token` 做 CAS 独占（N-1 已把判定拆成独立
事务，它不持有那个 token）；跨服务去改同一行会破坏 `cas_status` 的语义，并造成
「抽取流水线」与「判定」两个所有者抢同一行。因此阻断时本模块**只**返回 `blocked_code`，
由 API 层翻成 HTTP 错误。

**首轮返修对本段 §7 纪律的收紧（口径变更，必须连着读）**：原纪律「阻断 ⇒ judgment 表
零写入」**仍然适用于 `judgment_record` / `judgment_item`** —— 不产出任何结论行；
但**新增的 `judgment_run` 审计行必须写**（`status="blocked"` + `blocked_code` +
`blocked_detail`），否则阻断现场无法重建。结论行与审计行的区别在于：前者是「判出了什么」，
后者是「这次跑没跑成、为什么」。

首轮返修修掉的五个缺陷（各有一条常驻用例钉在
`tests/unit/test_judgment_access_rework_r1.py`）：

* **P1-1** `formula_environment` 曾把带限定符 / 带不确定度的读数当精确标量供给公式，
  并静默取「同一 `item_code` 的第一条」；现补到**七条**不可信判据（见该函数）。
* **P1-2** `record_key_of` 的**优先分支原先缺页身份**（`g:g|r:1`），与「回落分支有页身份」
  相反 ⇒ 跨页同组同记录塌缩成一个 key；现两个分支都含 `page_no`。
* **P1-3** 幂等身份原先只比记录条数；现必须绑定 `input_digest`（输入摘要）。
* **P1-4** `_persist` 曾把所有 `SQLAlchemyError` 吞成「已复用」；现只有**确认的幂等
  唯一键冲突**才算复用，其余一律 `BLOCK_PERSIST_FAILED`。
* **P2** `SpecCodecError` 曾从标准读取 / 解码边界逃逸；现统一转成 `SPEC_MISSING` 阻断。

**第二轮返修修掉的三处（原子回滚）与一处（运行现场重建）**：

* **R2-1 成功路径的原子性**：审计行与结论行并进**同一个事务**（由 `_persist` 同一次
  `commit()` 落定）。修法前结论行先提交、审计行后写 ⇒ 审计写失败时结论已生效，错误
  处理却再补一枚 `status="blocked"` / `record_count=0` 的审计行，描述一个其实已经落库
  成功的运行。拆出的 `_run_row_values`（只造值、不提交）让两条路径共用同一份列口径。
* **R2-2** `_finish_blocked` 曾吞掉 `_write_run_row` 的返回值 ⇒ 「阻断也要留痕」没有
  执行保障。现在阻断路径**必须检查**返回值，失败给独立稳定码 `BLOCK_AUDIT_WRITE_FAILED`
  （**不**复用 `PERSIST_FAILED`：后者是「重跑即自愈」，本码是「重跑补不回」）。
* **R2-3** `_write_run_row` 的存在性判断曾只按主键 `id` 过滤 ⇒ 跨批次同 token 时走到
  带 `batch_id` 条件的 UPDATE、打到 0 行、commit 照样成功 —— 一次**静默空写**。现已补
  上 `batch_id` 条件。
* **R2-4 运行现场重建**：`judgment_run` 新增 `input_snapshot` 列（规范化输入文本本身），
  `input_digest` 只是它的摘要。原先表上唯一与输入相关的列是那枚**单向**哈希 ⇒ 只能
  校验、不能恢复 ⇒ 「从库里重建当时的输入」做不出来。`input_digest_of` 因此拆成
  `_canonical_input_of`（造文本）+ `input_digest_of`（算摘要）两个纯函数。成功路径与
  阻断路径**两个写侧调用点都要传**快照。

**第五轮返修（②）补上的一道归属闸门**：`_plan_items` 原有两道闸门各自只测一种症状
（多源拼装 / 同项碰撞），**都没覆盖最平常的那一种形状** —— 归属未定的一组读数里
有 ≥2 个不同检测项、各自一条、既不碰撞也不拼公式。此时 §12 的回落分支照旧把整页
当作一条记录，于是**两条物理记录的读数被静默并进同一条结论**。现加闸门三
（`cause=page_fallback`）：归属未定 + 组内出现 ≥2 个标准里有的 `item_code` ⇒ 阻断。
**不新增阻断码**，仍走 `RECORD_OWNERSHIP_UNRESOLVED`，处置动作与另两道闸门相同
（把 `group_key` / `record_no` 填上）。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any, NamedTuple
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from src.application.audit_service import AuditEvent, AuditService
from src.application.spec_codec import (
    CriterionPayload,
    SpecCodecError,
    criterion_digest,
    decode_criterion,
    encode_criterion,
)
from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.extraction.validation import ANOMALY_DUPLICATE_FIELD
from src.domain.judgment.engine import (
    BatchJudgment,
    InputPrecisionError,
    RecordJudgment,
    evaluate_or_raise,
    rollup_batch,
    rollup_record,
)
from src.domain.judgment.types import (
    DUPLICATE_RECORD,
    CompareTarget,
    ExceptionType,
    FormulaCriterion,
    Interval,
    Judgment,
    JudgmentPolicy,
    JudgmentType,
    Measurement,
    QualityStatus,
    RuleStatus,
    Severity,
    SpecItem,
    SpecNotFoundError,
    StandardKind,
    WorkflowStatus,
    policy_digest,
)
from src.domain.judgment.versioning import (
    SpecVersion,
    SpecVersionStatus,
    select_by_exact_version,
    select_spec_version,
)
from src.infrastructure.db import judgment_tables as _judgment_tables
from src.infrastructure.db.extraction_tables import (
    ExtractedField as OrmExtractedField,
)
from src.infrastructure.db.extraction_tables import ScanBatch, ScanDocument, ScanPage
from src.infrastructure.db.judgment_tables import (
    JudgmentItem as JudgmentItemRow,
)
from src.infrastructure.db.judgment_tables import (
    JudgmentRecord as JudgmentRecordRow,
)
from src.infrastructure.db.judgment_tables import (
    SpecItem as SpecItemRow,
)
from src.infrastructure.db.judgment_tables import (
    SpecVersion as SpecVersionRow,
)

__all__: tuple[str, ...] = (
    "BLOCK_AUDIT_WRITE_FAILED",
    "BLOCK_BATCH_NOT_FOUND",
    "BLOCK_INPUT_PRECISION_EXCEEDED",
    "BLOCK_PERSIST_FAILED",
    "BLOCK_READING_FIELD_NAME_MISSING",
    "BLOCK_RECORD_OWNERSHIP_UNRESOLVED",
    "BLOCK_SPEC_MISSING",
    "BLOCK_SPEC_VERSION_AMBIGUOUS",
    "BLOCK_SPEC_VERSION_NOT_FOUND",
    "JudgmentRunOutcome",
    "JudgmentService",
    "Reading",
    "duplicate_record_keys",
    "formula_environment",
    "input_digest_of",
    "missing_reading_measurement",
    "project_measurement",
    "record_key_of",
    "spec_digest_of",
)


# --------------------------------------------------------------------------- #
# §7 三类阻断的稳定码（API 层据此翻 HTTP，不得塌缩成通用 400）                  #
# --------------------------------------------------------------------------- #

#: 批次不存在。HTTP 语义（404）由 API 层决定，服务侧只负责把它说清楚。
BLOCK_BATCH_NOT_FOUND = "BATCH_NOT_FOUND"
#: 缺标准（0 条 / >1 条 `SpecItem` 命中）⇒ 409。
BLOCK_SPEC_MISSING = "SPEC_MISSING"
#: 版本未命中 / 歧义 / 检测日期缺失 / 型号绑定不可用 ⇒ 409（N-5 与缺标准同通道）。
BLOCK_SPEC_VERSION_NOT_FOUND = "SPEC_VERSION_NOT_FOUND"
BLOCK_SPEC_VERSION_AMBIGUOUS = "SPEC_VERSION_AMBIGUOUS"
#: 输入位数越界 ⇒ 422。
BLOCK_INPUT_PRECISION_EXCEEDED = "INPUT_PRECISION_EXCEEDED"

#: §5.1 的第四条阻断（**不属于** §7 的三类）：读数的 `field_name` 为 NULL ⇒ 无从映射
#: ⇒ 整批阻断（明令不得填 `"unknown"` 等占位串）。建议与 `SPEC_MISSING` 同通道（409）。
#: 它是本模块如实实现 §5.1 的产物：把它折叠成三类中的任何一类都会说错原因。
BLOCK_READING_FIELD_NAME_MISSING = "READING_FIELD_NAME_MISSING"

#: 首轮返修新增的第五条阻断：**落库失败**（表缺失 / 连接失败 / 非幂等的约束错误）。
#:
#: 为什么必须单独一个码：`_persist` 原先 `except SQLAlchemyError: return True`，把
#: 「一行都没写进去」报告成「已复用」（`reused=True` + 一个算出来的 PASS）。调用方
#: 无从分辨，前端会显示一次**根本没有发生**的合格判定。失败就是失败。
BLOCK_PERSIST_FAILED = "PERSIST_FAILED"

#: 第二轮返修新增：**审计行（``judgment_run``）没写下去**。
#:
#: 与 ``BLOCK_PERSIST_FAILED`` 的分界（**不许复用后者**，这是本码存在的全部理由）：
#:
#: * ``PERSIST_FAILED`` 说的是「**结论**没落库，本次判定未生效」—— 处置是**重跑一次**，
#:   重跑会重新计算并重新落库，问题自愈；
#: * 本码说的是「**审计**没落库 ⇒ 这次运行**毫无留痕**」—— 结论落没落库是另一回事，
#:   但「当时喂进去的是什么、为什么没出结论」从库里**永远**查不出来了。处置是
#:   **先修审计表**，重跑**补不回**已经丢掉的那次现场。
#:
#: 两者合成一个码的后果：运维看到 500 只会无脑重跑，而重跑在本例中恰恰无效 —— 它既不
#: 能补回丢掉的现场，还会让「审计表坏了」这个真故障一直藏在「偶发 500」里。
#:
#: 通道号选 **500**：两者同为「服务端写失败」（不是调用方输入的问题，与 409 那几条
#: 分属两个通道），区分靠**码**而不是靠状态码。
BLOCK_AUDIT_WRITE_FAILED = "AUDIT_WRITE_FAILED"

#: 第二轮缺陷 4-B / 第四轮缺陷 ①：**记录归属无从判定** ⇒ 整批阻断（409，与「数据形状类」
#: 阻断同通道）。**只有这一个码**，两种成因共用（用 `detail` 里的 `cause=` 区分）。
#:
#: 前提（两个成因共享）：该记录组由 §12 的**回落分支** `p:{page_no}` 形成（即
#: `group_key` / `record_no` 至少一列为 `None`）。归属四列一旦被上游填上 ⇒ 走优先分支 ⇒
#: 本码**自动不再触发**（与 4-A 的口径衔接：4-A 是「四列恒为 None」这个**已披露但未填补
#: 的数据缺口**，本次不动）。
#:
#: 成因一 `cause=collision`（4-B 原判据）：同组内同一 `item_code` 被两条及以上读数映射。
#: 为什么不继续「取第一条」：`_plan_items` 原先对同码第二条用 `setdefault` 静默丢弃
#: ⇒ 越界那条读数**从未进入判定**，批次却被聚合成「全合格」。把漏判显示成合格，
#: 正是本文件头「不静默降级 / 不猜」禁止的那一类。
#:
#: 成因二 `cause=multi_source`（第四轮 ① 新增，见 `_multi_source_items` 的 docstring）：
#: 任一待判标准项**需要 ≥2 条不同读数**（典型是 FORMULA 的变量解析到 ≥2 个不同
#: `item_code`）。**无碰撞 ≠ 归属可靠** —— 碰撞只测「同一检测项有两条读数」这一种症状；
#: 若一页上其实是两条物理记录、各自贡献**不同**的字段，就永远不会碰撞，而回落分支照样
#: 把它们当同一条记录 ⇒ 两条不同记录的读数被拼进同一个公式，算出一个看着合理、实则
#: 编造的值并据此判为合格。所以这里**不再等碰撞发生**：只要「这一项要靠 ≥2 条读数才
#: 能算」且归属未定，一律阻断。
BLOCK_RECORD_OWNERSHIP_UNRESOLVED = "RECORD_OWNERSHIP_UNRESOLVED"

#: domain 的 reason_code 是小写（`SPEC_VERSION_NOT_FOUND == "spec_version_not_found"`），
#: §7 的稳定码是大写。**选择在这里统一翻成大写**：阻断码是给 API 层与前端的稳定契约，
#: 一条通道两种大小写等于两个码；翻一次、翻一处，比让每个调用方各自 `.upper()` 安全。
_BLOCK_CODES_BY_REASON: Mapping[str, str] = {
    "spec_version_not_found": BLOCK_SPEC_VERSION_NOT_FOUND,
    "spec_version_ambiguous": BLOCK_SPEC_VERSION_AMBIGUOUS,
}

#: 为「标准里根本没有这个 `item_code`」的读数补一个探针用的标准来源。
#: 该码在标准里一条都没有 ⇒ 换成任何 `StandardKind` 都是 0 命中 ⇒ 同样是
#: `SpecNotFoundError`。所以这里**不是**猜测，只是给 `evaluate_or_raise` 一个入参。
_PROBE_STANDARD_KINDS: tuple[StandardKind, ...] = (StandardKind.CUSTOMER,)

# --------------------------------------------------------------------------- #
# 并发建表期的 schema 探针（**显式声明，不是静默降级**）                        #
# --------------------------------------------------------------------------- #
#
# 首轮返修与「judgment_run 新表 + judgment_record.input_digest 新列」由两路 worker
# 并发推进。本模块在**导入时**探测它们是否已落地：
#
# * 列 / 表**已**落地 ⇒ 摘要进唯一键、审计行照写，P1-3 完整生效；
# * 列 / 表**未**落地 ⇒ 退回到四列身份、不写审计行，其余修复照常生效。
#
# 这不是 `except: pass`：退回分支是**显式分支**，`_persist` 的失败分类（P1-4）在任何
# 一种情形下都一样严格。「待 schema 落地」的那一半功能在报告里逐条标注。

#: `judgment_record.input_digest` 是否已落地（P1-3 的幂等身份第五列）。
_HAS_RECORD_INPUT_DIGEST: bool = hasattr(JudgmentRecordRow, "input_digest")

#: `judgment_run` 表是否已落地（§7 收紧后的审计行载体）；未落地时为 `None`。
_JUDGMENT_RUN_ROW: Any = getattr(_judgment_tables, "JudgmentRun", None)

#: `judgment_run.input_snapshot` 是否已落地（第二轮返修：输入快照列）。
#:
#: 与 `_HAS_RECORD_INPUT_DIGEST` 同一个套路：ORM 声明与库不同步时（迁移还没跑到），
#: 往一个不存在的列里 insert 会把整段写事务炸掉 —— 而那段事务里还有结论行。所以这里
#: 显式探测，缺列就**不写这一列**，其余照常。
_HAS_RUN_INPUT_SNAPSHOT: bool = _JUDGMENT_RUN_ROW is not None and hasattr(
    _JUDGMENT_RUN_ROW, "input_snapshot"
)

#: `judgment_run.context_snapshot` 是否已落地（第四轮返修：判定语境快照列）。
#:
#: 与上面两个同一个套路，也同一个理由：ORM 声明与库不同步时（迁移还没跑到），往一个
#: 不存在的列里 insert 会把整段写事务炸掉 —— 而成功路径那段事务里还有结论行，阻断
#: 路径那段还要靠审计行留痕。所以显式探测，缺列就**不写这一列**，其余照常。
_HAS_RUN_CONTEXT_SNAPSHOT: bool = _JUDGMENT_RUN_ROW is not None and hasattr(
    _JUDGMENT_RUN_ROW, "context_snapshot"
)


class Reading(NamedTuple):
    """一条读数的行投影：`extracted_field` join `scan_page` 之后的纯数据。

    为什么是 NamedTuple 而不是直接把 ORM 行递进去：§5 的投影口径必须能被**不连库**的
    用例逐条钉死，而 ORM 行带 session 身份与延迟加载，既不好构造也不好比较。
    字段逐一对应 `ExtractedField` 的语义列（不含 bbox / provider 等证据列 —— 判定不消费
    它们），外加 join 出来的 `page_no`：它是 §12 记录分组的关键维度，而它**不在**
    `extracted_field` 里（范围文档 §5.3 第 3 条）。

    `normalized_value` / `value_uncertainty` 一律是 `str(Decimal)` 文本（库里就是这么存的，
    `extraction_tables.py:184` 「never via float」），**不是**原始文本片段。
    """

    page_no: int
    field_name: str
    raw_text: str
    normalized_value: str | None
    unit: str | None
    value_qualifier: str
    value_uncertainty: str | None
    uncertainty_invalid: bool
    needs_review: bool
    review_reasons: tuple[str, ...]
    group_key: str | None
    record_no: int | None


# --------------------------------------------------------------------------- #
# §12 记录分组（**这是 a2 引入的口径，不是从库里读出来的**）                     #
# --------------------------------------------------------------------------- #


def record_key_of(*, group_key: str | None, record_no: int | None, page_no: int) -> str:
    """两级优先：`(group_key, record_no)` 齐 ⇒ 用它；否则回落「一页一条记录」。

    两个分支**都必须含页身份**（首轮返修 P1-2 修掉的缺陷）：优先分支原先返回
    `g:{group_key}|r:{record_no}`，**不含页号** ⇒ 第 1 页与第 2 页的「组 g / 记录 1」
    塌缩成同一个 key `g:g|r:1`；而回落分支 `p:{page_no}` 反而**有**页身份 —— 两级
    优先里重要的那一级反而更松。判重键 `(page_no, group_key, record_no, field_name)`
    含页 ⇒ 跨页不会被判重，`_plan_items` 又取第一条 ⇒ 一条完整的漏判路径：两页的
    读数并成一条记录，第二页的读数**根本没被判**。

    **诚实声明（保留，且与修复不冲突）**：本仓生产数据里 `group_key` / `record_no` /
    `row_no` / `col_no` **从未被赋值**（唯一构造点 `map_tokens_to_fields` 根本不传这
    四列，实测 `docs/reports/evidence/m3-a3/fields.json` 200 条全为 `null`）⇒ **当前
    100% 落到回落分支**，实测口径就是「一页一条记录」。这不是从库里读出来的事实，是
    a2 在数据缺口下**定的口径**（ADR 0004 §2.4）；四列一旦被填充，优先分支**自动生效、
    无需改本函数**。回落分支与 M3 的设计意图（一页可含多条记录）**不符**，是务实选择
    而非终局 —— **披露不等于修复**：上面那段跨页塌缩是**缺陷**，已修；这段数据缺口是
    **未填补的事实**，仍然成立。

    回落分支的产物**不得**出现字符串 `"None"`：`str(None)` 是一个不区分对象的哨兵串，
    把它拼进 key 会让**所有**回落的读数塌缩成同一个身份。

    `row_no` / `col_no` **不参与**分组（M3 口径：它们只用于溯源定位，不参与身份）。
    """
    if group_key is not None and record_no is not None:
        return f"p:{page_no}|g:{group_key}|r:{record_no}"
    return f"p:{page_no}"


# --------------------------------------------------------------------------- #
# §5.1 输入投影                                                                #
# --------------------------------------------------------------------------- #


def project_measurement(reading: Reading, *, item_code: str) -> Measurement:
    """把一条读数投影成 `Measurement`；**不筛选、不归一化、不折叠单位**。

    三条刻意「不做」的事，做了都会丢事实：

    * `field_name` 用 **`item_code`**（不是 `reading.field_name`）：记录里要能看出
      这条判定对应的是哪个**检测项**；`field_name` 是抽取侧合成的 `field_{i}`
      （现状 §2 第 7 条），带进去看不出是什么。
    * `raw_text` **原样**：ENUM / BOOLEAN 的归一化由内核 `normalize_token` 做，这里先
      归一等于替内核决定口径。
    * `unit` **不折叠**：换算到规范单位是 `convert` / `canonical_unit` 的职责，
      折叠两次会错。

    坑 1（§5.3）：`normalized_value is None` 时 `numeric` **仍然非 None**，只是
    `value=None` —— 「没有数值」与「没有数值对象」是两种输入，后者会让内核第 1 步判
    `result_missing` 时说不清缺的是什么。反过来，**不得**因为 `value_qualifier == "none"`
    就当它有值：该列在不可解析时**照样写着** `"none"`，判「有没有数值」只能看
    `normalized_value`。

    坑 2：`Decimal` 一律由**源文本**构造（`Decimal(str)`），**禁止** `Decimal(float)` ——
    `Decimal("0.1")` 与 `Decimal(0.1)` 是两个值，后者是二进制近似。

    `needs_review` / `review_reasons` **原样**带出、**不得**过滤：裁不裁是内核第 0 步的
    事；这里提前过滤会让重复录入被显示成「低置信未确认」而不是「重复，转查重」（§13.2）。

    Raises:
        ValueError: `value_qualifier` 无法映射到 `Qualifier`（**不**静默当 `NONE`）。
        decimal.InvalidOperation: 库里的 `normalized_value` / `value_uncertainty` 不是
            合法十进制文本（该列恒由 `str(Decimal)` 写入，出现即数据损坏，必须显式炸开
            而不是补 0 —— 与「不静默猜测」同一条红线）。
    """
    numeric = NumericValue(
        raw_text=reading.raw_text,
        value=None if reading.normalized_value is None else Decimal(reading.normalized_value),
        unit=reading.unit,
        # 无兜底：无法映射 ⇒ ValueError。静默当 NONE 会把「<0.05」读成「0.05」。
        qualifier=Qualifier(reading.value_qualifier),
        uncertainty=(
            None if reading.value_uncertainty is None else Decimal(reading.value_uncertainty)
        ),
        uncertainty_invalid=reading.uncertainty_invalid,
    )
    return Measurement(
        field_name=item_code,
        raw_text=reading.raw_text,
        numeric=numeric,
        needs_review=reading.needs_review,
        review_reasons=reading.review_reasons,
    )


def missing_reading_measurement(*, item_code: str) -> Measurement:
    """标准里有、读数没有 ⇒ 一条 `numeric=None` 的 `Measurement`。

    **不得**跳过该项：跳过 = 该检测项从记录里消失 = 批次被聚合成「全合格」（§13.1）。
    内核第 1 步会给它 `NOT_JUDGED / result_missing`，判定结果里因此看得见缺的是哪一项。

    同样 **不得**填 0 / 空串：纸面空白不是 0。
    """
    return Measurement(field_name=item_code, raw_text="", numeric=None)


# --------------------------------------------------------------------------- #
# §13.2 判重（**先判重，再判定**）                                              #
# --------------------------------------------------------------------------- #


def duplicate_record_keys(readings: Sequence[Reading]) -> frozenset[str]:
    """出现过重复的那些 `record_key`；无重复 ⇒ 空 `frozenset`。

    判据沿用 `src/domain/extraction/validation.py:201` 的**同一个键**
    `(page_no, group_key, record_no, field_name)` —— 同页 + 同逻辑记录 + 同字段名。
    **不另立**判据：两处判据不一致时，「抽取说重复」与「判定说不重复」会同时成立且
    无人察觉。

    `group_key` 可能为 `None`：键里用元组**原样容纳** `None`，**不**把它归一化成哨兵串
    —— 归一化会让「没填组」与「填了一个叫 `<none>` 的组」混成一个含义。

    返回值是**记录键**而不是字段键：重复是记录级的处置（`rollup_record(duplicate=True)`），
    出参要落在记录上。
    """
    seen: set[tuple[int, str | None, int | None, str]] = set()
    duplicated: set[str] = set()
    for item in readings:
        ownership = (item.page_no, item.group_key, item.record_no, item.field_name)
        if ownership in seen:
            duplicated.add(
                record_key_of(
                    group_key=item.group_key, record_no=item.record_no, page_no=item.page_no
                )
            )
        seen.add(ownership)
    return frozenset(duplicated)


# --------------------------------------------------------------------------- #
# §14 FORMULA 变量供给的可信性                                                 #
# --------------------------------------------------------------------------- #


def formula_environment(
    readings: Sequence[Reading],
    *,
    declared: tuple[str, ...],
    field_item_map: Mapping[str, str],
) -> Mapping[str, Decimal]:
    """FORMULA 的变量环境 = **声明 ∩ 供给**（N-6 + §14）。

    供给空间 = **同一记录内**的 `item_code → Decimal`（跨记录 / 跨页**不供**：一条记录的
    结论不能依赖批次里其它记录，否则记录级可重现性没了）。`item_code` 由
    `field_item_map` 从 `field_name` 翻译而来；**缺映射 ⇒ 不供给**（N-7 fail-closed）。

    **七条**不可信判据，任一命中 ⇒ 该读数**不供给**（不是补 0）：

    1. `needs_review=True`（低置信未确认，不得进公式）；
    2. `normalized_value is None`（不可解析）；
    3. `uncertainty_invalid=True`（不确定度写了但用不了，读数语义存疑）；
    4. `review_reasons` 含 `duplicate_field`（重复录入，多出来的一份不能参与结论）；
    5. `value_qualifier` 不是 `Qualifier.NONE`（`<` / `<=` / `>` / `>=` ⇒ 这是个**界限**
       不是个值；「>1」不等于 1）。**无法解析**的限定符串同样算「带限定符」（fail-closed）；
    6. `value_uncertainty` 有值（非 `None` 且非空串 ⇒ `1±2` 不是精确标量 1）。注意第 3 条
       管的是「写了不确定度但**用不了**」，第 6 条管的是「不确定度**写了且有效**」——
       补上第 6 条之前，「1±2」会被当成 1 供给；
    7. 同一个 `item_code` 被**两条及以上**读数映射 ⇒ **该变量整条不供给**（歧义 ⇒ 不可信）。
       不取第一条、不取最后一条、不抛异常：取第一条等于替数据决定「这份是对的」。

       **第 7 条的计数发生在第 1–6 条过滤之前**（第二轮缺陷 5 修掉的缺陷）：先过滤后计数，
       数的是「剩几条可信的」，于是「一条带 `<` + 一条干净」只剩一条可信 ⇒ 被当成无歧义
       ⇒ 供给了那条干净的，内核据此算出 `PASS`。但那两条**确实**是同一个变量的两份不同
       说法 —— 「一可信一不可信」与「两条都可信」同样是歧义。
       连带外溢：一条 `needs_review=True` + 一条干净，也因此变成不供给（「低置信未确认」
       本身就是一份「这份可能不对」的说法）。这是同一条红线的正确延伸，不是过度收紧。

    接入层**不做区间公式计算** —— 带限定符 / 带不确定度的值怎么进公式，是标准与内核的
    口径问题；接入层只回答「这个数能不能当精确标量用」，答不了就**不供给**，缺变量交给
    内核报 `FORMULA_UNKNOWN_VARIABLE` ⇒ `NOT_JUDGED`。

    **「环境里没有这个键」与「这个键的值是 0」是两件极其不同的事**：缺键 ⇒ 内核报
    `FORMULA_UNKNOWN_VARIABLE` ⇒ `NOT_JUDGED`；补 0 ⇒ 公式拿假数算出结论。
    §14 明令禁止补 0 / 补空串 / 用上次的值兜底。

    返回值只含 `declared` 里出现过的名字：环境 = 声明 ∩ 供给，缺谁由内核报，不由应用层猜。
    """
    # 先按 `field_item_map` 数每个 `item_code` 有几条读数 —— **不论可信与否**。
    # 这一步必须在下面的六条判据之前：歧义是「有几份说法」，不是「有几份可信的说法」。
    mapped: dict[str, list[Reading]] = {}
    for item in readings:
        item_code = field_item_map.get(item.field_name)
        if item_code is None:
            continue
        mapped.setdefault(item_code, []).append(item)

    supply: dict[str, Decimal] = {}
    for item_code, items in mapped.items():
        if len(items) != 1:
            # 第 7 条：歧义 ⇒ 整条不供给。
            continue
        item = items[0]
        if item.needs_review:
            continue
        if item.normalized_value is None:
            continue
        if item.uncertainty_invalid:
            continue
        if ANOMALY_DUPLICATE_FIELD in item.review_reasons:
            continue
        if _carries_qualifier(item):
            continue
        if item.value_uncertainty:
            continue
        value = item.normalized_value
        if value is None:  # 上面已过滤，这一支只为让类型收窄
            continue
        supply[item_code] = Decimal(value)
    return {name: supply[name] for name in declared if name in supply}


def _carries_qualifier(reading: Reading) -> bool:
    """这条读数是否带限定符（`<` / `<=` / `>` / `>=`）；**无法解析也算带**。

    解析不出来时**不**当 `NONE`：该列恒由抽取侧写入，读不出值意味着这行数据已经损坏，
    把它当精确标量供给公式是「静默猜测」（§14 明令禁止）。只有逐字 `none` 才是精确值。
    """
    try:
        return Qualifier(reading.value_qualifier) is not Qualifier.NONE
    except ValueError:
        return True


# --------------------------------------------------------------------------- #
# §15.3 幂等身份的输入摘要（P1-3）                                              #
# --------------------------------------------------------------------------- #


def _wrap_text(text: str) -> str:
    """`<长度>:<文本>`（照 `spec_codec._render_entries` 的既有写法）。

    为什么不用 JSON：JSON 的序列化口径（键序 / 转义 / 数字形态）会随库版本与入参类型漂移，
    而幂等身份要求「同一组输入、任何时刻、任何进程」算出同一个串。长度前缀是**自定界**的，
    值里出现 `=` / 冒号 / 换行都伪造不出额外条目。
    """
    return f"{len(text)}:{text}"


def _render_scalar(value: object) -> str:
    """一个标量 → 带**类型字符**的串：类型变了 ⇒ 摘要必须变。

    只有长度前缀时，「文本 `'1'`」与「整数 `1`」会落到同一个串上；它们进了判定是两回事。
    """
    if value is None:
        return "n"
    if isinstance(value, bool):
        return "b1" if value else "b0"
    return f"s{value}"


def _render_tuple(values: Sequence[str]) -> str:
    """元组 → `<条数>` + 逐个长度前缀；**排序**后入串（顺序不是输入的一部分）。"""
    ordered = sorted(values)
    return f"t{len(ordered)}" + "".join(_wrap_text(_render_scalar(item)) for item in ordered)


def _render_entries(mapping: Mapping[str, str]) -> str:
    """`<条目数>\\n<条目…>`，每条目 `<键长度>:<键>=<值长度>:<值>`；键走 `sorted`。

    与 `spec_codec._render_entries` 同形：条目数前缀让「空」与「非空」不可能混淆。
    """
    if not mapping:
        return "0"
    entries = "\n".join(
        f"{len(key)}:{key}={len(text)}:{text}" for key, text in sorted(mapping.items())
    )
    return f"{len(mapping)}\n{entries}"


def _reading_entries(reading: Reading) -> Mapping[str, str]:
    """一条读数的**全部**判定输入维度；漏一维就有一条「改了输入仍被判复用」的漏判路径。"""
    return {
        "page_no": _render_scalar(reading.page_no),
        "field_name": _render_scalar(reading.field_name),
        "raw_text": _render_scalar(reading.raw_text),
        "normalized_value": _render_scalar(reading.normalized_value),
        "unit": _render_scalar(reading.unit),
        "value_qualifier": _render_scalar(reading.value_qualifier),
        "value_uncertainty": _render_scalar(reading.value_uncertainty),
        "uncertainty_invalid": _render_scalar(reading.uncertainty_invalid),
        "needs_review": _render_scalar(reading.needs_review),
        "review_reasons": _render_tuple(reading.review_reasons),
        "group_key": _render_scalar(reading.group_key),
        "record_no": _render_scalar(reading.record_no),
    }


def spec_digest_of(spec_items: Sequence[SpecItem]) -> str:
    """标准**内容**摘要（第二轮缺陷 3）。

    `spec_version` 是版本的**身份**，不是版本的**内容**。幂等键里标准侧原先只有这个
    字符串，于是同一个版本下把 `usl` 从 `0.05` 改到 `0.001`（或新增一个必检项）⇒
    重跑照样命中幂等键 ⇒ `reused=True`、库里冻结的还是旧结论，新项根本不落库。
    `spec_item.criterion_digest` 本来就是内容派生摘要，而 `decode_criterion`**明写不校验**
    `payload.digest`（比对由调用方做，`spec_codec` 的 docstring 就是这么写的）；读侧此前一直是
    **读了、传了、没比** —— `_spec_item_of` 把这一列读出来塞给解码器，解码器一次都没比就丢
    掉了（M7 起才由 `_spec_item_of` 在读侧补齐那一比；不一致 ⇒ 整批阻断，摘要为空也算不一致）。

    **本函数不是那一关，别拿它冒充**：`spec_digest_of` 算的是「解码后内容的摘要」，喂的是
    幂等键，它既不去读库里那一列、也不与任何东西比对；防漂移那一次比对只在 `_spec_item_of`。

    口径：按 `(item_code, standard_kind, spec_item_id)` 排序，每项的
    `item_code / standard_kind / spec_item_id / unit / is_ctq / compare_target /
    criterion_digest` 经 `_render_entries`（长度前缀 + 排序键）入串后 sha256。

    **关于 `criterion_digest` 的取值（一处如实偏离，原因写在这里）**：派工单要求直接取
    库里的 `spec_item.criterion_digest` 列。但 domain `SpecItem` **没有这个字段**
    （九个字段里没有，`src/domain/judgment` 已封存、不许加），`_spec_item_of` 也没把它
    带出来。因此这里改调 `spec_codec.criterion_digest(spec.criterion)` —— 用的是
    **codec 自己的规范化函数**，与库里那一列是同一个函数的产物，口径不可能分叉；
    这比「另造一套规范化逻辑」安全，也比「读库里那一列」更贴事实（它反映的是**这次真正
    解码出来并参与判定**的条件，而不是一个可能与载荷不同步的旁注列）。
    若坚持要读库里的列，需要放开内核或在接入层另建一条携带摘要的投影类型 —— 我没做。

    纯函数：零 IO、零时钟；同内容 ⇒ 同摘要，改任一项 ⇒ 摘要必变；条目数也进串，
    因此「新增 / 删除一个必检项」同样会让摘要变。

    Raises:
        SpecCodecError: 条件类型未登记（与 `decode_criterion` 同源，不回退）。
    """
    ordered = sorted(
        spec_items, key=lambda spec: (spec.item_code, spec.standard_kind.value, spec.spec_item_id)
    )
    rendered = "".join(
        _wrap_text(
            _render_entries(
                {
                    "item_code": _render_scalar(spec.item_code),
                    "standard_kind": _render_scalar(spec.standard_kind.value),
                    "spec_item_id": _render_scalar(spec.spec_item_id),
                    "unit": _render_scalar(spec.unit),
                    "is_ctq": _render_scalar(spec.is_ctq),
                    "compare_target": _render_scalar(spec.compare_target.value),
                    # 不另造规范化：直接调 codec 自己的摘要函数（见上面那段偏离说明）。
                    "criterion_digest": _render_scalar(criterion_digest(spec.criterion)),
                }
            )
        )
        for spec in ordered
    )
    return sha256((_wrap_text(f"spec_items={len(ordered)}") + rendered).encode("utf-8")).hexdigest()


def _canonical_input_of(
    *,
    batch_id: str,
    readings: Sequence[Reading],
    field_item_map: Mapping[str, str],
    spec_version: str | None,
    policy_version: str,
    spec_digest: str = "",
) -> str:
    """本次运行的**规范化输入文本本身**（第二轮返修从 `input_digest_of` 里拆出来的）。

    为什么要把「造文本」与「算摘要」拆成两个函数：`judgment_run.input_digest` 是一枚
    sha256 —— 单向的，只能**校验**（两次输入是否同一份），**恢复不出**当时的读数。
    复核方要的「从库里重建当时的输入」因此做不出来：表上原本没有一列承载输入内容。
    现在这段规范化文本自己进库（`judgment_run.input_snapshot`），`input_digest_of`
    只是它的摘要 ⇒ 快照**可回算、不可伪造**（改了快照而摘要不变是不可能的）。

    口径（可复现、与字典序无关）：

    * 读数按 `(page_no, field_name)` 排序后逐条入串，每条覆盖十二个输入维度
      （见 `_reading_entries`）；
    * `field_item_map` 按键排序后入串（N-7 的注入映射也是输入的一部分）；
    * `batch_id` / `spec_version` / `policy_version` 各自入串；
    * `spec_digest`（标准**内容**摘要，见 `spec_digest_of`）入串 —— 没有它，
      「同一版本字符串下改了判据」会被当成同一套输入。

    `spec_digest` 缺省 `""`：**只**用于「标准项还没读出来就已经阻断」的那些路径
    （阻断的运行行上如实留空）。**不得**拿 `spec_version` 冒充它 —— 那正好是把
    「身份」当「内容」的老病又写一遍。

    纯函数：零 IO、零时钟、零配置；同输入 ⇒ 同文本，改任一维 ⇒ 文本必变。
    """
    ordered = sorted(readings, key=lambda item: (item.page_no, item.field_name))
    parts = (
        _wrap_text(f"batch_id={batch_id}"),
        _wrap_text(f"readings={len(ordered)}"),
        "".join(_wrap_text(_render_entries(_reading_entries(item))) for item in ordered),
        _wrap_text(f"field_item_map={_render_entries(dict(field_item_map))}"),
        _wrap_text(f"spec_version={spec_version}"),
        _wrap_text(f"policy_version={policy_version}"),
        _wrap_text(f"spec_digest={spec_digest}"),
    )
    return "".join(parts)


def input_digest_of(
    *,
    batch_id: str,
    readings: Sequence[Reading],
    field_item_map: Mapping[str, str],
    spec_version: str | None,
    policy_version: str,
    spec_digest: str = "",
) -> str:
    """本次运行的**输入摘要**：幂等身份的第五列（P1-3 + 第二轮缺陷 3）。

    为什么要它：原先幂等身份只看「记录条数」（`existing == len(keyed)` ⇒ 复用），
    改了读数重跑照样命中 ⇒ `reused=True`、算出新结论却沿用库里的旧行 —— **库里是 PASS、
    出参是 FAIL**，且没人发现。幂等身份必须绑定输入本身。

    它就是 `_canonical_input_of(...)` 的 sha256：摘要与快照因此**不可能分叉**（同一份
    文本的两个产物），而「快照可回算出摘要」这条不变式由契约用例钉住。

    纯函数：零 IO、零时钟、零配置；同输入 ⇒ 同摘要，改任一维 ⇒ 摘要必变。
    """
    canonical = _canonical_input_of(
        batch_id=batch_id,
        readings=readings,
        field_item_map=field_item_map,
        spec_version=spec_version,
        policy_version=policy_version,
        spec_digest=spec_digest,
    )
    return sha256(canonical.encode("utf-8")).hexdigest()


def _canonical_context_of(
    *,
    policy: JudgmentPolicy,
    spec_version: str | None,
    spec_digest: str,
    spec_items: Sequence[SpecItem],
) -> str:
    """本次运行的**判定语境快照**（第四轮返修 ②）：完整策略 + 完整标准项内容的规范化 JSON。

    ### 为什么必须存**本体**而不是只存摘要

    `input_snapshot` 把「输入」这一半救回来了，另外两半还锁在单向哈希里：

    * `policy_version` 是 `policy_digest(policy)` —— **单向**，能证明「两次运行的策略
      不同」，**恢复不出**当时用的 `formula_precision` / `minor_band_width_ratio` /
      `unit_table` / `unit_dimensions`；
    * `spec_digest` 是标准项本体的 sha256 —— 同样单向，能证明「标准内容变了」，
      **拿不回**当年那一版判据（是 `usl=0.05` 还是 `usl=0.001`）；
    * 而 `spec_version` 更是**身份**、不是**内容** —— R2 那条「同版本标准内容变化」缺陷
      就是它：同一个版本字符串底下判据被改了，库里所有按 `spec_version` 回溯的结论
      全都对不上当时真正生效的判据。

    三者凑起来只能**比较**两次运行，**重建不出**任何一次。复核方第二条要的「历史运行
    重建」因此必须有一列承载策略与标准项的**完整内容** —— 本列就是它。

    ### 内容（四个键）

    * `policy`：策略**完整内容**（`formula_precision` / `minor_band_width_ratio` /
      `unit_table` / `unit_dimensions`），不是那枚 `policy_digest`；
    * `spec_version`：版本**身份**（保留，与 `spec_digest` 并列，便于按身份检索）；
    * `spec_digest`：标准**内容**摘要（与 `input_snapshot` 里那一枚同源，可交叉校验）；
    * `spec_items`：完整标准项列表，每条含 `item_code` / `standard_kind` /
      `spec_item_id` / `spec_version` / `item_name` / `unit` / `is_ctq` /
      `compare_target` 以及 **`criterion_type` / `criterion_payload` /
      `criterion_digest`** —— 前两个就是 codec 的载荷本体，喂回
      `decode_criterion(CriterionPayload(type, payload, digest))` 即可**原样还原判据**，
      达到「重建判据本体」的程度。

    ### 序列化口径

    `json.dumps(..., ensure_ascii=False, sort_keys=True)`：键序固定 ⇒ 同输入 ⇒ 同文本；
    `ensure_ascii=False` 让中文单位 / 项名**原样**入串（不转义成 `\\uXXXX`，可读可比对）。
    本仓禁 JSON 列，故以 `Text` 落库 —— 长度不定，且必须能被 `json.loads` 原样读回。
    `Decimal` 一律走 `_text` 折成十进制**文本**（§9.2：绝不经过 float）。
    `unit_table` / `unit_dimensions` 的 `None` 与 `{}` 是**两种事实**（P1-3），序列化后
    分别是 `null` 与 `{}`，仍然可分。

    条目顺序按 `(item_code, standard_kind, spec_item_id)` 排序，与 `spec_digest_of` 同一
    排序口径 ⇒ 快照与摘要贴着同一份顺序，不会各说一套。

    **不并入 `input_digest`**：幂等键绑的是「输入是否同一份」，判定语境的变化已由
    `spec_digest`（进 `input_snapshot` ⇒ 进 `input_digest`）与 `policy_version` 覆盖；
    再把完整语境并进摘要，会让幂等键随标准体积膨胀（一份几十项的标准整份进哈希），
    且语义与那两列重复。所以本列只**承载**，不参与身份计算。

    纯函数：零 IO、零时钟、零配置；同输入 ⇒ 同文本，改任一维 ⇒ 文本必变。

    Raises:
        SpecCodecError: 条件类型未登记（`encode_criterion` 同源，不回退）。
    """
    ordered = sorted(
        spec_items, key=lambda spec: (spec.item_code, spec.standard_kind.value, spec.spec_item_id)
    )
    payload: dict[str, Any] = {
        "policy": _policy_entries(policy),
        "spec_digest": spec_digest,
        "spec_items": [_spec_item_entries(spec) for spec in ordered],
        "spec_version": spec_version,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _policy_entries(policy: JudgmentPolicy) -> dict[str, Any]:
    """策略 → 可 JSON 化的**完整内容**（不是 `policy_digest` 那枚单向哈希）。

    四个字段全部带上，一个都不省：`formula_precision` 影响公式求值精度，
    `minor_band_width_ratio` 影响次要带宽度，`unit_table` / `unit_dimensions` 影响单位
    换算 —— 少任何一个，重建出来的策略都与当时生效的那份不同。

    `None` 与 `{}` 分列两种事实（P1-3），这里原样保留为 `null` / `{}`，**不**归一成
    空字典：`unit_table=None`（调用方没注入换算表，走内置定义）与 `unit_table={}`
    （明确声明「没有任何已知单位」）判定结果实测不同，归一化会把它们写成同一种策略。
    """
    return {
        "formula_precision": policy.formula_precision,
        "minor_band_width_ratio": _text(policy.minor_band_width_ratio),
        "unit_dimensions": (
            None if policy.unit_dimensions is None else dict(sorted(policy.unit_dimensions.items()))
        ),
        "unit_table": (
            None
            if policy.unit_table is None
            else {key: _text(value) for key, value in sorted(policy.unit_table.items())}
        ),
    }


def _spec_item_entries(spec: SpecItem) -> dict[str, Any]:
    """一条标准项 → 可 JSON 化的**完整内容**（含判据载荷本体）。

    `criterion_type` / `criterion_payload` / `criterion_digest` 三个键由 `encode_criterion`
    一次产出（不另造规范化逻辑）：前两个喂回 `decode_criterion` 即可还原判据本体，
    第三个与库里 `spec_item.criterion_digest` 那一列同源，可用于校验「重建出来的判据
    是否就是落库那一版」。
    """
    encoded = encode_criterion(spec.criterion)
    return {
        "compare_target": spec.compare_target.value,
        "criterion_digest": encoded.digest,
        "criterion_payload": encoded.payload,
        "criterion_type": encoded.criterion_type,
        "is_ctq": spec.is_ctq,
        "item_code": spec.item_code,
        "item_name": spec.item_name,
        "spec_item_id": spec.spec_item_id,
        "spec_version": spec.spec_version,
        "standard_kind": spec.standard_kind.value,
        "unit": spec.unit,
    }


# --------------------------------------------------------------------------- #
# 出参                                                                         #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class JudgmentRunOutcome:
    """一次判定运行的出参（服务侧**不发 HTTP 语义**：阻断就是 `blocked_code`）。

    * 成功：`blocked_code is None`，`records` / `batch` 非空（两列在 `batch` 上），
      `spec_version` 是当次生效版本，`reused` 说明有没有复用既有行；
    * 阻断：`blocked_code` 非 `None`，`records=()` / `batch=None` / `spec_version=None`，
      `judgment_record` / `judgment_item` **零写入**；`judgment_run` 审计行照写
      （§7 纪律在首轮返修后的收紧，见文件头）；
    * 复用：`reused=True`，一行都没写，既有行**不覆盖首值**（§15.3）。复用时 `run_id`
      是**那次已保存运行**的 `run_id`，`records` 是**从库里读回的既有结论** —— 复用
      的语义是「这次什么都没做、沿用上次」，出参就必须真是上次那次运行的东西
      （P1-3 / P1-4 修掉的正是「生成新 run_id + 返回新算的结论却沿用旧库行」）。

    `blocked_detail` 是 §7 要求结构化带出的那部分事实（例如 `InputPrecisionError` 的
    `field` / `digits` / `required` / `limit`），**不是** `str(exc)` 的回显
    （`errors.py:8-9` 的纪律：message 由稳定码拼，不得 echo 异常文本）。

    **`run_id` 是「本次生效的那次运行」，不是「本次调用」**（首轮返修收紧，调用方必读）：

    * 首次落库 ⇒ 服务端新生成的那枚 token（§15.3：服务端生成、调用方不得自带）；
    * **复用 ⇒ 上次那次已保存运行的 `run_id`**，与 `outcome.run_id` 前一次的值**相等**。
    * 上面两条并不矛盾：「每次运行服务端新生成」约束的是**首次落库那次**；复用不是一次
      新的落库，所以不新生成。拿 `run_id` 去建 / 去重 `judgment_run` 行的调用方要注意：
      服务侧**已经**写过审计行了，别用 `token_factory` 新生成的那枚再写一次。
    """

    batch_id: str
    run_id: str
    spec_version: str | None
    policy_version: str
    records: tuple[RecordJudgment, ...]
    batch: BatchJudgment | None
    reused: bool
    blocked_code: str | None
    blocked_detail: str | None
    reason: str


# --------------------------------------------------------------------------- #
# 内部信号 / 中间产物（不导出）                                                #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _Block:
    """一次阻断（内部信号）：`run_batch` 收到它就整批返回，一行都不写。"""

    code: str
    detail: str | None
    reason: str


#: 归属阻断的成因一：**同项碰撞** —— 同一个 `item_code` 被 ≥2 条读数映射。
_OWNERSHIP_CAUSE_COLLISION = "collision"

#: 归属阻断的成因二：**多源拼装** —— 某一个待判标准项要吃掉 ≥2 条不同读数
#: （典型是 FORMULA 的变量解析到 ≥2 个不同 `item_code`）。见 `_multi_source_items`。
_OWNERSHIP_CAUSE_MULTI_SOURCE = "multi_source"

#: 归属阻断的成因三：**回落分支多个检测项** —— 本组走 `p:{page_no}` 回落（归属未定），
#: 而组内的读数经 `field_item_map` 翻译出 ≥2 个**标准里有的** `item_code`。见
#: `_plan_items` 闸门三（第五轮返修 ②）。
_OWNERSHIP_CAUSE_PAGE_FALLBACK = "page_fallback"


class _UnresolvedOwnership(Exception):
    """内部信号（第二轮缺陷 4-B / 第四轮缺陷 ①）：归属未定 ⇒ 无从判定 ⇒ 整批阻断。

    三种成因共用这一个信号，靠 `cause` 区分（**不新增阻断码**，仍走
    `RECORD_OWNERSHIP_UNRESOLVED`）：

    * `_OWNERSHIP_CAUSE_COLLISION`：同组内同一 `item_code` 被两条及以上读数映射 ⇒
      无从判断它们属于哪一次测量（4-B 原判据）；
    * `_OWNERSHIP_CAUSE_MULTI_SOURCE`：某一个待判标准项需要 ≥2 条不同读数（典型是
      FORMULA 的变量解析到 ≥2 个不同 `item_code`）⇒ 无从证明这几条读数属于**同一条**
      记录。「无碰撞」在这里**不构成**放行理由，理由见 `_multi_source_items`；
    * `_OWNERSHIP_CAUSE_PAGE_FALLBACK`（第五轮返修 ②）：组内出现 ≥2 个**标准里有的**
      `item_code` ⇒ 这一页 / 这一组上其实是多条物理记录，回落分支却把整页当成一条。
      它覆盖的是**最平常**的那种形状：不同项、各一条、既不碰撞也不拼公式 ——
      前两道闸门都测不到它。

    为什么是异常而不是返回值：`_plan_items` 嵌在 `_judge_record` / `_rollup` 的深处，
    用返回值层层上抛要给三层函数都改签名；用异常则只有 `_compute` 一处需要接 ——
    与 `SpecNotFoundError` / `InputPrecisionError` 在本模块的用法一致（同样是「整批阻断」
    的内部信号，同样在 `_compute` 里被翻成 `_Block`）。它不是「错误」，是控制流。
    """

    def __init__(
        self,
        *,
        page_no: int,
        item_code: str,
        field_names: tuple[str, ...],
        cause: str = _OWNERSHIP_CAUSE_COLLISION,
    ) -> None:
        super().__init__(f"page_no={page_no};item_code={item_code};cause={cause}")
        self.page_no = page_no
        self.item_code = item_code
        self.field_names = field_names
        self.cause = cause


@dataclass(frozen=True, slots=True)
class _LoadedBatch:
    """读事务的产物（纯数据）：出读事务后不再碰库。"""

    detection_date: date
    model_id: str
    readings: tuple[Reading, ...]
    versions: tuple[SpecVersion, ...]


@dataclass(frozen=True, slots=True)
class _FieldRow:
    """一行 `ExtractedField` 的投影 + 型号绑定列。

    `model_bound_id` 单独带出来而不是塞进 `Reading`：`Reading` 是**判定输入**（§5.1 的
    十二列，一个都不能多），型号是**版本选择的过滤维度**（§4.2），两者不是一回事。
    """

    reading: Reading
    model_bound_id: str | None


@dataclass(frozen=True, slots=True)
class _ItemPlan:
    """一条待判定的 `(item_code, standard_kind)` 与它对应的读数；`reading=None` ⇒ 缺项。"""

    item_code: str
    standard_kind: StandardKind
    reading: Reading | None


@dataclass(frozen=True, slots=True)
class _KeyedRecord:
    """记录键 + 该记录的聚合结果（落库要按这个键写 `judgment_record`）。"""

    record_key: str
    record: RecordJudgment


@dataclass(frozen=True, slots=True)
class _PersistOutcome:
    """写事务的结果（成功 / 复用）。失败是另一个类型，不是本类的一个字段值。

    `run_id` 在复用时是**那次已保存运行**的 `run_id`（不是本次新生成的那枚），
    `records` 是**从库里读回的既有结论**（不是本次重新算的那份）—— 复用的语义是
    「这次什么都没做、沿用上次」，出参就必须是上次那次运行的东西。
    """

    reused: bool
    run_id: str
    records: tuple[RecordJudgment, ...]


@dataclass(frozen=True, slots=True)
class _PersistFailure:
    """写事务**失败**（P1-4）：落库没成功，且**不是**可确认的幂等复用。

    `detail` 是结构化的四要素文本，**不 echo `str(exc)`**（`errors.py:8-9` 纪律）。
    """

    detail: str


def _now_utc() -> datetime:
    """naive UTC（照 `ingestion_service.py:355-357`）：DateTime 列无 `server_default`。"""
    return datetime.now(UTC).replace(tzinfo=None)


def _review_reasons(raw: str) -> tuple[tuple[str, ...], bool]:
    """`review_reasons` 文本 → 元组；解析不出 ⇒ **把该读数判为不可信**（fail-closed）。

    第二返回值是「证据文本是否可解析」。为什么读不出来不是「当它为空」：空元组会让这条
    读数在 §14 里**被当成可信的**去供给 FORMULA（`duplicate_field` 标记就在这一列里），
    于是「读不出证据」被静默升级成「证据没问题」。故解析失败时置
    `needs_review=True` 并带上原因码 —— 内核第 0 步随即短路成
    `NOT_JUDGED / untrusted_value`，且该读数不进公式环境。这是 fail-closed，不是静默。
    """
    try:
        parsed = json.loads(raw)
    except ValueError:
        return ("review_reasons_unparsable",), True
    if not isinstance(parsed, list):
        return ("review_reasons_unparsable",), True
    return tuple(str(item) for item in parsed), False


def _text(value: Decimal | None) -> str | None:
    """`Decimal` → 十进制文本（§9.2：Decimal 一律 `Text`，**不得** Float）。"""
    return None if value is None else str(value)


def _enum_value(value: ExceptionType | None) -> str | None:
    """异常分类枚举 → `.value` 字符串；`None` 保持 `None`（「没有」与「空串」两种事实）。

    枚举刻意**不**继承 `str`（§9.3：不进 BaseModel），落库/出参一律显式折成 `.value`。
    """
    return None if value is None else value.value


# --------------------------------------------------------------------------- #
# 纯计算：一条记录判什么、用什么去判                                            #
# --------------------------------------------------------------------------- #


def _multi_source_items(
    spec_items: Sequence[SpecItem],
    readings: Sequence[Reading],
    *,
    field_item_map: Mapping[str, str],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """挑出**需要 ≥2 条不同读数**才能算的待判标准项 ⇒ `(item_code, 供给方字段名)` 定序。

    每个元素是「这一项的结论要同时吃掉哪几条读数」。当前只有 FORMULA 会命中
    （其余标准项各吃自己的那一条读数）—— 但判据写成「这一项需要几条读数」而不是
    「这一项是不是公式」，是为了让判据贴着**风险**而不是贴着**类型**：将来任何
    「一条结论依赖多条读数」的判据形态出现，这里自动覆盖。

    ### 为什么「无碰撞」不等于「归属可靠」

    「同项碰撞」只测一种症状：**同一个 `item_code` 在这一页有两条读数**。可是若一页上
    其实是**两条物理记录**、各自贡献**不同**的字段（`field_name` 不同 ⇒ 经
    `field_item_map` 落到**不同** `item_code`），那就**永远不会碰撞** —— 而 §12 的回落
    分支 `p:{page_no}` 照样把整页读数当成同一条记录。此时一个 FORMULA 标准项的变量
    恰好解析到这两个不同 `item_code`，于是**两条不同记录**的读数被拼进同一个公式：
    算出一个看着合理、实则编造的值，并据此判为合格。这就是「不同项拼出公式」——
    它比碰撞更隐蔽，因为碰撞至少还有个「同一个码有两条」的痕迹，拼装则连痕迹都没有。

    ### 为什么必须是**前置**检查（而不是判定完再回头看）

    判据如果放在判定**之后**（例如「看看这次算出来的值有没有用到两条读数」），那时
    判定内核**已经**跑完、`Measurement` 已经装配、编造出来的那个值已经进了 `Judgment`；
    此时再拦，只是在拦**落库**，而结论本身已经被生产出来并可能被上层读走。放在
    `_plan_items` 组装 `_ItemPlan` **之前**，判定内核**根本拿不到**这批读数 —— 阻断的是
    「算出这个数」这件事本身，不是「写下这个数」。这也是它必须比 `SpecNotFoundError`
    那类判据更早的原因：那些判据是「判定过程中发现有问题」，这一条是「还没开始判就
    已经知道这次判定不可能可信」。

    ### 为什么宁可整批阻断，也不给出一份说不清读数来源的结论

    一份检测结论的全部可信度来自「结论里的每个数来自哪一次测量」这条链。链断了，
    数字再自洽也是编造的 —— 而且**编造是单向的**：合格会被直接采信，不合格才会被
    复查。更关键的是两者的**可发现性**不对称：`RECORD_OWNERSHIP_UNRESOLVED` 是显式
    阻断，处置动作明确（把 `group_key` / `record_no` 填上，四列一填本分支自动解除）；
    而「拼出来的合格」在库里、在 API 上、在报表里与真合格**完全同形**，谁也看不出来。
    所以这里 fail-closed，**不设任何豁免分支**：只要无法证明这几条读数属于同一条记录，
    一律阻断，不看它们的值是否「看起来协调」、不看其中一条是否更可信。
    """
    supply_by_item: dict[str, set[str]] = {}
    for item in readings:
        item_code = field_item_map.get(item.field_name)
        if item_code is None:
            continue
        supply_by_item.setdefault(item_code, set()).add(item.field_name)

    found: set[tuple[str, tuple[str, ...]]] = set()
    for spec in spec_items:
        declared = _declared_variables(
            spec_items, item_code=spec.item_code, standard_kind=spec.standard_kind
        )
        if not declared:
            # 非 FORMULA（或该 FORMULA 没声明变量）⇒ 只吃自己那一条读数，不可能多源。
            continue
        sources: set[str] = set()
        for name in declared:
            # 声明 ∩ 供给：只有**真的有读数供给**的变量才算一条来源；缺变量的
            # FORMULA 由内核报 `FORMULA_UNKNOWN_VARIABLE` ⇒ `NOT_JUDGED`，不是这里的事。
            sources.update(supply_by_item.get(name, ()))
        if len(sources) >= 2:
            found.add((spec.item_code, tuple(sorted(sources))))
    # 确定性：同一页同时命中多项时，「先报哪一项」不能依赖 `spec_items` 的入参顺序。
    return tuple(sorted(found))


def _plan_items(
    spec_items: Sequence[SpecItem],
    readings: Sequence[Reading],
    *,
    field_item_map: Mapping[str, str],
    ownership_resolved: bool = True,
) -> tuple[_ItemPlan, ...]:
    """列出本条记录要判的每一对 `(item_code, standard_kind)`（§13.1 两个方向都要覆盖）。

    **方向一（标准里有、读数没有）**：每个 `SpecItem` 都要出一条判定；找不到读数 ⇒
    `missing_reading_measurement` ⇒ `NOT_JUDGED / result_missing`。
    **不得**跳过该项 —— 跳过的后果是批次被聚合成「全合格」。

    **方向二（读数有、标准里没有）**：读数经 `field_item_map` 翻译出的 `item_code`
    若在标准里 0 命中 ⇒ `evaluate_or_raise` raise `SpecNotFoundError` ⇒ **整批阻断**。
    **不得**静默忽略多余读数。

    **未映射的读数不参与**（N-7）：`field_item_map` 查不到就是查不到，**不**按出现顺序
    去配声明顺序 —— 那会得到一份看着合理、实则编造的对应关系。因此
    `field_item_map` 为空时，本函数只产出方向一的计划 ⇒ 全项 `NOT_JUDGED`（fail-closed）。

    **归属未定时的两道前置闸门**（都在组装 `_ItemPlan` **之前**，即判定内核拿到读数之前）：

    **闸门一 —— 多源拼装**（第四轮缺陷 ①，`cause=multi_source`）`ownership_resolved=False`
    且 `_multi_source_items` 非空 ⇒ raise。它测的是「某一项要吃掉 ≥2 条不同读数」，
    与碰撞**互补**：碰撞测的是「同一个 `item_code` 有两条」，多源测的是「这一项的结论
    要跨**不同** `item_code` 拼出来」。少了闸门一，两条不同物理记录的读数会被拼进同一个
    FORMULA 并据此判合格（详因见 `_multi_source_items` 的 docstring）。

    **闸门二 —— 同项碰撞**（第二轮缺陷 4-B，`cause=collision`）`ownership_resolved=False`
    且存在同码多条 ⇒ raise。理由：一页上的所有读数被当成同一条记录，而同一个检测项在
    这一页有两条读数 ⇒ 无从判断它们属于哪一次测量；静默取第一条会让**其余读数从未进入
    判定**，越界的那条就这样被「判成合格」。

    **闸门三 —— 回落分支多个检测项**（第五轮缺陷 ②，`cause=page_fallback`）
    `ownership_resolved=False` 且组内出现 ≥2 个**标准里有的** `item_code` ⇒ raise。
    理由（`RECORD_OWNERSHIP_UNRESOLVED` 这条纪律的本来含义）：归属未定时「一组读数 =
    一条记录」只是**回落假设**，不是事实。组里出现 ≥2 个不同检测项，说明这一页上其实
    是多条物理记录；此时不得「默认整页就是一条记录」去出结论 —— 那会把两次测量并成
    一次，两个检测项各自拿对方的记录身份。

    ### 为什么限定「标准里有的」编码

    只有**标准里登记过的** `item_code` 才是「检测项」。组里若还混着一个标准里没有的
    编码，那是 §13.1 方向二的 `SpecNotFoundError`（整批阻断，另一条码），**不该**被
    本闸门抢先报成归属问题 —— 两种阻断的处置动作不同（前者补归属四列，后者修
    `field_item_map` / 标准），报错必须指到真正的那一个。

    ### 为什么「不同项各一条」也必须阻断（不只是拼公式、不只是碰撞）

    三道闸门测的是同一种病的三张脸，缺任何一张都会留一个静默并记录的口子：

    * 拼公式（`multi_source`）：痕迹是「某一项要吃两条读数」；
    * 同项碰撞（`collision`）：痕迹是「同一个码有两条读数」；
    * **不同项各一条**（`page_fallback`）：**没有任何痕迹** —— 两个码各一条、彼此无关、
      也不构成任何公式，前两道闸门全都测不到它，而回落分支照样把整页并成一条记录。
    这恰恰是生产里最常见的形状（一页表格上若干个检测项各测一次）。

    三道闸门在 `ownership_resolved=True`（该记录组走了 §12 的**优先分支**，即 `group_key`
    与 `record_no` 都填了）时**都不触发**：归属已定时仍发生同码多条 / 多源拼装，说明
    这几条读数确实属于同一条记录（这是抽取侧的另一类问题，**不在本修法范围内**，
    改它就越界了）。四列一旦填上，两个分支自动不再触发。

    为什么闸门一排在闸门二**之前**：两者都阻断、码也相同，但多源拼装是更隐蔽的那一种
    （连「同码两条」的痕迹都没有），先报它，运维在 detail 里看到的就是更难发现的那个
    成因；碰撞分支的 detail 形态则保持 4-B 原样不变。

    三道闸门的**先后顺序**同样是「先报更难发现的那一个」：闸门一（拼装，连痕迹都没有）
    ⇒ 闸门二（碰撞，留有「同码两条」的痕迹）⇒ 闸门三（不同项，痕迹最直白：一眼就看
    得出这一页上有两个检测项）。闸门一因此**先于**闸门三触发，尽管它的触发条件是闸门
    三的真子集 —— 同一形状同时满足两者时，detail 里必须出现更具体的那个成因
    （`cause=multi_source`），否则运维拿到的处置提示会退化成「去补归属四列」。

    Raises:
        _UnresolvedOwnership: 见上（归属未定 + 多源拼装 / 同项碰撞 / 回落分支多个检测项）。
    """
    reading_by_item: dict[str, Reading] = {}
    collisions: dict[str, list[str]] = {}
    for item in readings:
        item_code = field_item_map.get(item.field_name)
        if item_code is None:
            continue
        if item_code in reading_by_item:
            collisions.setdefault(item_code, [reading_by_item[item_code].field_name]).append(
                item.field_name
            )
        else:
            reading_by_item[item_code] = item

    if not ownership_resolved:
        # 闸门一（第四轮缺陷 ①）：多源拼装 —— 还没组装任何 `_ItemPlan`，判定内核拿不到读数。
        multi = _multi_source_items(spec_items, readings, field_item_map=field_item_map)
        if multi:
            item_code, sources = multi[0]
            raise _UnresolvedOwnership(
                page_no=readings[0].page_no,
                item_code=item_code,
                field_names=sources,
                cause=_OWNERSHIP_CAUSE_MULTI_SOURCE,
            )
        # 闸门二（第二轮缺陷 4-B）：同项碰撞 —— 原判据与 detail 形态都保持不动。
        if collisions:
            # 确定性：同组读数已按 `(page_no, id)` 定序，`sorted` 让「先报哪一个」不依赖遍历顺序。
            item_code = sorted(collisions)[0]
            raise _UnresolvedOwnership(
                page_no=readings[0].page_no,
                item_code=item_code,
                field_names=tuple(collisions[item_code]),
                cause=_OWNERSHIP_CAUSE_COLLISION,
            )
        # 闸门三（第五轮缺陷 ②）：回落分支多个检测项 —— 归属未定时，「整页 = 一条记录」
        # 只是回落假设；组里出现 ≥2 个标准里有的 item_code ⇒ 这一组其实是多条物理记录。
        # 只数**标准里有的**编码（理由见本函数 docstring「为什么限定『标准里有的』编码」）。
        spec_codes = {spec.item_code for spec in spec_items}
        present_codes = sorted(code for code in reading_by_item if code in spec_codes)
        if len(present_codes) >= 2:
            wanted_codes = set(present_codes)
            raise _UnresolvedOwnership(
                page_no=readings[0].page_no,
                item_code=present_codes[0],
                field_names=tuple(
                    sorted(
                        item.field_name
                        for item in readings
                        if field_item_map.get(item.field_name) in wanted_codes
                    )
                ),
                cause=_OWNERSHIP_CAUSE_PAGE_FALLBACK,
            )

    plans: list[_ItemPlan] = []
    seen: set[tuple[str, StandardKind]] = set()

    def add(item_code: str, standard_kind: StandardKind, reading: Reading | None) -> None:
        key = (item_code, standard_kind)
        if key in seen:
            return
        seen.add(key)
        plans.append(_ItemPlan(item_code=item_code, standard_kind=standard_kind, reading=reading))

    for spec in spec_items:
        add(spec.item_code, spec.standard_kind, reading_by_item.get(spec.item_code))
    for item_code, reading in reading_by_item.items():
        # 该码在标准里有 ⇒ 上面已登记（含读数）；标准里一条都没有 ⇒ 用探针来源去撞
        # `evaluate_or_raise` 的 0 命中分支（换任何 kind 结论都是 0 命中，见
        # `_PROBE_STANDARD_KINDS` 的说明）。
        known = tuple(spec.standard_kind for spec in spec_items if spec.item_code == item_code)
        for standard_kind in known or _PROBE_STANDARD_KINDS:
            add(item_code, standard_kind, reading)
    return tuple(plans)


def _declared_variables(
    spec_items: Sequence[SpecItem], *, item_code: str, standard_kind: StandardKind
) -> tuple[str, ...]:
    """该标准项声明的 FORMULA 变量名；非 FORMULA 或找不到 ⇒ 空元组。

    `FormulaCriterion.variables` 是**声明**（这份标准自己登记「本公式需要哪些变量」）。
    供给是应用层的事，环境 = 声明 ∩ 供给，缺谁由内核报，不由应用层猜。
    """
    for spec in spec_items:
        if spec.item_code != item_code or spec.standard_kind is not standard_kind:
            continue
        criterion = spec.criterion
        if isinstance(criterion, FormulaCriterion):
            return criterion.variables
        return ()
    return ()


def _measurement_for(
    plan: _ItemPlan,
    *,
    readings: Sequence[Reading],
    spec_items: Sequence[SpecItem],
    field_item_map: Mapping[str, str],
) -> Measurement:
    """一条计划 → 一个 `Measurement`（缺项走 §13.1，FORMULA 填 §14 的变量环境）。

    **变量环境必须在「本项有没有读数」之外单独填**：FORMULA 的输入是**变量环境**而不是
    某一条读数（内核 `_missing_reason` 对 FORMULA 只查 `Measurement.variables`），而
    `field_item_map` 的键是 `field_name` ⇒ 「变量供给」与「该公式项自己的读数」是两个
    角色；公式项通常是**算出来的**、根本没有自己的读数，若只在本项有读数时才填环境，
    每条 FORMULA 都会被误判成「结果缺失」（`NOT_JUDGED / result_missing`）。
    """
    measurement = (
        missing_reading_measurement(item_code=plan.item_code)
        if plan.reading is None
        else project_measurement(plan.reading, item_code=plan.item_code)
    )
    declared = _declared_variables(
        spec_items, item_code=plan.item_code, standard_kind=plan.standard_kind
    )
    if not declared:
        return measurement
    return replace(
        measurement,
        variables=formula_environment(readings, declared=declared, field_item_map=field_item_map),
    )


def _judge_record(
    *,
    readings: Sequence[Reading],
    spec_items: Sequence[SpecItem],
    field_item_map: Mapping[str, str],
    policy: JudgmentPolicy,
    ownership_resolved: bool = True,
) -> tuple[Judgment, ...]:
    """一条记录内的全部判定（纯计算，不开 session）。

    `ownership_resolved` 见 `_plan_items`：它是 4-B 阻断的触发开关，由 `_rollup` 按
    「这一组是 §12 的优先分支还是回落分支」算出来。

    Raises:
        SpecNotFoundError: 0 条 / >1 条 `SpecItem` 命中 ⇒ **整批阻断**（§13.1 方向二）。
        InputPrecisionError: 输入位数越界 ⇒ **整批阻断**（§7，不静默舍入后重算）。
        _UnresolvedOwnership: 归属无从判定 ⇒ **整批阻断**（第二轮缺陷 4-B）。
    """
    plans = _plan_items(
        spec_items, readings, field_item_map=field_item_map, ownership_resolved=ownership_resolved
    )
    return tuple(
        evaluate_or_raise(
            _measurement_for(
                plan, readings=readings, spec_items=spec_items, field_item_map=field_item_map
            ),
            spec_items,
            item_code=plan.item_code,
            standard_kind=plan.standard_kind,
            policy=policy,
        )
        for plan in plans
    )


def _group_readings(readings: Sequence[Reading]) -> tuple[tuple[str, tuple[Reading, ...]], ...]:
    """按 `record_key_of` 分组；组的顺序 = 读数首次出现的顺序（确定性来自读数已定序）。"""
    grouped: dict[str, list[Reading]] = {}
    for item in readings:
        grouped.setdefault(
            record_key_of(group_key=item.group_key, record_no=item.record_no, page_no=item.page_no),
            [],
        ).append(item)
    return tuple((key, tuple(items)) for key, items in grouped.items())


def _rollup(
    readings: Sequence[Reading],
    *,
    spec_items: Sequence[SpecItem],
    field_item_map: Mapping[str, str],
    policy: JudgmentPolicy,
) -> tuple[_KeyedRecord, ...]:
    """全批两列聚合（§9.1）：分组 → 逐记录判定 → `rollup_record` → `rollup_batch`。

    **先判重再判定**在这里落地：`duplicate_record_keys` 在**判定之前**算好
    （判据是字段归属元组，与判定结论无关），聚合时把 `duplicate` 交给 `rollup_record`。
    顺序反了会怎样：内核第 0 步对 `needs_review=True` 一律短路成
    `NOT_JUDGED / untrusted_value`，而重复落的就是 `needs_review=True` ⇒
    「重复录入，转人工复核」那条分支**永远到不了**，重复会被显示成「低置信未确认」，
    处置动作从「查重」退化成「重扫」（§13.2）。
    """
    duplicates = duplicate_record_keys(readings)
    keyed: list[_KeyedRecord] = []
    for record_key, items in _group_readings(readings):
        # 4-B 的开关：这一组是 §12 的**优先分支**（`group_key` 与 `record_no` 都填了）还是
        # **回落分支**（`p:{page_no}`）。同组读数共享同一个 record_key ⇒ 看首条即可。
        ownership_resolved = items[0].group_key is not None and items[0].record_no is not None
        judgments = _judge_record(
            readings=items,
            spec_items=spec_items,
            field_item_map=field_item_map,
            policy=policy,
            ownership_resolved=ownership_resolved,
        )
        keyed.append(
            _KeyedRecord(
                record_key=record_key,
                record=rollup_record(judgments, duplicate=record_key in duplicates),
            )
        )
    return tuple(keyed)


# --------------------------------------------------------------------------- #
# `judgment_run` 行：只造值 / 只写不提交（第二轮返修的原子性支点）               #
# --------------------------------------------------------------------------- #


def _run_row_values(
    *,
    run_id: str,
    batch_id: str,
    spec_version: str | None,
    policy_version: str,
    input_digest: str,
    input_snapshot: str,
    status: str,
    blocked_code: str | None,
    blocked_detail: str | None,
    record_count: int,
    started_at: datetime,
    finished_at: datetime,
    context_snapshot: str = "",
) -> dict[str, Any]:
    """一次运行的 `judgment_run` 行的**全部列值**；**纯函数：只造值，不碰 session**。

    为什么要把它从 `_write_run_row` 里拆出来：第二轮返修要把审计行与结论行并进**同一次
    `commit()`**，而 `_write_run_row` 自己开 session、自己提交 —— 成功路径没法复用它。
    拆出这个「只造值」的函数之后，成功路径（`_persist`，在同一个事务里）与阻断路径
    （`_write_run_row`，自己一个短事务）用的是**同一份列值**，两处的口径不可能分叉。

    `input_snapshot` 落在这一行上（见 `_canonical_input_of`）：它是喂给
    `input_digest` 的那段规范化文本本身，两者是同一份输入的两个产物。

    `context_snapshot` 落在这一行上（见 `_canonical_context_of`，第四轮返修 ②）：完整
    策略与标准项内容的规范化 JSON 文本。缺省 `""` 与 `input_snapshot` 的缺省是**同一个
    口径** —— 「没有快照」是一个可判定的事实，用空串表达，**不**用 `NULL`，也**不得**
    拿 `spec_version` 或任何摘要去冒充：那正是「身份当内容」的老病（见
    `_canonical_input_of` 里 `spec_digest` 缺省 `""` 的同一条纪律）。

    **本列不参与 `input_digest` 的计算**（理由见 `_canonical_context_of` 的 docstring）。
    """
    values: dict[str, Any] = {
        "id": run_id,
        "batch_id": batch_id,
        "spec_version": spec_version,
        "policy_version": policy_version,
        "input_digest": input_digest,
        "status": status,
        "blocked_code": blocked_code,
        "blocked_detail": blocked_detail,
        "record_count": record_count,
        "is_current": True,
        "started_at": started_at,
        "finished_at": finished_at,
    }
    if _HAS_RUN_INPUT_SNAPSHOT:
        values["input_snapshot"] = input_snapshot
    if _HAS_RUN_CONTEXT_SNAPSHOT:
        values["context_snapshot"] = context_snapshot
    return values


# --------------------------------------------------------------------------- #
# 编排服务                                                                     #
# --------------------------------------------------------------------------- #


class JudgmentService:
    """判定接入层的编排服务（N-1：独立事务，API 显式触发，不做 ingestion 的 stage）。

    * `policy` 由构造注入（模块内不读配置、不 `import os`）：身份 `policy_version` 由
      `policy_digest(policy)` **内容派生**（§6.3），换策略 ⇒ digest 变 ⇒ 新行并存。
    * `clock` / `token_factory` 可注入以便测试；`run_id` **服务端生成，调用方不得传入**
      （§15.3，防敌意自带 token）。
    """

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        policy: JudgmentPolicy,
        clock: Callable[[], datetime] | None = None,
        token_factory: Callable[[], str] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._policy = policy
        self._clock = clock or _now_utc
        self._token_factory = token_factory or (lambda: uuid4().hex)

    # -- 公开入口 ------------------------------------------------------------- #

    def run_batch(
        self,
        *,
        batch_id: str,
        field_item_map: Mapping[str, str],
        spec_version: str | None = None,
        audit_actor: str | None = None,
    ) -> JudgmentRunOutcome:
        """跑一次判定：三段式（§15.1）—— 读事务 → 纯计算 → 写事务。

        `field_item_map` 是 `field_name → item_code` 的注入映射（N-7）；缺省为空 ⇒
        所有标准项都找不到读数 ⇒ 全项 `NOT_JUDGED`（fail-closed，**不**猜下标）。

        `spec_version`（阶段二 / 授权范围二，§4.8.4 契约四）：

        * `None`（缺省）⇒ 走既有 `select_spec_version`（型号 + 检测日期 ⇒ 唯一生效版本），
          **既有行为兼容** —— 措辞是「兼容」不是「逐字节不变」（B2 的判据）；
        * 非 `None` ⇒ 走 `select_by_exact_version` 精确取一条。**只替换「选版本」这一步**，
          投影 / 校验 / 聚合 / 原子持久化一行都不重写。

        候选集边界与两条阻断（都由**既有**代码路径保证，不靠新分支）：

        * `versions` 由 `_load_batch` 按 `model_id` **全量加载** ⇒ 指定本批次绑定型号之外
          的版本必然 0 命中 ⇒ `SPEC_VERSION_NOT_FOUND`；
        * 同一 `spec_version` 多条 ⇒ `SPEC_VERSION_AMBIGUOUS`（数据损坏，不静默取第一条）；
        * **`detection_date` 缺失（N-5）与型号缺失都在 `_load_batch` 里阻断，早于本步**
          ⇒ 显式指定版本**不可能**绕过它们（B7 的判据天然成立）。

        生命周期：显式指定**不过滤** `DRAFT` —— `select_by_exact_version` 的语义是
        「显式指定即信任调用方」。这是已知行为，不另加开关。

        阻断时**一行都不写**，只返回 `blocked_code`（本服务不写 `ScanBatch`，理由见
        本模块文件头「一处对范围文档 §7 的如实偏离」）。
        """
        run_id = self._token_factory()
        policy_version = policy_digest(self._policy)

        # ① 读事务（只读；finally close，无 commit）
        loaded = self._load_batch(batch_id)
        if isinstance(loaded, _Block):
            return self._finish_blocked(
                batch_id,
                run_id,
                policy_version,
                loaded,
                spec_version=None,
                readings=(),
                field_item_map=field_item_map,
                audit_actor=audit_actor,
            )

        # ② 纯计算（不含 IO 的部分优先）：选版本
        # 阶段二（§4.8.4 契约四）：显式指定 ⇒ 精确取一条；缺省 ⇒ 走既有按日期的选择。
        # 两条路径都返回 `VersionSelection`，下面的阻断处理**一行不改**。
        selection = (
            select_by_exact_version(loaded.versions, spec_version=spec_version)
            if spec_version is not None
            else select_spec_version(
                loaded.versions,
                model_id=loaded.model_id,
                detection_date=loaded.detection_date,
            )
        )
        version = selection.version
        if version is None:
            reason_code = selection.reason_code or "spec_version_not_found"
            return self._finish_blocked(
                batch_id,
                run_id,
                policy_version,
                _Block(
                    code=_BLOCK_CODES_BY_REASON.get(reason_code, BLOCK_SPEC_VERSION_NOT_FOUND),
                    detail=None,
                    reason=selection.reason,
                ),
                spec_version=None,
                readings=loaded.readings,
                field_item_map=field_item_map,
                audit_actor=audit_actor,
            )
        spec_version = version.spec_version

        # ②b 读该版本的标准项（**短读事务**）：`spec_item` 要等版本选定才知道读哪一批，
        # 无法并入 ①；这里另开一个只读 session，finally close，不 commit。
        spec_items = self._load_spec_items(spec_version)
        if isinstance(spec_items, _Block):
            return self._finish_blocked(
                batch_id,
                run_id,
                policy_version,
                spec_items,
                spec_version=spec_version,
                readings=loaded.readings,
                field_item_map=field_item_map,
                audit_actor=audit_actor,
            )

        # ②b-2 判定语境快照（第四轮返修 ②）：完整策略 + 完整标准项内容。
        # `spec_digest` 在这里**只算一次**并向下复用：快照里那一枚与喂进 `input_snapshot`
        # 的那一枚因此不可能分叉。
        spec_digest = spec_digest_of(spec_items)
        context_snapshot = _canonical_context_of(
            policy=self._policy,
            spec_version=spec_version,
            spec_digest=spec_digest,
            spec_items=spec_items,
        )

        # ②c 纯计算：投影 → 判定 → 两列聚合。三类阻断在这一步被翻成 `_Block`。
        computed = _compute(
            readings=loaded.readings,
            spec_items=spec_items,
            field_item_map=field_item_map,
            policy=self._policy,
        )
        if isinstance(computed, _Block):
            return self._finish_blocked(
                batch_id,
                run_id,
                policy_version,
                computed,
                spec_version=spec_version,
                readings=loaded.readings,
                field_item_map=field_item_map,
                audit_actor=audit_actor,
                # 标准项这一步已经读出来了 ⇒ 审计行上的标准内容摘要与语境快照照实填。
                spec_digest=spec_digest,
                context_snapshot=context_snapshot,
            )

        # 输入快照**与**它的摘要：同一份规范化文本的两个产物（第二轮返修）。
        # 快照进 `judgment_run.input_snapshot`，摘要进幂等键第五列 —— 两者不可能分叉。
        # **语境快照不进这个摘要**（理由见 `_canonical_context_of` 的 docstring）。
        input_snapshot = _canonical_input_of(
            batch_id=batch_id,
            readings=loaded.readings,
            field_item_map=field_item_map,
            spec_version=spec_version,
            policy_version=policy_version,
            spec_digest=spec_digest,
        )
        input_digest = sha256(input_snapshot.encode("utf-8")).hexdigest()

        # ③ 写事务（结论行 + 审计行**同一次提交**）
        persisted = self._persist(
            batch_id=batch_id,
            run_id=run_id,
            spec_version=spec_version,
            policy_version=policy_version,
            input_digest=input_digest,
            input_snapshot=input_snapshot,
            context_snapshot=context_snapshot,
            keyed=computed,
            audit_actor=audit_actor,
        )
        if isinstance(persisted, _PersistFailure):
            return self._finish_blocked(
                batch_id,
                run_id,
                policy_version,
                _Block(
                    code=BLOCK_PERSIST_FAILED,
                    detail=persisted.detail,
                    reason=(
                        f"判定结论落库失败：本次运行一行都没写进去，不是「已复用」"
                        f"（{persisted.detail}）。调用方不得把它当成功（HTTP 500）"
                    ),
                ),
                spec_version=spec_version,
                readings=loaded.readings,
                field_item_map=field_item_map,
                audit_actor=audit_actor,
                input_digest=input_digest,
                input_snapshot=input_snapshot,
                spec_digest=spec_digest,
                context_snapshot=context_snapshot,
            )

        # 复用的那次运行：出参必须是**那次已保存运行**的 run_id 与既有结论（P1-3 / P1-4）。
        # 审计行已经由 `_persist` 在同一次提交里落定 / 重指好了：成功路径**不再**单独写
        # 一次 —— 那正是「结论已落库、审计另行提交」这条裂缝的由来。
        records = persisted.records
        effective_run_id = persisted.run_id
        batch = rollup_batch(records)
        return JudgmentRunOutcome(
            batch_id=batch_id,
            run_id=effective_run_id,
            spec_version=spec_version,
            policy_version=policy_version,
            records=records,
            batch=batch,
            reused=persisted.reused,
            blocked_code=None,
            blocked_detail=None,
            reason=batch.reason,
        )

    def _finish_blocked(
        self,
        batch_id: str,
        run_id: str,
        policy_version: str,
        block: _Block,
        *,
        spec_version: str | None,
        readings: Sequence[Reading],
        field_item_map: Mapping[str, str],
        input_digest: str | None = None,
        input_snapshot: str | None = None,
        spec_digest: str = "",
        context_snapshot: str = "",
        audit_actor: str | None = None,
    ) -> JudgmentRunOutcome:
        """阻断的统一出口：结论行零写入 + **写一条 `judgment_run` 审计行**。

        §7 纪律在首轮返修后收紧为：结论表（`judgment_record` / `judgment_item`）零写入，
        但审计行**必须写**（`status="blocked"` + 码 + 结构化 detail + **输入快照**），
        否则阻断现场无法重建。审计行由另一路 worker 建表；表没落地时
        `_write_run_row` 返回 `None`。

        **第二轮返修：本函数必须检查 `_write_run_row` 的返回值。** 修法前它把返回值
        一吞了之 ⇒ 「阻断也要留痕」这条硬要求**没有执行保障**：审计行没落下去，调用方
        拿到的却是一份看起来正常的阻断响应（有码、有原因、无告警）。成功路径检查了、
        阻断路径不检查，这种不对称本身就是缺陷。审计没写下去 ⇒ 返回独立的稳定码
        `BLOCK_AUDIT_WRITE_FAILED`（**不许**复用 `BLOCK_PERSIST_FAILED`，理由见该常量的
        注释）。

        `spec_digest` 缺省 `""`：标准项还没读出来就已经阻断的那些路径（批次不存在 /
        版本未命中 / 标准项解码失败）在审计行上**如实留空**，**不得**拿 `spec_version`
        冒充标准内容 —— 那正是第二轮缺陷 3 要消灭的那种混淆。

        `input_snapshot` 缺省 `None` ⇒ 由 `_canonical_input_of` 现算一次；「结论已经算了
        一遍、只是落库失败」那条路径会把它传进来，避免同一份文本算两遍。

        `context_snapshot` 缺省 `""`（第四轮返修 ②）：**标准项还没读出来就已经阻断**的
        那些路径（批次不存在 / 版本未命中 / 标准项解码失败）在审计行上**如实留空**，
        **不得**拿 `spec_version` 或任何摘要去冒充完整语境 —— 这与 `spec_digest` 缺省
        `""` 是**同一口径**（见 `_canonical_input_of` 与 `_run_row_values` 里的同一条
        纪律）：「没有」就是没有，空串是一个可判定的事实，不是模糊。
        """
        snapshot = input_snapshot
        if snapshot is None:
            snapshot = _canonical_input_of(
                batch_id=batch_id,
                readings=readings,
                field_item_map=field_item_map,
                spec_version=spec_version,
                policy_version=policy_version,
                spec_digest=spec_digest,
            )
        digest = input_digest
        if digest is None:
            digest = sha256(snapshot.encode("utf-8")).hexdigest()
        audit_failed = self._write_run_row(
            run_id=run_id,
            batch_id=batch_id,
            spec_version=spec_version,
            policy_version=policy_version,
            input_digest=digest,
            input_snapshot=snapshot,
            status="blocked",
            blocked_code=block.code,
            blocked_detail=block.detail,
            record_count=0,
            audit_actor=audit_actor,
            context_snapshot=context_snapshot,
        )
        if audit_failed is not None:
            return _blocked_outcome(
                batch_id,
                run_id,
                policy_version,
                _Block(
                    code=BLOCK_AUDIT_WRITE_FAILED,
                    detail=audit_failed,
                    reason=(
                        f"本次 {block.code} 阻断的审计行没写下来：这次运行毫无留痕，"
                        f"「当时喂进去的是什么、为什么没出结论」从库里永远查不出来"
                        f"（{audit_failed}）。重跑**补不回**这次现场，须先修审计表"
                    ),
                ),
            )
        return _blocked_outcome(batch_id, run_id, policy_version, block)

    # -- ① 读事务 ------------------------------------------------------------- #

    def _load_batch(self, batch_id: str) -> _LoadedBatch | _Block:
        """读批次 / 读数 / 标准版本；任何「无从判定」的事实都在这一步变成 `_Block`。

        会话写法照 `ingestion_service.py:1394-1413`：独立 session → …→ `finally: close`，
        **不用 `with`**；读事务不 commit。
        """
        session = self._session_factory()
        try:
            batch = session.get(ScanBatch, batch_id)
            if batch is None:
                return _Block(
                    code=BLOCK_BATCH_NOT_FOUND,
                    detail=None,
                    reason=f"批次 {batch_id} 不存在（HTTP 语义由 API 层决定）",
                )
            detection_date = batch.detection_date
            # N-5：检测日期缺失 ⇒ **整批阻断**，与缺标准同通道。**不得**用
            # `date.today()` 或任何时钟兜底 —— 那会让「同一批读数在不同日期跑出不同结论」，
            # 是可重现性的反面。
            if detection_date is None:
                return _Block(
                    code=BLOCK_SPEC_VERSION_NOT_FOUND,
                    detail=None,
                    reason=(
                        f"批次 {batch_id} 的 detection_date 为空：没有检测日期就选不出"
                        f"生效标准版本，整批阻断（N-5），不取当前日期兜底"
                    ),
                )

            rows = self._load_readings(session, batch_id)
            if isinstance(rows, _Block):
                return rows
            readings = tuple(row.reading for row in rows)
            model_id = _model_id_of(rows)
            if model_id is None:
                return _Block(
                    code=BLOCK_SPEC_VERSION_NOT_FOUND,
                    detail=None,
                    reason=(
                        f"批次 {batch_id} 的读数缺少可用型号绑定（model_bound_id 为空 / "
                        f"不一致 / 无读数）：型号是版本选择的过滤维度，无从判定（§4.2）"
                    ),
                )
            # 按 `model_id` 取**全量**版本再交给 domain：**不在 SQL 里按日期过滤**
            # （§4.2 第 1 条）—— 否则 0 条命中在应用层看起来和「日期不匹配」一样，
            # 而 `SPEC_VERSION_NOT_FOUND` 与 `SPEC_VERSION_AMBIGUOUS` 是**两种**事实。
            versions = tuple(
                _spec_version_of(row)
                for row in session.scalars(
                    select(SpecVersionRow)
                    .where(SpecVersionRow.model_id == model_id)
                    .order_by(SpecVersionRow.spec_version)
                )
            )
            return _LoadedBatch(
                detection_date=detection_date,
                model_id=model_id,
                readings=readings,
                versions=versions,
            )
        finally:
            session.close()

    @staticmethod
    def _load_readings(session: Session, batch_id: str) -> tuple[_FieldRow, ...] | _Block:
        """读该批次的 `ExtractedField` 行，join `ScanPage` 拿 `page_no`。

        `page_no` **不在** `extracted_field` 里（§5.3 第 3 条），而它正是 §12 记录分组的
        关键维度，所以必须 join。链路是 `batch → document(slot 0) → page → field`。

        定序：`(page_no, field.id)` ⇒ 分组顺序、同码取第一条、FORMULA 供给取值全部确定，
        不受数据库返回顺序影响。
        """
        rows = session.execute(
            select(OrmExtractedField, ScanPage.page_no)
            .join(ScanPage, ScanPage.id == OrmExtractedField.page_id)
            .join(ScanDocument, ScanDocument.id == ScanPage.document_id)
            .where(ScanDocument.batch_id == batch_id)
            .order_by(ScanPage.page_no, OrmExtractedField.id)
        ).all()
        field_rows: list[_FieldRow] = []
        for ordinal, (field, page_no) in enumerate(rows):
            field_name = field.field_name
            # §5.1 / 裁定 Q2：`field_name` 为 `None` **或空串** ⇒ **整批阻断**，不得填
            # `"unknown"` 一类占位串 —— 它是读数↔标准项映射的键，缺失即无从判定。空串与
            # NULL 一样无从映射：两者都「不是任何一个标准项」。本条是**读数 → 标准项**方向
            # 找不着（阻断），与「标准项 → 读数」找不着（降级为 NOT_JUDGED）是两个方向。
            if not field_name:
                return _Block(
                    code=BLOCK_READING_FIELD_NAME_MISSING,
                    # 四要素：哪一行 / 哪一页 / 行内第几条 / 实际取到的值（不 echo str(exc)）。
                    detail=(
                        f"field_id={field.id}|page_no={page_no}|ordinal={ordinal}"
                        f"|field_name={field_name!r}"
                    ),
                    reason=(
                        f"extracted_field {field.id} 的 field_name 为 NULL 或空串：读数字段名"
                        f"是读数↔标准项映射的键，缺失即无从判定（§5.1，禁止填占位串）"
                    ),
                )
            reasons, unparsable = _review_reasons(field.review_reasons)
            field_rows.append(
                _FieldRow(
                    reading=Reading(
                        page_no=int(page_no),
                        field_name=field_name,
                        raw_text=field.raw_text,
                        normalized_value=field.normalized_value,
                        unit=field.unit,
                        value_qualifier=field.value_qualifier,
                        value_uncertainty=field.value_uncertainty,
                        uncertainty_invalid=bool(field.uncertainty_invalid),
                        # 证据文本读不出来 ⇒ 判为不可信（fail-closed），见 `_review_reasons`。
                        needs_review=bool(field.needs_review) or unparsable,
                        review_reasons=reasons,
                        group_key=field.group_key,
                        record_no=field.record_no,
                    ),
                    model_bound_id=field.model_bound_id,
                )
            )
        return tuple(field_rows)

    def _load_spec_items(self, spec_version: str) -> tuple[SpecItem, ...] | _Block:
        """读该版本的**全部**标准项并还原成 domain `SpecItem`（短读事务）。

        条件载荷由 `spec_codec.decode_criterion` 还原（§11.2 的往返无损契约）；未知类型
        **fail-closed**（codec 自己 raise，不回退成空条件）。定序 `(item_code,
        standard_kind, id)` ⇒ 「第一个 FAIL」是谁是确定的。

        **P2（首轮返修）**：`SpecCodecError` 原先从这个边界**逃逸**出去 —— 库里写着一个
        codec 不认识的条件类型时，调用方拿到的是一个未承诺的异常，而不是说好的
        `SPEC_MISSING` 阻断。现在统一在这里把它翻成 `_Block(code=BLOCK_SPEC_MISSING)`；
        `detail` 只带**结构化的标准项身份**（`spec_item_id` / `spec_version` /
        `criterion_type`），**不 echo `str(exc)`**（`errors.py:8-9` 纪律）。

        `StandardKind(...)` 的 `ValueError` 一并接住：标准项还原不出来这件事只有一个正确
        的出口，就是整批阻断；让它逃出去与让 `SpecCodecError` 逃出去是同一个病。

        **M7（摘要对不对得上这一类）**：`decode_criterion` 自己**不校验** `payload.digest`，
        而这一比对正是防「载荷被悄悄改掉」的唯一关卡 —— 少了它，把 `RangeCriterion` 的 high
        从 `0.05` 改成 `0.50`（合法 JSON、字段结构合法、解码器不抛异常）就能让判定直接 PASS，
        而 `criterion_digest` 这一列继续写着旧值、无人察觉。所以 `_spec_item_of` 解码**之后**
        立刻比 `criterion_digest(解码结果)` 与 `row.criterion_digest`，不一致就
        `raise SpecCodecError` —— 出口仍是本方法这一处 `BLOCK_SPEC_MISSING`（整批阻断、不回退
        成空条件），不需要新增阻断码。

        **为什么是阻断而不是告警**：告警没人看，而判定照样拿被改过的判据算出结论；判定结论是
        对外交付物，宁可一次也跑不出来，也不能给出一份说不清用的是哪份判据的结论。

        **为什么摘要为空（空串 / `NULL`）也阻断**：空锚点不是「没有旧数据」的证明，**恰恰是
        没有完整性证据** —— 那一列既然是空的，我们没有任何「载荷自证」的东西，放行就等于在
        「载荷与摘要可能早就分叉」的状态下继续判定，这正是 fail-closed 要防的情形。因此
        **任何不一致一律阻断**，摘要为空不豁免（§11.3 第 3 条）。

        还原**必须在 session 内**完成：出了 session 再摸行属性会撞
        `DetachedInstanceError`，所以这里不在「读行 → 关 session → 转换」之间断开。
        """
        session = self._session_factory()
        try:
            items: list[SpecItem] = []
            for row in session.scalars(
                select(SpecItemRow)
                .where(SpecItemRow.spec_version == spec_version)
                .order_by(SpecItemRow.item_code, SpecItemRow.standard_kind, SpecItemRow.id)
            ):
                try:
                    items.append(_spec_item_of(row))
                except (SpecCodecError, ValueError):
                    return _Block(
                        code=BLOCK_SPEC_MISSING,
                        detail=(
                            f"spec_item_id={row.spec_item_id};"
                            f"spec_version={row.spec_version};"
                            f"criterion_type={row.criterion_type}"
                        ),
                        reason=(
                            f"标准项 spec_item_id={row.spec_item_id!r}（spec_version="
                            f"{row.spec_version!r}）的条件无法参与判定：criterion_type="
                            f"{row.criterion_type!r} 未登记、载荷形状不对，或载荷与落库摘要"
                            f"对不上（摘要为空也算对不上 —— 空锚点不是「无旧数据」的证明，"
                            f"恰恰是没有完整性证据，按 §11.3 一律 fail-closed），整批阻断"
                            f"（§11.3 第 3 条，不得回退成空条件）"
                        ),
                    )
            return tuple(items)
        finally:
            session.close()

    # -- ③ 写事务 ------------------------------------------------------------- #

    def _upsert_run_row(self, session: Session, values: Mapping[str, Any], *, reused: bool) -> None:
        """在一个**已存在**的 session / 事务里落（或重指）`judgment_run`；**不提交**。

        提交权留在调用方手里 —— 这是第二轮返修「原子性」的支点：成功路径
        （`_persist`）把它与结论行并进**同一次 `commit()`**，任一句失败 ⇒ 整段回滚。
        修法前审计行由**另一个** session 单独提交，于是「结论已落库 + 审计说阻断」
        这枚自相矛盾的行有了一条真实路径。

        同一批次只允许一条 `is_current=True`：把旧行的 `is_current=False` 与本次落定
        放在**同一个事务**里，中间失败整段回滚。

        三种落法按「该 `run_id` 的行在不在**本批次**」分叉：不在 ⇒ 插入；在且复用 ⇒
        只把指针指回它、**不改**它的历史字段（`finished_at` / `record_count` 属于上次
        那次运行）；在且非复用 ⇒ 同 token 重放（服务端 token 是 `uuid4()`，生产上不会
        发生；测试注入固定 token 时会）⇒ 覆盖同一行，而不是撞主键报失败。

        Raises:
            SQLAlchemyError: 交给调用方 `rollback()` —— 本函数**不**替调用方决定「这次
                失败算不算阻断」，它只负责**不把失败吞掉**。
        """
        row_type = _JUDGMENT_RUN_ROW
        if row_type is None:
            return
        run_id = str(values["id"])
        batch_id = str(values["batch_id"])
        session.execute(
            update(row_type).where(row_type.batch_id == batch_id).values(is_current=False)
        )
        # 存在性判断**必须带 `batch_id`**（第二轮返修修掉的静默空写）：只按主键 `id`
        # 过滤时，跨批次同 token 会被判成「行已存在」⇒ 走到下面那条**带** `batch_id`
        # 条件的 UPDATE ⇒ 打到 0 行 ⇒ commit 照样成功 ⇒ 返回「成功」。本批次一行都没有，
        # 调用方却拿到了成功。带上 `batch_id` 之后这种情形落到 INSERT ⇒ 同主键撞车 ⇒
        # 明确报失败，由调用方翻成阻断。
        #
        # 用「查条数」而不是 `rowcount`：后者在类型上是 `Result`（不是 `CursorResult`），
        # 拿不到也不该强转。
        present = session.scalar(
            select(func.count())
            .select_from(row_type)
            .where(row_type.id == run_id, row_type.batch_id == batch_id)
        )
        if int(present or 0) == 0:
            # 新的一次运行 ⇒ 新行。
            session.add(row_type(**dict(values)))
        elif reused:
            # 上次那次运行的审计行还在 ⇒ 只把指针指回它，**不改**它的历史字段
            # （`finished_at` / `record_count` 属于上次那次运行）。
            session.execute(
                update(row_type)
                .where(row_type.batch_id == batch_id, row_type.id == run_id)
                .values(is_current=True)
            )
        else:
            # 同一个 run token 被重放（服务端 token 是 `uuid4()`，生产上不会发生；
            # 测试注入固定 token 时会）⇒ 覆盖同一行，而不是撞主键报失败。
            session.execute(
                update(row_type)
                .where(row_type.batch_id == batch_id, row_type.id == run_id)
                .values(**{key: value for key, value in values.items() if key != "id"})
            )

    def _write_run_row(
        self,
        *,
        run_id: str,
        batch_id: str,
        spec_version: str | None,
        policy_version: str,
        input_digest: str,
        input_snapshot: str = "",
        status: str,
        blocked_code: str | None,
        blocked_detail: str | None,
        record_count: int,
        reused: bool = False,
        context_snapshot: str = "",
        audit_actor: str | None = None,
    ) -> str | None:
        """写（或重指）`judgment_run` 审计行；返回 `None` = 成功 / 表尚未落地。

        每次 `run_batch` 都留痕（成功 `status="ok"`，阻断 `status="blocked"` 且带
        `blocked_code` / `blocked_detail`），否则阻断现场无法重建（§7 纪律的首轮返修
        收紧）。同一批次只允许一条 `is_current=True`：把旧行的 `is_current=False`
        与本次落定在**同一个事务**里做，中间失败整段回滚。

        **复用时不是「再写一条」，而是把 `is_current` 重新指回上次那次运行**：该表的
        `id` 就是 `run_id`（主键），而复用时出参的 `run_id` 按定义就是**上次那次保存的
        run_id** ⇒ 再插一条会同主键撞车。语义上这也是对的 —— 复用意味着「这次没有产生
        一次新的运行」，沿用上次那条审计行。若那条行因故不在（例如被清理），则补写一条。

        三种落法按「该 `run_id` 的行在不在」分叉：不在 ⇒ 插入；在且复用 ⇒ 只把指针
        指回它、**不改**它的历史字段（`finished_at` / `record_count` 属于上次那次运行）；
        在且非复用 ⇒ 同 token 重放（服务端 token 是 `uuid4()`，生产上不会发生；测试注入
        固定 token 时会）⇒ 覆盖同一行，而不是撞主键报失败。

        表由另一路 worker 建；没落地时本函数**明确跳过**（返回 `None`），这是显式分支
        不是吞异常。落地后写入失败 ⇒ 返回结构化原因，由 `_finish_blocked` 翻成
        `BLOCK_AUDIT_WRITE_FAILED`。

        **本函数只服务阻断路径**（`_finish_blocked`）—— 它没有结论行需要与之原子，
        所以自己开一个短事务、自己提交。成功路径**不许**走这里：那里的审计行必须与
        结论行同一次提交（见 `_persist` 与 `_upsert_run_row`）；两条路径共用
        `_run_row_values` 造值，因此列口径不可能分叉。

        `input_snapshot` 缺省 `""`（与 `_HAS_RUN_INPUT_SNAPSHOT` 未落地时同形）；
        阻断路径的各个调用点**都**显式传它 —— 标准项还没读出来就阻断的那些分支，
        快照里标准侧**如实留空**。

        `context_snapshot` 缺省 `""`（第四轮返修 ②），与 `input_snapshot` 同一口径：
        标准项还没读出来就阻断的那些分支**如实留空**，不拿摘要冒充（见
        `_finish_blocked` 与 `_run_row_values` 里同一条纪律）。
        """
        if _JUDGMENT_RUN_ROW is None:
            return None
        now = self._clock()
        values = _run_row_values(
            run_id=run_id,
            batch_id=batch_id,
            spec_version=spec_version,
            policy_version=policy_version,
            input_digest=input_digest,
            input_snapshot=input_snapshot,
            status=status,
            blocked_code=blocked_code,
            blocked_detail=blocked_detail,
            record_count=record_count,
            started_at=now,
            finished_at=now,
            context_snapshot=context_snapshot,
        )
        session = self._session_factory()
        try:
            self._upsert_run_row(session, values, reused=reused)
            self._append_audit(
                session,
                batch_id,
                audit_actor,
                run_id,
                status,
                record_count,
                reused=reused,
                blocked_code=blocked_code,
            )
            session.commit()
            return None
        except SQLAlchemyError:
            session.rollback()
            return f"batch_id={batch_id};run_id={run_id};status={status}"
        finally:
            session.close()

    def _persist(
        self,
        *,
        batch_id: str,
        run_id: str,
        spec_version: str,
        policy_version: str,
        input_digest: str,
        input_snapshot: str,
        keyed: Sequence[_KeyedRecord],
        context_snapshot: str = "",
        audit_actor: str | None = None,
    ) -> _PersistOutcome | _PersistFailure:
        """落 `judgment_record` + `judgment_item` + **`judgment_run`**；返回「成功 / 复用
        / 失败」。

        **第二轮返修（原子性）**：审计行与结论行**并进同一个事务**，由末尾那一次
        `commit()` 一起落定。修法前 `_persist` 在这里 commit 结论行、`run_batch` 之后
        再在**另一个** session 里写审计行 ⇒ 审计写失败时结论行已经生效，而错误处理会
        再补一枚 `status="blocked"` / `record_count=0` 的审计行去描述一个其实已经落库
        成功的运行 —— 库里躺着一枚自相矛盾的行（说「阻断、0 行」，同 `run_id` 的结论
        行却在库里），调用方同时收到 500「本次判定未生效」。现在任一失败 ⇒ 整段回滚，
        矛盾行从根上没有生成路径。

        幂等键（§15.3）= `(batch_id, record_key, spec_version, policy_version,
        input_digest)`。**P1-3**：第五列 `input_digest` 是首轮返修补上的 —— 原先只比
        「记录条数」（`existing == len(keyed)`），改了读数重跑照样命中 ⇒ 算出新结论却
        沿用库里的旧行（`reused=True`、库里仍是旧 PASS）。现在身份绑在**输入本身**上。

        复用判定（**不是**「先查后写」那种 TOCTOU 规避）：按
        `(batch_id, spec_version, policy_version, input_digest)` 查是否存在**完整的一组
        行**，且读回的 `record_key` 集合与本次 `keyed` **完全一致** ⇒ 复用。一致性还要求
        这一组行同属一次运行（`run_id` 唯一），否则是一次写坏了的历史残留。

        **P1-4（失败分类）**：只有 `IntegrityError`、且回滚后读回确认「既有行集合与本次
        完全一致」才算复用；其余一切异常（表缺失、连接失败、其它约束错误……）⇒
        `rollback()` 后**明确失败**，绝不 `return True`。原实现
        `except SQLAlchemyError: return True` 把「一行都没写进去」报告成「已复用」，
        配上算出来的 PASS 结论，等于凭空生成一次合格判定。

        会话写法照 `ingestion_service.py:1394-1413`：独立 session → `commit` →
        `except: rollback` → `finally: close`，**不用 `with`**。
        """
        wanted = {item.record_key for item in keyed}
        session = self._session_factory()
        try:
            now = self._clock()
            reuse = self._existing_run(
                session,
                batch_id=batch_id,
                spec_version=spec_version,
                policy_version=policy_version,
                input_digest=input_digest,
                wanted=wanted,
            )
            if reuse is not None:
                # 复用 ⇒ 本次**没有**产生一次新的运行 ⇒ 只把 `is_current` 指回那次已保存
                # 的运行。重指也进**这次**提交（与下面的成功路径同一条原子纪律）。
                self._upsert_run_row(
                    session,
                    _run_row_values(
                        run_id=reuse.run_id,
                        batch_id=batch_id,
                        spec_version=spec_version,
                        policy_version=policy_version,
                        input_digest=input_digest,
                        input_snapshot=input_snapshot,
                        status="ok",
                        blocked_code=None,
                        blocked_detail=None,
                        record_count=len(reuse.records),
                        started_at=now,
                        finished_at=now,
                        context_snapshot=context_snapshot,
                    ),
                    reused=True,
                )
                self._append_audit(
                    session,
                    batch_id,
                    audit_actor,
                    reuse.run_id,
                    "ok",
                    len(reuse.records),
                    reused=True,
                )
                session.commit()
                return reuse

            for item in keyed:
                record_id = uuid4().hex
                values: dict[str, Any] = {
                    "id": record_id,
                    "batch_id": batch_id,
                    "record_key": item.record_key,
                    "run_id": run_id,
                    "spec_version": spec_version,
                    "policy_version": policy_version,
                    "quality_status": item.record.quality_status.value,
                    "workflow_status": item.record.workflow_status.value,
                    # §13.2：重复是 `rollup_record(duplicate=True)` 写进 reason_code
                    # 的**封闭码** `duplicate_record`，这里只做镜像，不自造码。
                    "duplicate": item.record.reason_code == DUPLICATE_RECORD,
                    "ctq_veto": item.record.ctq_veto,
                    "reason_code": item.record.reason_code,
                    "reason": item.record.reason,
                    "created_at": now,
                    "updated_at": now,
                }
                if _HAS_RECORD_INPUT_DIGEST:
                    values["input_digest"] = input_digest
                session.add(JudgmentRecordRow(**values))
                session.flush()
                for judgment in item.record.judgments:
                    session.add(_item_row(record_id, judgment, spec_version, policy_version, now))
            # 审计行：与上面的结论行**同一事务**，不在这里提交。
            self._upsert_run_row(
                session,
                _run_row_values(
                    run_id=run_id,
                    batch_id=batch_id,
                    spec_version=spec_version,
                    policy_version=policy_version,
                    input_digest=input_digest,
                    input_snapshot=input_snapshot,
                    status="ok",
                    blocked_code=None,
                    blocked_detail=None,
                    record_count=len(keyed),
                    started_at=now,
                    finished_at=now,
                    context_snapshot=context_snapshot,
                ),
                reused=False,
            )
            self._append_audit(session, batch_id, audit_actor, run_id, "ok", len(keyed))
            session.commit()
            return _PersistOutcome(
                reused=False, run_id=run_id, records=tuple(item.record for item in keyed)
            )
        except IntegrityError:
            # 唯一冲突**可能**是「同参数跑过一次」，也可能是一次与本次无关的历史残留。
            # 只有回滚后读回验证过才算复用；验证不了 ⇒ 明确失败（P1-4）。
            session.rollback()
            reuse = self._existing_run(
                session,
                batch_id=batch_id,
                spec_version=spec_version,
                policy_version=policy_version,
                input_digest=input_digest,
                wanted=wanted,
            )
            if reuse is not None:
                try:
                    self._append_audit(
                        session,
                        batch_id,
                        audit_actor,
                        reuse.run_id,
                        "ok",
                        len(reuse.records),
                        reused=True,
                    )
                    session.commit()
                except SQLAlchemyError:
                    session.rollback()
                    return _PersistFailure(detail=f"batch_id={batch_id};records={len(keyed)}")
                return reuse
            return _PersistFailure(
                detail=(f"batch_id={batch_id};records={len(keyed)};existing_keys_mismatch=True")
            )
        except SQLAlchemyError:
            session.rollback()
            return _PersistFailure(detail=f"batch_id={batch_id};records={len(keyed)}")
        finally:
            session.close()

    @staticmethod
    def _append_audit(
        session: Session,
        batch_id: str,
        actor: str | None,
        run_id: str,
        status: str,
        record_count: int,
        *,
        reused: bool = False,
        blocked_code: str | None = None,
    ) -> None:
        batch = session.get(ScanBatch, batch_id)
        if batch is not None:
            AuditService.append(
                session,
                event=AuditEvent.JUDGMENT_RECALC,
                batch=batch,
                actor=actor,
                resource_type="batch",
                resource_id=batch_id,
                after={
                    "run_id": run_id,
                    "status": status,
                    "record_count": record_count,
                    "reused": reused,
                    "blocked_code": blocked_code,
                },
            )

    @staticmethod
    def _existing_run(
        session: Session,
        *,
        batch_id: str,
        spec_version: str,
        policy_version: str,
        input_digest: str,
        wanted: frozenset[str] | set[str],
    ) -> _PersistOutcome | None:
        """读回「同参数的一次完整运行」；读不出 / 对不上 ⇒ `None`（**不**算复用）。

        三道门，缺一不可：① 行集合的 `record_key` 与本次完全一致；② 这些行同属一次
        `run_id`；③ 每条记录都能还原出既有结论（项级行读得回、枚举读得出）。
        任何一道不过都返回 `None` —— 宁可明确失败，也不谎称复用。

        本函数**不抛**：连查询本身失败都按「读不回」处理（`None`），因为它是失败分类
        的最后一环，在这里再抛就把调用方重新推回「吞异常」的老路。
        """
        if not wanted:
            return None
        conditions = [
            JudgmentRecordRow.batch_id == batch_id,
            JudgmentRecordRow.spec_version == spec_version,
            JudgmentRecordRow.policy_version == policy_version,
        ]
        if _HAS_RECORD_INPUT_DIGEST:
            conditions.append(JudgmentRecordRow.input_digest == input_digest)
        try:
            rows = tuple(
                session.scalars(
                    select(JudgmentRecordRow)
                    .where(*conditions)
                    .order_by(JudgmentRecordRow.record_key)
                ).all()
            )
            if {row.record_key for row in rows} != set(wanted):
                return None
            run_ids = {str(row.run_id) for row in rows}
            if len(run_ids) != 1:
                return None
            records = _records_from_rows(session, rows)
        except (SQLAlchemyError, ValueError):
            return None
        if records is None:
            return None
        return _PersistOutcome(reused=True, run_id=run_ids.pop(), records=records)


# --------------------------------------------------------------------------- #
# 行构造（照 `map_extracted_field` 的先例：只造对象，不碰 session）             #
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# 行构造（照 `map_extracted_field` 的先例：只造对象，不碰 session）             #
# --------------------------------------------------------------------------- #


def _item_row(
    record_id: str,
    judgment: Judgment,
    spec_version: str,
    policy_version: str,
    now: datetime,
) -> JudgmentItemRow:
    """一条 `Judgment` → 一行 `judgment_item`（§10.4：审计四列 + 区间四端点）。

    Decimal 一律 `str(...)` 文本（§9.2：**不得** Float）；枚举一律 `.value`
    （`QualityStatus` / `WorkflowStatus` 刻意不继承 `str`，不进 BaseModel）。
    """
    measured = judgment.measured_interval
    allowed = judgment.allowed_interval
    return JudgmentItemRow(
        id=uuid4().hex,
        record_id=record_id,
        spec_item_id=judgment.spec_item_id,
        spec_version=spec_version or judgment.spec_version,
        policy_version=policy_version or judgment.policy_version,
        standard_kind=judgment.standard_kind.value,
        compare_target=judgment.compare_target.value,
        judgment_type=judgment.judgment_type.value,
        is_ctq=judgment.is_ctq,
        status=judgment.status.value,
        measured=_text(judgment.measured),
        measured_low=None if measured is None else _text(measured.low),
        measured_high=None if measured is None else _text(measured.high),
        measured_low_closed=False if measured is None else measured.low_closed,
        measured_high_closed=False if measured is None else measured.high_closed,
        allowed_low=None if allowed is None else _text(allowed.low),
        allowed_high=None if allowed is None else _text(allowed.high),
        allowed_low_closed=False if allowed is None else allowed.low_closed,
        allowed_high_closed=False if allowed is None else allowed.high_closed,
        nominal=_text(judgment.nominal),
        deviation=_text(judgment.deviation),
        usl=_text(judgment.usl),
        lsl=_text(judgment.lsl),
        exception_type=_enum_value(judgment.exception_type),
        severity=judgment.severity.value,
        reason_code=judgment.reason_code,
        reason=judgment.reason,
        created_at=now,
    )


def _decimal_text(text: str | None) -> Decimal | None:
    """库里的十进制文本 → `Decimal`；`NULL` 仍是 `None`（§9.2：库里恒 `Text`）。"""
    return None if text is None else Decimal(text)


def _interval_of(
    *,
    low: str | None,
    low_closed: bool,
    high: str | None,
    high_closed: bool,
) -> Interval | None:
    """四端点 → `Interval`；两端都 `NULL` ⇒ `None`（「没有区间」不是一个空区间）。"""
    low_value = _decimal_text(low)
    high_value = _decimal_text(high)
    if low_value is None and high_value is None:
        return None
    return Interval(low=low_value, low_closed=low_closed, high=high_value, high_closed=high_closed)


def _judgment_from_row(row: JudgmentItemRow) -> Judgment:
    """一行 `judgment_item` → 一个 domain `Judgment`（复用时用它读回**既有结论**）。

    枚举一律由列文本显式还原，未知文本 ⇒ `ValueError` ⇒ 调用方按「读不回」处理。
    **不**给枚举兜底值：兜底等于把「库里这段历史读不懂」说成「这段历史是某某结论」。
    """
    return Judgment(
        spec_item_id=row.spec_item_id,
        spec_version=row.spec_version,
        policy_version=row.policy_version,
        standard_kind=StandardKind(row.standard_kind),
        compare_target=CompareTarget(row.compare_target),
        judgment_type=JudgmentType(row.judgment_type),
        is_ctq=bool(row.is_ctq),
        status=RuleStatus(row.status),
        measured=_decimal_text(row.measured),
        measured_interval=_interval_of(
            low=row.measured_low,
            low_closed=bool(row.measured_low_closed),
            high=row.measured_high,
            high_closed=bool(row.measured_high_closed),
        ),
        allowed_interval=_interval_of(
            low=row.allowed_low,
            low_closed=bool(row.allowed_low_closed),
            high=row.allowed_high,
            high_closed=bool(row.allowed_high_closed),
        ),
        nominal=_decimal_text(row.nominal),
        deviation=_decimal_text(row.deviation),
        usl=_decimal_text(row.usl),
        lsl=_decimal_text(row.lsl),
        exception_type=None if row.exception_type is None else ExceptionType(row.exception_type),
        severity=Severity(row.severity),
        reason_code=row.reason_code,
        reason=row.reason,
    )


def _records_from_rows(
    session: Session, rows: Sequence[JudgmentRecordRow]
) -> tuple[RecordJudgment, ...] | None:
    """读回这组行的**既有结论**；读不全 ⇒ `None`（不谎称复用）。

    「读不全」的两种情形都返回 `None`：某条记录一条项级行都没有（上次那次运行没写全）、
    或者某个枚举文本读不出来（数据损坏）。复用要交出的是**上次那次运行的结论**，
    交不出来就明确失败 —— 这里没有「大概可以」的位置。
    """
    records: list[RecordJudgment] = []
    for row in rows:
        items = tuple(
            session.scalars(
                select(JudgmentItemRow)
                .where(JudgmentItemRow.record_id == row.id)
                .order_by(JudgmentItemRow.id)
            ).all()
        )
        if not items:
            return None
        records.append(
            RecordJudgment(
                quality_status=QualityStatus(row.quality_status),
                workflow_status=WorkflowStatus(row.workflow_status),
                judgments=tuple(_judgment_from_row(item) for item in items),
                ctq_veto=bool(row.ctq_veto),
                reason_code=row.reason_code,
                reason=row.reason,
            )
        )
    return tuple(records)


# --------------------------------------------------------------------------- #
# 纯计算段：把内核的三类阻断翻成 `_Block`（不写库、不降级、不舍入重算）          #
# --------------------------------------------------------------------------- #


def _compute(
    *,
    readings: Sequence[Reading],
    spec_items: Sequence[SpecItem],
    field_item_map: Mapping[str, str],
    policy: JudgmentPolicy,
) -> tuple[_KeyedRecord, ...] | _Block:
    """投影 + 判定 + 聚合；三类阻断原样上抛成 `_Block`。

    **禁止** `except: pass`、禁止降级成 `NOT_JUDGED`、禁止舍入后重算（§7 纪律）：
    缺标准 / 版本未命中 / 精度越界都**不是**一次判定结果，「算一算大概是 PASS」
    正是 D-A 那一类病。
    """
    try:
        return _rollup(
            readings=readings,
            spec_items=spec_items,
            field_item_map=field_item_map,
            policy=policy,
        )
    except SpecNotFoundError as exc:
        # 出参的 detail 由**四要素拼**，不 echo `str(exc)`（errors.py:8-9 的纪律）。
        shown = exc.spec_version if exc.spec_version else "<any>"
        return _Block(
            code=BLOCK_SPEC_MISSING,
            detail=(
                f"item_code={exc.item_code};standard_kind={exc.standard_kind.value};"
                f"spec_version={shown}"
            ),
            reason=(
                f"标准里没有 item_code={exc.item_code!r} 的"
                f"{exc.standard_kind.value!r} 标准项（0 条 / >1 条命中），整批阻断（§7）"
            ),
        )
    except InputPrecisionError as exc:
        return _Block(
            code=BLOCK_INPUT_PRECISION_EXCEEDED,
            detail=(
                f"field={exc.field};digits={exc.digits};required={exc.required};limit={exc.limit}"
            ),
            reason=(
                f"进入判定算术的输入 {exc.field} 位数 {exc.digits} 越界"
                f"（需要 {exc.required} 位 / 上限 {exc.limit} 位）："
                f"请先把读数规范化，判定内核不静默舍入（§7）"
            ),
        )
    except _UnresolvedOwnership as exc:
        # 四要素 + 成因：哪一页 / 哪个检测项 / 涉及哪几条读数 / 两种成因里的哪一种
        # （不 echo str(exc)、不 echo 读数原文 —— errors.py:8-9 纪律）。
        if exc.cause == _OWNERSHIP_CAUSE_MULTI_SOURCE:
            reason = (
                f"第 {exc.page_no} 页的读数缺少记录归属（group_key / record_no 为空）⇒ "
                f"回落成「一页一条记录」，而 item_code={exc.item_code!r} 这一项的结论"
                f"要由 {len(exc.field_names)} 条**不同**读数拼出来（FORMULA 的变量落在"
                f"不同的 item_code 上）：无从证明这几条读数属于同一条记录 —— 它们可能"
                f"分属这一页上的两条物理记录。拼装出来的值会被当成一次真实测量去判合格，"
                f"而它在库里与真合格完全同形、事后无从发现 —— 整批阻断"
            )
        else:
            reason = (
                f"第 {exc.page_no} 页的读数缺少记录归属（group_key / record_no 为空）⇒ "
                f"回落成「一页一条记录」，而 item_code={exc.item_code!r} 在这一页有 "
                f"{len(exc.field_names)} 条读数：无从判断它们属于同一条记录的哪一次测量。"
                f"继续取第一条会让其余读数**从未进入判定**，把漏判显示成合格 —— 整批阻断"
            )
        return _Block(
            code=BLOCK_RECORD_OWNERSHIP_UNRESOLVED,
            detail=(
                f"cause={exc.cause};page_no={exc.page_no};item_code={exc.item_code};"
                f"field_names={'|'.join(exc.field_names)}"
            ),
            reason=reason,
        )


# --------------------------------------------------------------------------- #
# 行 → domain 对象                                                             #
# --------------------------------------------------------------------------- #


def _spec_version_of(row: SpecVersionRow) -> SpecVersion:
    """`spec_version` 行 → domain `SpecVersion`；`status` 无兜底（未知 ⇒ raise）。"""
    return SpecVersion(
        spec_version=row.spec_version,
        model_id=row.model_id,
        version_no=row.version_no,
        status=SpecVersionStatus(row.status),
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        published_by=row.published_by,
    )


def _spec_item_of(row: SpecItemRow) -> SpecItem:
    """`spec_item` 行 → domain `SpecItem`；条件由 codec 还原（§11.2，未知类型 fail-closed）。

    **M7 关卡就这一步**（为什么是**阻断**不是告警，见 `_load_spec_items`）：解码**之后**立刻
    拿 `criterion_digest(解码结果)` 去对库里那一枚 `row.criterion_digest`，对不上就
    `raise SpecCodecError`。比的是**内容派生**口径，用的是 codec 自己的 `criterion_digest`
    函数（与 `encode_criterion(...).digest` 逐字同一个值）—— 所以「解码出来的内容」与「库里声称
    的内容」只要分叉就一定测得出来：载荷被改宽（0.05 → 0.50）、被改窄、被整体换掉都一样。
    摘要为空（空串 / `NULL`）同样比不上 ⇒ 同样阻断（理由见 `_load_spec_items` 的 docstring）。

    `detail` 只带结构化身份与「载荷与落库摘要不一致」这一定性说明，不 echo 载荷原文、不把
    两个摘要塞进去（`errors.py:8-9` 纪律，摘要本身不是给人看的诊断材料）。
    """
    criterion = decode_criterion(
        CriterionPayload(row.criterion_type, row.criterion_payload, row.criterion_digest)
    )
    # 解码器自己不比（spec_codec 的 docstring 明写比对由调用方做），读侧这一比才是关卡。
    if criterion_digest(criterion) != row.criterion_digest:
        raise SpecCodecError(
            f"标准项 spec_item_id={row.spec_item_id!r} 的条件载荷与落库摘要不一致"
            f"（载荷能解码，但解码出来的不是落库时那一枚；不得回退成空条件 —— §11.3 第 3 条）"
        )
    return SpecItem(
        spec_item_id=row.spec_item_id,
        spec_version=row.spec_version,
        standard_kind=StandardKind(row.standard_kind),
        item_code=row.item_code,
        item_name=row.item_name,
        unit=row.unit,
        is_ctq=bool(row.is_ctq),
        compare_target=CompareTarget(row.compare_target),
        criterion=criterion,
    )


def _model_id_of(rows: Sequence[_FieldRow]) -> str | None:
    """从读数取型号：要求**非空且全部一致**；否则 `None`（⇒ 整批阻断）。

    型号是版本选择的过滤维度（§4.2 / `versioning.select_spec_version` 的 `model_id`）。
    取值不一致时「取第一条」会把「这批读数跨了型号」这件事实抹掉 —— 版本可能因此选到
    另一个型号的标准上，判定结论无从解释。
    """
    if not rows:
        return None
    bound = {row.model_bound_id or "" for row in rows}
    if len(bound) != 1:
        return None
    (model_id,) = bound
    return model_id or None


def _blocked_outcome(
    batch_id: str, run_id: str, policy_version: str, block: _Block
) -> JudgmentRunOutcome:
    """阻断的统一出参：**无记录、无批次两列、结论表零写入**（§7 / N-5）。

    注意「结论表」三个字：`judgment_record` / `judgment_item` 零写入，但 `judgment_run`
    审计行**已经**由 `_finish_blocked` 写下去了 —— 现场得留得下来。
    """
    return JudgmentRunOutcome(
        batch_id=batch_id,
        run_id=run_id,
        spec_version=None,
        policy_version=policy_version,
        records=(),
        batch=None,
        reused=False,
        blocked_code=block.code,
        blocked_detail=block.detail,
        reason=block.reason,
    )
