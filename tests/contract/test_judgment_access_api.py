"""M4-a2 判定接入层的 HTTP 契约（范围文档 §7 三类阻断 / §9.3 两列出参 / §15.3 幂等）。

本文件只断言**可观测契约**：状态码、稳定码、两列是否**分别**出参、阻断是否真的不产出
判定、同参数重复运行是否复用。它不 import 判定内核、不复算结论（内核已封存）。

* **读侧**（两列分别出 / ``FAIL + PENDING_REVIEW`` / 空批次）用**直接落库的判定行**造场景：
  ``GET`` 的契约是「把库里的记录级两列聚合成批次级两列」，落库行是这条契约的最小充分
  输入，与判定流水线内部怎么跑无关 —— 这样读侧的断言不会被写侧的实现细节牵连。
* **写侧**（三类阻断 / 幂等 / 缺检测日期）走 ``POST``：阻断与幂等都是运行期行为。
* **落库**（E1 一次判定 / E2 幂等 / E4 重复录入）走 ``POST`` 之后**直接 SELECT 原始行**：
  响应体是「服务端说它做了什么」，库里的行才是「它到底做了什么」。这三条原先是仓库外
  的一次性脚本跑出来的，复核方拿不到脚本就复现不了；固化在这里才能一条命令复现。

标准项的条件载荷由 ``src/application/spec_codec.py``（§11.2）自己编码写入，测试不猜
载荷格式，也不猜摘要算法。

SYNTHETIC：批次、读数、标准版本、标准项全部合成（``syn-`` / ``SYNTHETIC`` 前缀）；
数据库与存储根都在 ``tmp_path`` 下，``var/inspection.db`` 从不被本文件触碰。
"""

from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from src.domain.judgment.types import UnilateralUpper
from src.infrastructure.db.base import Base
from src.infrastructure.db.extraction_tables import (
    ExtractedField,
    ScanBatch,
    ScanDocument,
    ScanPage,
)
from src.infrastructure.db.model_tables import ModelMaster

# §10：judgment_* 的时间列是 DateTime + **应用层传 naive UTC**（无 server_default）。
NOW = datetime(2026, 1, 15, 12, 0, 0)
# 既有抽取表沿用带时区的写法（见 tests/contract/test_evidence_query_api.py）。
NOW_UTC = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)
DETECTION_DATE = date(2026, 1, 15)

MODEL_ID = "syn-model-1"
SPEC_VERSION = "SYN-SPEC-V1"
#: 读侧造场景用的占位值（§15.3 的幂等键里它是身份的一部分，但读侧不跑流水线，
#: 落什么值都不会被服务端重算）。
POLICY_VERSION = "syn-policy-digest"
#: §6.3：写侧落库的 `policy_version` 是 `policy_digest(policy)` **内容派生**出来的，
#: 不是调用方传入的常量。`src/api/deps.default_judgment_policy()` 现在这份快照
#: （`JudgmentPolicy(Decimal("0.20"), 28, None, None)`，`unit_table=None` 三态之一）
#: 的摘要逐字钉在这里 —— 钉死它等于钉死「策略没被悄悄换掉」：改 band 比 / 改精度 /
#: 把 `None` 改成 `{}` ⇒ digest 变 ⇒ 本条立刻变红，历史判定行的身份不会被静默改掉。
#: **因此不许用 `startswith` 或长度断言糊过去**：那等于把「策略变了」这件事藏起来。
POLICY_VERSION_DIGEST = "2de891c96b3788ff32aa0a518393eac1875a906041ac261ed04bb40611d9672f"
SPEC_ITEM_ID = "syn-item-1"
ITEM_CODE = "SYN-ITEM-DIAM"
UNMAPPED_ITEM_CODE = "SYN-ITEM-UNMAPPED"
FIELD_NAME = "field_1"
UNIT = "mm"
RECORD_KEY = "p:1"

#: E4 重复录入场景：两条读数**同页 + 同逻辑记录 + 同字段名**（§13.2 的判重键，
#: 与 `validation.py:201` 的 `duplicate_field` 同一个键）。
DUPLICATE_GROUP_KEY = "g1"
DUPLICATE_RECORD_NO = 1
#: §12：`(group_key, record_no)` 齐 ⇒ 优先分支；**两个分支都必须含页身份**（首轮返修
#: P1-2 修掉的缺陷：优先分支原为 `g:{group_key}|r:{record_no}`，不含页号 ⇒ 第 1 页与第 2
#: 页的「组 g / 记录 1」塌缩成同一个 key）。本用例的两条读数都在第 1 页。
DUPLICATE_RECORD_KEY = "p:1|g:g1|r:1"

#: §4.8 reason_code 常量表里与 E1 / E4 相关的三个。
CUSTOMER_LIMIT_VIOLATED = "customer_limit_violated"
DUPLICATE_RECORD = "duplicate_record"
#: 内核第 0 步对「不可信读数」给的码；E4 断言它**不出现**（§13.2 先判重再判定）。
UNTRUSTED_VALUE = "untrusted_value"

#: §9.1：两列的取值域（互不覆盖，这就是 D-9 的形态）。
QUALITY_STATUSES = frozenset({"pass", "fail", "not_judged"})
WORKFLOW_STATUSES = frozenset({"pass", "pending_review", "not_judged"})
#: 规则层四值（项级 ``status``）：合法的项级状态，不是合成串。
RULE_STATUSES = frozenset({"pass", "fail", "indeterminate", "not_judged"})

#: §7：三类阻断的稳定码。
SPEC_MISSING = "SPEC_MISSING"
SPEC_VERSION_NOT_FOUND = "SPEC_VERSION_NOT_FOUND"
SPEC_VERSION_AMBIGUOUS = "SPEC_VERSION_AMBIGUOUS"
INPUT_PRECISION_EXCEEDED = "INPUT_PRECISION_EXCEEDED"
#: 裁定 Q2：读数缺 `field_name`（NULL 或空串）⇒ 整批阻断，与缺标准同通道（409）。
READING_FIELD_NAME_MISSING = "READING_FIELD_NAME_MISSING"
#: 首轮返修 P1-4：**落库失败** ⇒ **500**，与上面那几条 409 **不是同一个通道**
#: （409 说「输入有问题」，500 说「我这边没写成」；分界见本节下方 §4b 的注释）。
PERSIST_FAILED = "PERSIST_FAILED"
#: `_UNKNOWN_BLOCKED` 兜底会吐出来的那个码；本文件用它做**反例**：凡是已知失败模式，
#: 都不许落到这个码上（`test_a_failed_write_is_a_500_persist_failed_and_never_a_reused_pass`）。
UNKNOWN_BLOCKED_CODE = "JUDGMENT_BLOCKED"
#: 第二轮缺陷 4-B：**记录归属无从判定** ⇒ **409**，与上面那几条同通道（这是「输入数据缺
#: 维度」：抽取侧没把 `group_key` / `record_no` 填出来，重试解决不了，不是服务端故障）。
#:
#: 触发条件是「回落分支 + 同码多条」两条同时成立，任一不成立都不触发：
#: 归属四列全缺省 ⇒ 一页被当成一条记录；此时同页同一 `item_code` 有两条及以上读数 ⇒
#: 无从判断它们属于同一条记录的哪一次测量。静默取第一条会让越界的那条**从未进入判定**
#: ⇒ 把「漏判」显示成「合格」。四列一旦填上就走优先分支，本码自动不触发。
RECORD_OWNERSHIP_UNRESOLVED = "RECORD_OWNERSHIP_UNRESOLVED"
#: 4-B 场景的**第二条**读数：必须与 ``FIELD_NAME`` **不同名**。
#:
#: 同名字段的两条读数会先撞 §13.2 的判重（判重键含 `field_name`）⇒ 走 E4 的
#: `duplicate_record` 那条路，那是**另一个码**。本码的分叉点只在「不同读数 + 同码 +
#: 归属未定」，所以这里刻意用第二个字段名。
OWNERSHIP_FIELD_B = "field_2"
#: 4-B 反例用的记录归属（`group_key` / `record_no` 填上 ⇒ 优先分支）。
#:
#: 不复用 ``DUPLICATE_GROUP_KEY`` / ``DUPLICATE_RECORD_NO``：那一组常量属于 E4 的重复
#: 归属键场景，混用会让「这条是被判重拦下的、还是被归属拦下的」读不出来（无 git 工程里
#: 证据就是靠这些名字区分的）。
OWNERSHIP_GROUP_KEY = "syn-ownership-g"
OWNERSHIP_RECORD_NO = 7
#: §7 / N-5：与「缺标准」同通道的阻断码（都走 409）。
VERSION_BLOCK_CODES = frozenset({SPEC_MISSING, SPEC_VERSION_NOT_FOUND, SPEC_VERSION_AMBIGUOUS})

#: 61 位有效数字 > ``INPUT_PRECISION_BOUND``(60) ⇒ 内核 raise ``InputPrecisionError``。
PRECISION_OVERFLOW_VALUE = "0." + "1" * 61

#: §10：本文件要用到的 5 张表（首轮返修新增第 5 张：判定运行 / 审计）。
JUDGMENT_TABLES = ("spec_version", "spec_item", "judgment_record", "judgment_item", "judgment_run")


@pytest.fixture(autouse=True)
def judgment_schema(demo_factory: sessionmaker[Session]) -> None:
    """把 §10 的 4 张表补建进这个用例的临时库。

    conftest 的 ``create_all`` 只在表模块已被 import 时看得见它们，而表模块是**本轮要新建
    的实现**；这里显式 import + 补建，用例就能在缺实现时**逐条红**，而不是整文件收集失败
    把同批的迁移用例一起挡住。
    """
    from src.infrastructure.db import judgment_tables  # noqa: F401  (§16.1)

    # SQLAlchemy 2.0 的 sessionmaker 暴露的是 `.kw`，不是 1.x 的 `.kwargs`
    # （本仓 conftest.py:61 的 demo_factory 是标准 sessionmaker）。
    engine = demo_factory.kw["bind"]
    Base.metadata.create_all(engine, tables=[_table(name) for name in JUDGMENT_TABLES])


# -- 落库助手（§10 的列名是契约，ORM 类名不是） ----------------------------------------


def _table(name: str) -> Any:
    """按 §10 的表名取 Core 表对象；不依赖实现里的 ORM 类名。"""
    table = Base.metadata.tables.get(name)
    assert table is not None, f"§10 的表 {name} 不在 Base.metadata 里（judgment_tables 未登记？）"
    return table


def _insert(factory: sessionmaker[Session], table: str, **values: Any) -> None:
    with factory() as session:
        session.execute(_table(table).insert().values(**values))
        session.commit()


def _record_count(factory: sessionmaker[Session], batch_id: str) -> int:
    """该批次已落库的判定记录条数（阻断 ⇒ 必须为 0）。"""
    records = _table("judgment_record")
    with factory() as session:
        counted = session.scalar(
            select(func.count()).select_from(records).where(records.c.batch_id == batch_id)
        )
    return int(counted or 0)


def _rows_of(factory: sessionmaker[Session], statement: Any) -> list[dict[str, Any]]:
    """执行一条 SELECT 并原样返回行字典（列名 → 值），**不**经过 ORM 对象。

    为什么取 Core 行而不是 ORM 对象：`judgment_*` 的**列**是 §10 的契约，ORM 类不是；
    直接按列名取，顺带证明「落进去的值就是列里存的值」（没有属性名 ↔ 列名的夹层）。
    """
    with factory() as session:
        rows = session.execute(statement).mappings().all()
    return [dict(row) for row in rows]


def _record_rows(factory: sessionmaker[Session], batch_id: str) -> list[dict[str, Any]]:
    """该批次已落库的 `judgment_record` 原始行（§10.3）。"""
    records = _table("judgment_record")
    statement = select(records).where(records.c.batch_id == batch_id).order_by(records.c.id)
    return _rows_of(factory, statement)


def _item_rows(factory: sessionmaker[Session], batch_id: str) -> list[dict[str, Any]]:
    """该批次已落库的 `judgment_item` 原始行（§10.4）。

    归属走 `record_id IN (本批次的 record.id)` 子查询，**不**用 `record_id LIKE
    'batch_id%'`：后者靠 id 前缀猜归属，前缀一变就静默变成 0 行（实测踩到过）。
    """
    records = _table("judgment_record")
    items = _table("judgment_item")
    statement = (
        select(items)
        .where(items.c.record_id.in_(select(records.c.id).where(records.c.batch_id == batch_id)))
        .order_by(items.c.id)
    )
    return _rows_of(factory, statement)


def _run_rows(factory: sessionmaker[Session], batch_id: str) -> list[dict[str, Any]]:
    """该批次已落库的 `judgment_run` 原始行（首轮返修新增：运行 / 审计）。

    **阻断也要有一行**：复核方判「不通过」的第一条理由就是「阻断只返回 HTTP 错误、
    结果只存 digest ⇒ 无法从库里重建当时的输入与策略」。`status="blocked"` 那一行
    带 `blocked_code` / `blocked_detail`，才是可复查的阻断记录。
    """
    runs = _table("judgment_run")
    statement = (
        select(runs).where(runs.c.batch_id == batch_id).order_by(runs.c.finished_at, runs.c.id)
    )
    return _rows_of(factory, statement)


def _current_run_rows(factory: sessionmaker[Session], batch_id: str) -> list[dict[str, Any]]:
    """该批次 `is_current=True` 的运行行；**同一批次只允许恰好一条**。"""
    return [row for row in _run_rows(factory, batch_id) if bool(row["is_current"])]


def _seed_run(
    factory: sessionmaker[Session],
    *,
    batch_id: str,
    run_id: str = "syn-run-1",
    spec_version: str | None = SPEC_VERSION,
    policy_version: str = POLICY_VERSION,
    input_digest: str = "",
    status: str = "ok",
    blocked_code: str | None = None,
    blocked_detail: str | None = None,
    record_count: int = 1,
    is_current: bool = True,
) -> None:
    """首轮返修新增的 `judgment_run` 一行：一次判定运行的**独立记录**。"""
    _insert(
        factory,
        "judgment_run",
        id=run_id,
        batch_id=batch_id,
        spec_version=spec_version,
        policy_version=policy_version,
        input_digest=input_digest,
        status=status,
        blocked_code=blocked_code,
        blocked_detail=blocked_detail,
        record_count=record_count,
        is_current=is_current,
        started_at=NOW,
        finished_at=NOW,
    )


def _update_spec_version_window(
    factory: sessionmaker[Session],
    *,
    spec_version: str,
    effective_to: date | None,
) -> None:
    """改一个标准版本的生效窗口（用来让**另一个**版本成为当次生效版本）。

    为什么改窗口而不是改 `status`：§4「废止不影响历史判定记录」—— `retired`
    仍然参与版本选择，改 status 到 retired **换不掉**生效版本。
    """
    versions = _table("spec_version")
    with factory() as session:
        session.execute(
            versions.update()
            .where(versions.c.spec_version == spec_version)
            .values(effective_to=effective_to)
        )
        session.commit()


def _criterion_payload_and_digest(criterion: Any) -> tuple[str, str]:
    """用 §11.2 的 codec 把条件编成 ``(criterion_payload, criterion_digest)``。

    契约是「行必须由 codec 自己写」，不是「入口必须叫某个名字」，所以按名字试两种拼写；
    都取不到就直接红，而不是退回手写载荷（手写载荷一旦与 codec 的解码口径不一致，
    判定会在读侧静默失败）。
    """
    from src.application import spec_codec

    payload: str | None = None
    for name in ("encode_criterion", "encode"):
        entry = getattr(spec_codec, name, None)
        if callable(entry):
            encoded = entry(criterion)
            # 编码入口返回的是 CriterionPayload NamedTuple，落库要的是它的 `payload` 字段，
            # **不是** `str(整个 NamedTuple)` —— 后者会把 repr 写进 criterion_payload，
            # 读侧 decode_criterion 必然解析失败（这是 SQL/编码用法错误，不是实现缺陷）。
            payload = str(getattr(encoded, "payload", encoded))
            break
    assert payload is not None, "spec_codec 未暴露条件编码入口（§11.2）"
    for name in ("criterion_digest", "digest_criterion"):
        entry = getattr(spec_codec, name, None)
        if callable(entry):
            return payload, str(entry(criterion))
    return payload, sha256(payload.encode("utf-8")).hexdigest()


# -- 造场景 ------------------------------------------------------------------------------


def _field_values(page_id: str, field_id: str, reading: dict[str, Any]) -> dict[str, Any]:
    normalized: str | None = reading.get("normalized_value")
    values: dict[str, Any] = {
        "id": field_id,
        "page_id": page_id,
        "field_name": reading["field_name"],
        "raw_text": reading.get("raw_text", normalized or ""),
        "normalized_value": normalized,
        "unit": reading.get("unit", UNIT),
        "value_qualifier": "none",
        "value_uncertainty": None,
        "uncertainty_invalid": False,
        "confidence": 0.95,
        "bbox_x": None,
        "bbox_y": None,
        "bbox_width": None,
        "bbox_height": None,
        "bbox_clipped": False,
        "provider_bbox_raw_x": None,
        "provider_bbox_raw_y": None,
        "provider_bbox_raw_width": None,
        "provider_bbox_raw_height": None,
        "provider_bbox_space": "ORIG",
        "transform_ref": "identity",
        "provider": "mock",
        "provider_version": "synthetic-1",
        "source": "table_cell",
        # §12：记录归属四列留 NULL ⇒ 回落到「一页一条记录」的分支。
        "group_key": None,
        "record_no": None,
        "row_no": None,
        "col_no": None,
        "needs_review": False,
        "review_reasons": "[]",
        "anomalies": "[]",
        "suggestions": "[]",
        "model_bound_id": MODEL_ID,
        "model_state": "bound",
        "model_binding_basis": "exact",
        "model_template_applied": False,
        "model_evidence": None,
        "model_guard": None,
        "created_at": NOW_UTC,
        "updated_at": NOW_UTC,
    }
    values.update(reading.get("overrides", {}))
    return values


def _seed_model(factory: sessionmaker[Session]) -> None:
    """一枚合成型号主数据：读数的 ``model_bound_id`` 指向它（库里唯一的型号来源）。"""
    with factory() as session:
        if session.get(ModelMaster, MODEL_ID) is not None:
            return  # 一个库里只需要一枚；重复调用是幂等的
        session.add(
            ModelMaster(
                id=MODEL_ID,
                model_code="SYN-A100",
                name="SYNTHETIC SYN-A100",
                category="cell",
                status="enabled",
                effective_from=date(2024, 1, 1),
                effective_to=None,
                source="synthetic",
                created_by="synth-tester",
                created_at=NOW_UTC,
                updated_at=NOW_UTC,
            )
        )
        session.commit()


def _seed_batch(
    factory: sessionmaker[Session],
    *,
    batch_id: str,
    readings: tuple[dict[str, Any], ...],
    detection_date: date | None = DETECTION_DATE,
) -> None:
    """一个合成批次：一份文档、一页、若干读数（``detection_date`` 可为 None）。"""
    page_id = f"{batch_id}-page-1"
    _seed_model(factory)
    with factory() as session:
        session.add(
            ScanBatch(
                id=batch_id,
                owner_user_id="fixture-user",
                source="upload",
                uploaded_by="synth-tester",
                file_name="syn-page-1.png",
                file_digest=sha256(batch_id.encode("utf-8")).hexdigest(),
                ingest_identity=sha256(b"img\x1f" + batch_id.encode("utf-8")).hexdigest(),
                digest_protocol="page-bundle-v1",
                byte_size=64,
                page_count=1,
                status="done",
                attempt_count=1,
                failed_stage=None,
                failure_reason=None,
                detection_date=detection_date,
                detection_date_source=None if detection_date is None else "manual",
                trace_id=f"syn-trace-{batch_id}",
                attempt_token=f"syn-token-{batch_id}",
                created_at=NOW_UTC,
                updated_at=NOW_UTC,
            )
        )
        session.add(
            ScanDocument(
                id=f"{batch_id}-doc-0",
                batch_id=batch_id,
                slot_no=0,
                file_name="syn-page-1.png",
                storage_prefix=f"{batch_id}/doc-0",
                mime="image/png",
                extension="png",
                byte_size=64,
                page_count=1,
                digest=sha256(batch_id.encode("utf-8")).hexdigest(),
                created_at=NOW_UTC,
                updated_at=NOW_UTC,
            )
        )
        session.add(
            ScanPage(
                id=page_id,
                document_id=f"{batch_id}-doc-0",
                page_no=1,
                orig_path=f"{batch_id}/doc-0/orig/page-1.png",
                page_digest=sha256(page_id.encode("utf-8")).hexdigest(),
                byte_size=64,
                derived_path=None,
                derived_digest=None,
                params_digest=None,
                dpi=300,
                width=800,
                height=600,
                layout_type="table",
                transform_ref="identity",
                created_at=NOW_UTC,
                updated_at=NOW_UTC,
            )
        )
        for index, reading in enumerate(readings):
            values = _field_values(page_id, f"{page_id}-field-{index}", reading)
            session.add(ExtractedField(**values))
        session.commit()


def _seed_spec_version(
    factory: sessionmaker[Session],
    *,
    spec_version: str = SPEC_VERSION,
    model_id: str = MODEL_ID,
    status: str = "effective",
    effective_from: date = date(2026, 1, 1),
    effective_to: date | None = None,
    version_no: str = "V1",
) -> None:
    """§10.1：一枚合成标准版本。"""
    _insert(
        factory,
        "spec_version",
        id=f"{spec_version}-{version_no}-{model_id}",
        spec_version=spec_version,
        model_id=model_id,
        version_no=version_no,
        status=status,
        effective_from=effective_from,
        effective_to=effective_to,
        published_by="synth-tester",
        created_at=NOW,
        updated_at=NOW,
    )


def _seed_spec_item(
    factory: sessionmaker[Session],
    *,
    spec_item_id: str = SPEC_ITEM_ID,
    spec_version: str = SPEC_VERSION,
    item_code: str = ITEM_CODE,
    criterion: Any = None,
    unit: str | None = UNIT,
    is_ctq: bool = False,
) -> None:
    """§10.2：一条合成标准项；条件载荷与摘要由 codec 写（§11.2）。"""
    used = UnilateralUpper(usl=Decimal("0.05"), closed=True) if criterion is None else criterion
    payload, digest = _criterion_payload_and_digest(used)
    _insert(
        factory,
        "spec_item",
        id=f"{spec_item_id}-{item_code}",
        spec_item_id=spec_item_id,
        spec_version=spec_version,
        standard_kind="customer",
        item_code=item_code,
        item_name=f"SYNTHETIC {item_code}",
        unit=unit,
        is_ctq=is_ctq,
        compare_target="measured",
        criterion_type=type(used).__name__,
        criterion_payload=payload,
        criterion_digest=digest,
        created_at=NOW,
        updated_at=NOW,
    )


def _seed_judgment(
    factory: sessionmaker[Session],
    *,
    batch_id: str,
    quality_status: str,
    workflow_status: str,
    items: tuple[dict[str, Any], ...] = (),
    run_id: str = "syn-run-1",
    input_digest: str = "",
) -> None:
    """§10.3 / §10.4：直接落一条记录级判定（+ 项级行），供读侧契约使用。

    同一条记录**必须**配一枚 `judgment_run`（`is_current=True`、同一个 `run_id`）：
    首轮返修后「当前结果」的定义是**当前运行指向的那批行**，没有运行指向的行不再参与
    `GET .../judgments` 的汇总（否则历史与当前又混在一起）。
    """
    record_id = f"{batch_id}-rec-1"
    _seed_run(
        factory,
        batch_id=batch_id,
        run_id=run_id,
        spec_version=SPEC_VERSION,
        policy_version=POLICY_VERSION,
        status="ok",
        record_count=1,
        is_current=True,
    )
    _insert(
        factory,
        "judgment_record",
        id=record_id,
        batch_id=batch_id,
        record_key=RECORD_KEY,
        run_id=run_id,
        spec_version=SPEC_VERSION,
        policy_version=POLICY_VERSION,
        input_digest=input_digest,
        quality_status=quality_status,
        workflow_status=workflow_status,
        duplicate=False,
        ctq_veto=False,
        reason_code="major_deviation",
        reason="SYNTHETIC 记录级原因",
        created_at=NOW,
        updated_at=NOW,
    )
    for index, item in enumerate(items):
        _insert(
            factory,
            "judgment_item",
            id=f"{record_id}-item-{index}",
            record_id=record_id,
            spec_item_id=SPEC_ITEM_ID,
            spec_version=SPEC_VERSION,
            policy_version=POLICY_VERSION,
            standard_kind="customer",
            compare_target="measured",
            judgment_type="unilateral_upper",
            is_ctq=False,
            status=item.get("status", "fail"),
            measured=item.get("measured", "0.09"),
            measured_low=item.get("measured_low", "0.09"),
            measured_high=item.get("measured_high", "0.09"),
            measured_low_closed=True,
            measured_high_closed=True,
            allowed_low=None,
            allowed_high=item.get("allowed_high", "0.05"),
            allowed_low_closed=True,
            allowed_high_closed=True,
            nominal=None,
            deviation=item.get("deviation", "0.04"),
            usl=item.get("usl", "0.05"),
            lsl=None,
            exception_type="major_deviation",
            severity=item.get("severity", "major"),
            reason_code="major_deviation",
            reason="SYNTHETIC 项级原因",
            created_at=NOW,
        )


def _post(
    client: TestClient,
    batch_id: str,
    *,
    field_item_map: dict[str, str] | None = None,
) -> Any:
    """§9.3 的运行入口：``POST /api/v1/batches/{batch_id}/judgments``。"""
    body: dict[str, Any] = {"field_item_map": dict(field_item_map or {})}
    return client.post(f"/api/v1/batches/{batch_id}/judgments", json=body)


def _get(client: TestClient, batch_id: str) -> Any:
    """§9.3 的查询入口：``GET /api/v1/batches/{batch_id}/judgments``。"""
    return client.get(f"/api/v1/batches/{batch_id}/judgments")


def _all_strings(node: Any) -> Iterator[str]:
    """递归遍历响应体里的每个字符串（含 dict 的键）。"""
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _all_strings(value)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _all_strings(item)
    elif isinstance(node, str):
        yield node


def assert_no_synthesised_status(body: Any) -> None:
    """D-9：出参里不得出现 ``fail_pending`` 一类合成串（两列不许被压回一列）。"""
    for text in _all_strings(body):
        if "pending" in text:
            assert text == "pending_review", f"疑似合成状态串：{text!r}"


# -- 1. 两列分别出 ----------------------------------------------------------------------


def test_a_judged_batch_exposes_two_separate_columns_and_no_synthesised_one(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """§9.3：``quality_status`` 与 ``workflow_status`` 是两个字段，没有合成的 ``status``。"""
    _seed_batch(demo_factory, batch_id="syn-batch-a", readings=({"field_name": FIELD_NAME},))
    _seed_judgment(
        demo_factory,
        batch_id="syn-batch-a",
        quality_status="fail",
        workflow_status="pending_review",
        items=({"status": "fail"},),
    )

    body = _get(api_client, "syn-batch-a").json()
    assert "quality_status" in body, sorted(body)
    assert "workflow_status" in body, sorted(body)
    assert "status" not in body, sorted(body)
    assert body["quality_status"] in QUALITY_STATUSES, body["quality_status"]
    assert body["workflow_status"] in WORKFLOW_STATUSES, body["workflow_status"]

    records = body["records"]
    assert records, "已判定的批次必须带出记录"
    for record in records:
        assert "quality_status" in record, sorted(record)
        assert "workflow_status" in record, sorted(record)
        assert "status" not in record, sorted(record)
        for item in record.get("items", ()):
            if "status" in item:
                assert item["status"] in RULE_STATUSES, item["status"]
    assert_no_synthesised_status(body)


# -- 2. FAIL + PENDING_REVIEW 组合可达 ---------------------------------------------------


def test_fail_with_pending_review_is_reachable(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """§9.1 / D-9：一项 FAIL ⇒ ``quality=fail`` 且 ``workflow=pending_review``（不是被压平）。"""
    _seed_batch(demo_factory, batch_id="syn-batch-a", readings=({"field_name": FIELD_NAME},))
    _seed_judgment(
        demo_factory,
        batch_id="syn-batch-a",
        quality_status="fail",
        workflow_status="pending_review",
        items=({"status": "fail"},),
    )

    body = _get(api_client, "syn-batch-a").json()
    assert body["quality_status"] == "fail", body
    assert body["workflow_status"] == "pending_review", body

    record = body["records"][0]
    assert record["quality_status"] == "fail", record
    assert record["workflow_status"] == "pending_review", record
    assert [item["status"] for item in record["items"]] == ["fail"], record


# -- 3. 空批次不 PASS ---------------------------------------------------------------------


def test_a_batch_without_any_judgment_is_not_judged_not_pass(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """§8：空输入聚合 ⇒ 两列 ``not_judged``，**不得** ``pass``。"""
    _seed_batch(demo_factory, batch_id="syn-batch-a", readings=({"field_name": FIELD_NAME},))

    response = _get(api_client, "syn-batch-a")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["quality_status"] == "not_judged", body
    assert body["workflow_status"] == "not_judged", body
    assert body["records"] == [], body


# -- 4. 三类阻断 ---------------------------------------------------------------------------


def test_a_missing_spec_blocks_the_batch_with_409(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """§7：标准里没有该读数要的项 ⇒ 409 ``SPEC_MISSING``，且不落任何判定行。"""
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    # 标准版本生效中，但项码对不上 ⇒ 0 条命中 ⇒ SpecNotFoundError。
    _seed_spec_item(demo_factory, item_code=UNMAPPED_ITEM_CODE)

    response = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == SPEC_MISSING, body
    assert body.get("quality_status") != "pass", body
    assert _record_count(demo_factory, "syn-batch-a") == 0


def test_a_version_that_is_not_in_force_blocks_the_batch_with_409(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """§7：检测日期上没有生效版本 ⇒ 409 ``SPEC_VERSION_NOT_FOUND``。"""
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    # 半开区间 [effective_from, effective_to)：这条还没生效。
    _seed_spec_version(demo_factory, effective_from=date(2027, 1, 1))
    _seed_spec_item(demo_factory)

    response = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == SPEC_VERSION_NOT_FOUND, body
    assert body.get("quality_status") != "pass", body
    assert _record_count(demo_factory, "syn-batch-a") == 0


def test_two_versions_in_force_block_the_batch_with_409(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """§7：同时生效两个版本 ⇒ 409 ``SPEC_VERSION_AMBIGUOUS``（不取最新一条蒙过去）。"""
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory, spec_version="SYN-SPEC-V1", version_no="V1")
    _seed_spec_version(demo_factory, spec_version="SYN-SPEC-V2", version_no="V2")
    _seed_spec_item(demo_factory)

    response = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == SPEC_VERSION_AMBIGUOUS, body
    assert body.get("quality_status") != "pass", body
    assert _record_count(demo_factory, "syn-batch-a") == 0


def test_input_precision_overflow_blocks_the_batch_with_422(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """§7：输入位数越界 ⇒ 422 ``INPUT_PRECISION_EXCEEDED``（不静默舍入后重算）。"""
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": PRECISION_OVERFLOW_VALUE},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)

    response = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == INPUT_PRECISION_EXCEEDED, body
    assert body.get("quality_status") != "pass", body
    assert _record_count(demo_factory, "syn-batch-a") == 0


def test_a_reading_without_a_field_name_blocks_the_batch_with_409(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """裁定 Q2：读数 → 标准项方向找不着 ⇒ 整批阻断，与 `SPEC_MISSING` 同通道（409）。

    与「标准里有、读数没有」是**相反的两个方向**，不能共用一种处置：后者是「标准项 → 读数」
    找不着（允许，降级为 `NOT_JUDGED`），前者是「读数 → 标准项」找不着 —— 无从判断这条读数
    是噪声还是漏配映射，静默跳过就等于承认有一半读数没被读懂。`field_name` 为 `NULL` 或
    空串都一样：都无从映射。
    """
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": None, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)

    response = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == READING_FIELD_NAME_MISSING, body
    assert body.get("quality_status") != "pass", body
    assert _record_count(demo_factory, "syn-batch-a") == 0


# -- 4b. 落库失败 ⇒ **500**，与上面那几条 409 分界 ------------------------------------------
#
# **409 与 500 的分界（首轮返修裁定，写在这里是因为用例是最难绕过的地方）**：
# 409 说的是「输入有问题，你改完再来」；500 说的是「我这边没写成，重试或找管理员」。
# 把持久化失败混进 409 ⇒ 把**我的故障**说成**调用方的输入问题**；让它落进
# `_UNKNOWN_BLOCKED`（409 + `JUDGMENT_BLOCKED`）⇒ 把一次明确的失败洗成「语义不明的
# 通用判定阻断」，运维侧看不出该去查数据库还是去查输入。未登记码才配用通用兜底，
# **已知失败模式不许**。


def test_a_failed_write_is_a_500_persist_failed_and_never_a_reused_pass(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """首轮返修 P1-4：一行都没落进去 ⇒ 500 `PERSIST_FAILED`，**不是**「已复用 + 结论体」。

    旧实现 `except SQLAlchemyError: return True` 把「落库失败」报成「命中幂等」，再配上本次
    刚算出来的结论 ⇒ **凭空生成一次判定**，而库里一行都没有。这类谎最危险：它不需要主动编
    结论，只要把一次失败**分类错**就够了。

    失败用**真实的库故障**造，不 mock：把 `judgment_item` 表从这个用例的临时库里 DROP 掉，
    写事务 commit 必然抛 `OperationalError`（`SQLAlchemyError` 的子类）。
    """
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)
    # `demo_factory.kw["bind"]` 就是本用例那个 tmp_path 库（conftest.py:61 的 sessionmaker）。
    _table("judgment_item").drop(demo_factory.kw["bind"])

    response = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert response.status_code == 500, response.text
    body = response.json()
    # **必须断言 `code`**：只断言 500 的话，将来有人把这码挪回 `_UNKNOWN_BLOCKED` 抓不到 —
    # 而「掉进通用兜底」正是本次要堵的那个洞。
    assert body["code"] == PERSIST_FAILED, body
    assert body["code"] != UNKNOWN_BLOCKED_CODE, body
    assert body.get("quality_status") != "pass", body
    assert _record_rows(demo_factory, "syn-batch-a") == [], "落库失败 ⇒ 结论行零写入"

    # §7 收紧后的一条硬要求：**阻断本身也要留痕** —— `judgment_run` 一行
    # `status="blocked"` 且带 `blocked_code`，否则明天没人能重建「这一批为什么既没
    # 结论也没记录」。这也是本条与「返回 500 就完事」的区别。
    runs = _run_rows(demo_factory, "syn-batch-a")
    assert [row["status"] for row in runs] == ["blocked"], runs
    assert runs[0]["blocked_code"] == PERSIST_FAILED, runs[0]


# -- 5. 幂等 -------------------------------------------------------------------------------


def test_a_second_identical_run_is_reused_and_inserts_nothing(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """§15.3：同参数重复运行 ⇒ 命中幂等键 ⇒ ``reused=True``，不重复插入。"""
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)

    first = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["reused"] is False, first_body
    assert "quality_status" in first_body and "workflow_status" in first_body, sorted(first_body)
    assert "status" not in first_body, sorted(first_body)
    assert first_body["spec_version"] == SPEC_VERSION, first_body
    assert first_body["run_id"], first_body
    counted = _record_count(demo_factory, "syn-batch-a")
    assert counted >= 1, "首次运行必须落库至少一条记录"

    second = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert second_body["reused"] is True, second_body
    assert _record_count(demo_factory, "syn-batch-a") == counted, "重复运行不得再插一行"


# -- 6. 缺 detection_date ⇒ 整批阻断 --------------------------------------------------------


def test_a_batch_without_a_detection_date_is_blocked_and_stays_not_judged(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """N-5：``detection_date`` 缺失 ⇒ 整批阻断（与缺标准同通道），两列保持 ``not_judged``。"""
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
        detection_date=None,
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)

    response = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert response.status_code == 409, response.text
    assert response.json()["code"] in VERSION_BLOCK_CODES, response.json()
    assert response.json().get("quality_status") != "pass", response.json()
    assert _record_count(demo_factory, "syn-batch-a") == 0

    detail = _get(api_client, "syn-batch-a")
    assert detail.status_code == 200, detail.text
    assert detail.json()["quality_status"] == "not_judged", detail.json()
    assert detail.json()["workflow_status"] == "not_judged", detail.json()


# -- 7. E1 / E2 / E4：落库原始行（常驻版证据） ----------------------------------------------
#
# 这一节的断言**直接 SELECT 库里的行**，不看响应体就算完：响应体是「服务端说它做了
# 什么」，库里的行才是「它到底做了什么」（§15 写事务的产物）。三条用例原先是一次性
# 脚本跑出来的，脚本在仓库外 ⇒ 独立复核方拿到包也复现不了，那些原始行只是「我声称
# 我见过」。固化成常驻用例后，一条命令即可复现。


def test_judgment_run_persists_record_and_item_rows(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """E1：一次判定 ⇒ 库里躺着一行 `judgment_record` + 一行 `judgment_item`（§10.3/§10.4）。

    断言的是**列值本身**：`spec_version` 是当次生效版本、`policy_version` 是 §6.3
    内容派生的策略摘要（逐字钉死，策略被悄悄改动就红）、两列**分别**是
    `fail` / `pending_review`（D-9，不许只断言一列）、项级审计列是十进制文本
    （`measured=0.09` 对 `allowed_high=0.05` / `usl=0.05`）。
    """
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)

    response = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["reused"] is False, body
    assert body["spec_version"] == SPEC_VERSION, body
    assert body["policy_version"] == POLICY_VERSION_DIGEST, body
    assert body["quality_status"] == "fail", body
    assert body["workflow_status"] == "pending_review", body

    records = _record_rows(demo_factory, "syn-batch-a")
    assert len(records) == 1, records
    record = records[0]
    assert record["batch_id"] == "syn-batch-a", record
    # 分组四列留 NULL ⇒ §12 回落分支「一页一条记录」。
    assert record["record_key"] == RECORD_KEY, record
    assert record["spec_version"] == SPEC_VERSION, record
    assert record["policy_version"] == POLICY_VERSION_DIGEST, record
    assert record["quality_status"] == "fail", record
    assert record["workflow_status"] == "pending_review", record
    assert bool(record["duplicate"]) is False, record
    assert bool(record["ctq_veto"]) is False, record
    assert record["reason_code"] == CUSTOMER_LIMIT_VIOLATED, record
    assert record["run_id"], record

    items = _item_rows(demo_factory, "syn-batch-a")
    assert len(items) == 1, items
    item = items[0]
    assert item["record_id"] == record["id"], item
    assert item["spec_version"] == SPEC_VERSION, item
    assert item["policy_version"] == POLICY_VERSION_DIGEST, item
    assert item["status"] == "fail", item
    assert item["measured"] == "0.09", item
    assert item["allowed_high"] == "0.05", item
    assert item["usl"] == "0.05", item
    assert item["severity"], item
    assert item["reason_code"] == CUSTOMER_LIMIT_VIOLATED, item


def test_second_run_is_idempotent(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """E2：同参数第二次运行 ⇒ `reused=True`、行数不翻倍、既有行保留首次的 `run_id`。

    §15.3 的两条纪律在这里分开钉（**首轮返修 P1-3 / P1-4 之后的口径**）：

    * 幂等命中 ⇒ 出参必须是**那次已保存运行**的 `run_id` 与既有结论，所以第二次的
      `run_id` **必须等于**第一次的。旧口径（「新生成一枚 run_id、返回本次算的结论、
      却沿用库里的旧行」）会把「本次一行都没写进去」报成「已复用」，并让这一次运行
      拿到一个不属于任何已保存运行的编号 —— 这正是 P1-3 / P1-4 报的病；
    * 库里那行的 `run_id` **保持首值**：幂等命中时一行都不写，不覆盖历史行。

    （「每次运行服务端新生成 run_id、调用方不得自带」这条**仍然存在**：它约束的是
    首次落库的那次运行；复用不是一次新的落库，所以不新生成。）
    """
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)

    first = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["reused"] is False, first_body
    first_run_id = first_body["run_id"]
    assert first_run_id, first_body
    first_records = _record_rows(demo_factory, "syn-batch-a")
    first_items = _item_rows(demo_factory, "syn-batch-a")
    assert len(first_records) == 1, first_records
    assert len(first_items) == 1, first_items
    stored_run_id = first_records[0]["run_id"]

    second = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert second_body["reused"] is True, second_body
    # 「复用的这一趟没有新编号」：出参的 run_id 就是那次已保存运行的那枚。
    assert second_body["run_id"] == first_run_id, second_body
    assert second_body["run_id"] == stored_run_id, second_body
    assert second_body["spec_version"] == SPEC_VERSION, second_body
    assert second_body["policy_version"] == POLICY_VERSION_DIGEST, second_body

    second_records = _record_rows(demo_factory, "syn-batch-a")
    second_items = _item_rows(demo_factory, "syn-batch-a")
    assert len(second_records) == len(first_records), second_records
    assert len(second_items) == len(first_items), second_items
    assert second_records[0]["run_id"] == stored_run_id, second_records
    assert second_records[0]["quality_status"] == "fail", second_records
    assert second_records[0]["workflow_status"] == "pending_review", second_records


def test_changing_the_standard_content_under_the_same_version_is_never_reused(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """第二轮缺陷 3：`spec_version` 是版本**身份**，不是版本**内容**。

    幂等键里标准侧原先只有 `spec_version` 字符串；`spec_item.criterion_digest` 是内容
    派生摘要，但全仓**只写不读**（`decode_criterion` 明写不校验它）。于是同一个版本
    字符串下把 `usl` 从 `0.05` 改到 `0.001`（或新增一个必检项）⇒ 重跑仍命中幂等键
    ⇒ `reused=True`、库里冻结的还是旧结论，新项根本不落库。

    修法：把标准**内容**摘要并入 `input_digest`（唯一键第五列）⇒ 内容一变摘要就变
    ⇒ 不复用、写新行 ⇒ **一行 SQL 迁移都不需要**。

    本用例走的是「改判据」这条最硬的路径：身份字符串一字不改，只改 `criterion_payload`
    与 `criterion_digest`。
    """
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.01"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)

    first = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["reused"] is False, first_body
    assert first_body["quality_status"] == "pass", first_body
    assert len(_record_rows(demo_factory, "syn-batch-a")) == 1, "首次运行落一行"

    # 同一个 `spec_version` 字符串 ⇒ 只把条件内容改紧（usl 0.05 → 0.001），身份不变。
    tightened = UnilateralUpper(usl=Decimal("0.001"), closed=True)
    payload, digest = _criterion_payload_and_digest(tightened)
    spec_item = _table("spec_item")
    with demo_factory() as session:
        session.execute(
            spec_item.update()
            .where(spec_item.c.id == f"{SPEC_ITEM_ID}-{ITEM_CODE}")
            .values(criterion_payload=payload, criterion_digest=digest)
        )
        session.commit()

    second = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert second.status_code == 200, second.text
    second_body = second.json()

    assert second_body["reused"] is False, (
        f"同版本内容改了仍被判复用 ⇒ 库里冻结的是旧结论：{second_body}"
    )
    assert second_body["quality_status"] == "fail", f"沿用旧结论而不是按新判据重判：{second_body}"
    rows = _record_rows(demo_factory, "syn-batch-a")
    assert len(rows) == 2, f"必须新写一行、与旧行并存，而不是覆盖：{rows}"
    assert sorted(row["quality_status"] for row in rows) == ["fail", "pass"], rows


def test_duplicate_reading_routes_to_manual_review(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """E4：同页 + 同记录 + 同字段名出现两次 ⇒ `duplicate=1` / 两列 `fail`+`pending_review`。

    两条读数**都不**带 `needs_review`、也不带 `duplicate_field` 证据：判重是 §13.2
    在判定**之前**按字段归属元组算出来的，不是从证据文本里读出来的。

    末两条断言是「先判重再判定」的**顺序自证**：顺序反了的话，内核第 0 步会先把这条
    读数短路成 `NOT_JUDGED / untrusted_value`，「重复录入，转人工复核」那条分支
    永远到不了 —— 缺了它们，顺序反了照样绿。
    """
    ownership = {"group_key": DUPLICATE_GROUP_KEY, "record_no": DUPLICATE_RECORD_NO}
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=(
            {"field_name": FIELD_NAME, "normalized_value": "0.09", "overrides": ownership},
            {"field_name": FIELD_NAME, "normalized_value": "0.09", "overrides": ownership},
        ),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)

    response = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["quality_status"] == "fail", body
    assert body["workflow_status"] == "pending_review", body

    records = _record_rows(demo_factory, "syn-batch-a")
    assert len(records) == 1, records
    record = records[0]
    assert record["record_key"] == DUPLICATE_RECORD_KEY, record
    assert bool(record["duplicate"]) is True, record
    assert record["quality_status"] == "fail", record
    assert record["workflow_status"] == "pending_review", record
    assert record["reason_code"] == DUPLICATE_RECORD, record

    items = _item_rows(demo_factory, "syn-batch-a")
    assert len(items) == 1, items
    item = items[0]
    assert item["status"] != "not_judged", item
    assert item["reason_code"] != UNTRUSTED_VALUE, item
    assert item["status"] == "fail", item
    assert item["reason_code"] == CUSTOMER_LIMIT_VIOLATED, item


# -- 7b. 记录归属无从判定（第二轮缺陷 4-B）⇒ 409，结论零写入但现场留痕 ---------------------
#
# 这一组与 E4（`:1092`）是**同一张表上的两条分叉路**，差别只在归属四列有没有填上：
#
# * 四列**全缺省** ⇒ 一页被当成一条记录（`p:{page_no}` 回落分支）；同页同一 `item_code`
#   有两条读数 ⇒ 无从判断是哪一次测量 ⇒ 整批阻断 **409**（正例，见下）。
# * 四列**填上** ⇒ 走 `g:...|r:...` 优先分支，同码多条沿用「取第一条」的**既有**口径
#   ⇒ **不**触发本码（反向守卫，也钉住「这个码不会写成永远不放行」）。
#
# 两条用例都刻意用**不同字段名**的两条读数：同名字段会先被 §13.2 判重拦走（E4），
# 那就测不到归属性这一格了。

OWNERSHIP_ITEM_MAP = {FIELD_NAME: ITEM_CODE, OWNERSHIP_FIELD_B: ITEM_CODE}


def test_unresolved_record_ownership_blocks_the_batch_with_409_and_writes_no_result_rows(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """第二轮缺陷 4-B：同页两条读数映射同一个 `item_code`、归属未定 ⇒ 409 整批阻断。

    为什么必须阻断而不是「取第一条」：回落分支把整页读数当成同一条记录，`_plan_items`
    的 `setdefault` 只会留下第一条 —— 越界的那条**从未进入判定**，而批次结论照报
    `pass`。把「漏判」显示成「合格」，正是本文件头「不静默降级、不猜」禁止的那一类。

    断言分四层，缺一层都拦不住退化：

    1. HTTP **409**，且 `code` **精确等于** `RECORD_OWNERSHIP_UNRESOLVED`（不是包含关系）；
    2. `code` **不等于** `JUDGMENT_BLOCKED`（``_UNKNOWN_BLOCKED_CODE``）—— 钉的是
       「本码**已登记**进 `_BLOCKED_HTTP`」，没有掉进通用兜底被洗成语义不明的阻断；
    3. `judgment_record` / `judgment_item` **对该批次零行**（阻断 = 结论不落库）；
    4. 但 `judgment_run` **恰好一行** `status=blocked` —— 现场必须留得下来，否则
       「当时为什么没出结论」从库里查不出来。

    第 5 组（附加）是 `blocked_detail` 里的结构化身份：页号 / 项码 / 两条读数的字段名。
    它**不是**装饰：detail 由实现侧四要素拼成（``_compute`` 的 `_UnresolvedOwnership`
    分支），断言它等于钉住「哪几条例读数凑成了这次无解」，而不是一句空话。
    """
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=(
            {"field_name": FIELD_NAME, "normalized_value": "0.01"},
            {"field_name": OWNERSHIP_FIELD_B, "normalized_value": "0.09"},
        ),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)

    response = _post(api_client, "syn-batch-a", field_item_map=OWNERSHIP_ITEM_MAP)
    assert response.status_code == 409, response.text
    body = response.json()

    # 1 / 2：状态码与稳定码；并排除「掉进通用兜底」这两种退化。
    assert body["code"] == RECORD_OWNERSHIP_UNRESOLVED, body
    assert body["code"] != UNKNOWN_BLOCKED_CODE, body
    assert body.get("quality_status") != "pass", body

    # 3：阻断 = 结论表零写入。
    assert _record_count(demo_factory, "syn-batch-a") == 0
    assert _record_rows(demo_factory, "syn-batch-a") == []
    assert _item_rows(demo_factory, "syn-batch-a") == []

    # 4：现场留痕 —— 阻断也要有一枚 `status=blocked` 的运行行。
    runs = _run_rows(demo_factory, "syn-batch-a")
    assert len(runs) == 1, runs
    run = runs[0]
    assert run["status"] == "blocked", run
    assert run["blocked_code"] == RECORD_OWNERSHIP_UNRESOLVED, run

    # 5：detail 的四要素（页号 / 项码 / 两条读数）。
    detail = body.get("detail") or ""
    assert "page_no=1" in detail, detail
    assert f"item_code={ITEM_CODE}" in detail, detail
    assert FIELD_NAME in detail and OWNERSHIP_FIELD_B in detail, detail
    assert run["blocked_detail"] is not None, run


def test_resolved_record_ownership_runs_the_batch_without_the_ownership_block(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """反向守卫：归属四列**填上** ⇒ 优先分支 ⇒ 4-B 的新码**不触发**。

    这一条防的是「新码写成永不放行」：正例只要断言了阻断，把归属判定整个删掉也能绿；
    没有这条反向用例，那个退化谁也发现不了。

    本守卫**只**钉「不误触发」这一件事，**不**断言批次结论是 PASS 还是 FAIL —— 同码两条
    在归属已定时沿用 `_plan_items` 的「取第一条」口径，那是 4-B 修法明确不碰的范围
    （见该函数的 docstring）。把那部分也搬过来断言，会让「一填上归属就整批跑不动」。

    与 E4 的唯一分界线就是这两个常量：这里填的是 ``OWNERSHIP_GROUP_KEY`` /
    ``OWNERSHIP_RECORD_NO`` 那一组，不是 E4 的 ``DUPLICATE_GROUP_KEY`` / ``DUPLICATE_RECORD_NO``。
    """
    ownership = {"group_key": OWNERSHIP_GROUP_KEY, "record_no": OWNERSHIP_RECORD_NO}
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=(
            {"field_name": FIELD_NAME, "normalized_value": "0.01", "overrides": ownership},
            {"field_name": OWNERSHIP_FIELD_B, "normalized_value": "0.09", "overrides": ownership},
        ),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)

    response = _post(api_client, "syn-batch-a", field_item_map=OWNERSHIP_ITEM_MAP)
    assert response.status_code == 200, response.text
    body = response.json()

    runs = _run_rows(demo_factory, "syn-batch-a")
    assert len(runs) == 1, runs
    assert runs[0]["status"] == "ok", runs[0]
    # 本码不得出现：既不在响应体里（`code` 只存在于错误包），也不在运行行的阻断列上。
    assert runs[0]["blocked_code"] is None, runs[0]
    assert RECORD_OWNERSHIP_UNRESOLVED not in response.text, response.text

    # 真跑出结论（不是「零行 + 假装通过」）：这一批有且只有一条结论行。
    assert len(_record_rows(demo_factory, "syn-batch-a")) == 1
    assert body["quality_status"] == "pass", body


# -- 8. 首轮返修：运行身份 / 阻断留痕 / 当前结果隔离 ----------------------------------------
#
# 复核方判「不通过」的两条理由，各对应下面的一组用例：
#
# * 「阻断只返回 HTTP 错误、结果只存 digest ⇒ 无法从库里重建当时的输入与策略」
#   ⇒ 阻断也要落一枚 `judgment_run`（`status="blocked"` + `blocked_code` / `blocked_detail`
#   + `input_digest`），且 `judgment_record` / `judgment_item` **零行**；
# * 「查询把同批次所有历史版本/策略的记录一起汇总」
#   ⇒ `GET .../judgments` 只汇总 `is_current=True` 的那次运行，历史运行走
#   `GET .../judgments/runs/{run_id}` 单独取，两者互不污染。


def _get_runs(client: TestClient, batch_id: str) -> Any:
    """历史运行列表：`GET /api/v1/batches/{batch_id}/judgments/runs`。"""
    return client.get(f"/api/v1/batches/{batch_id}/judgments/runs")


def _get_run(client: TestClient, batch_id: str, run_id: str) -> Any:
    """指定一次运行的判定结果：`GET .../judgments/runs/{run_id}`。"""
    return client.get(f"/api/v1/batches/{batch_id}/judgments/runs/{run_id}")


def _update_reading(
    factory: sessionmaker[Session], *, field_id: str, normalized_value: str
) -> None:
    """改一条读数的归一化值（用来造「输入变了」的第二次运行）。"""
    fields = _table("extracted_field")
    with factory() as session:
        session.execute(
            fields.update()
            .where(fields.c.id == field_id)
            .values(normalized_value=normalized_value, raw_text=normalized_value)
        )
        session.commit()


def _seed_two_versions(factory: sessionmaker[Session], *, pass_usl: str, fail_usl: str) -> None:
    """V1 生效（宽限 ⇒ PASS）、V2 未生效（严限 ⇒ FAIL），供「换版本重跑」用例使用。

    V2 的窗口是 `[2026-01-01, 2026-01-10)`，检测日期 `2026-01-15` 落在窗口外 ⇒ 第一轮
    只会选中 V1；把 V1 的窗口收窄、V2 的窗口放开之后，第二轮才选中 V2。
    """
    _seed_spec_version(factory, spec_version="SYN-SPEC-V1", version_no="V1")
    _seed_spec_item(
        factory,
        spec_item_id="syn-item-v1",
        spec_version="SYN-SPEC-V1",
        item_code=ITEM_CODE,
        criterion=UnilateralUpper(usl=Decimal(pass_usl), closed=True),
    )
    _seed_spec_version(
        factory,
        spec_version="SYN-SPEC-V2",
        version_no="V2",
        effective_to=date(2026, 1, 10),
    )
    _seed_spec_item(
        factory,
        spec_item_id="syn-item-v2",
        spec_version="SYN-SPEC-V2",
        item_code=ITEM_CODE,
        criterion=UnilateralUpper(usl=Decimal(fail_usl), closed=True),
    )


def test_each_run_records_its_own_input_snapshot(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """每次运行都留**输入快照**：`judgment_run.input_digest` 非空，且与记录行的第五列同值。

    这是「事后能重建当时的输入」的落点（复核方第 4 条）。同参数重跑命中幂等 ⇒ 一行都没
    写 ⇒ **不新增运行行**，当前指向保持在产出那些行的那次运行上。
    """
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)

    first = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert first.status_code == 200, first.text
    assert first.json()["reused"] is False, first.json()

    runs = _run_rows(demo_factory, "syn-batch-a")
    assert len(runs) == 1, runs
    assert runs[0]["status"] == "ok", runs[0]
    assert runs[0]["blocked_code"] is None, runs[0]
    assert runs[0]["spec_version"] == SPEC_VERSION, runs[0]
    assert runs[0]["policy_version"] == POLICY_VERSION_DIGEST, runs[0]
    assert runs[0]["input_digest"], f"输入摘要必须非空：{runs[0]}"
    assert int(runs[0]["record_count"]) == 1, runs[0]
    assert bool(runs[0]["is_current"]) is True, runs[0]

    records = _record_rows(demo_factory, "syn-batch-a")
    assert len(records) == 1, records
    assert records[0]["input_digest"] == runs[0]["input_digest"], (records[0], runs[0])
    assert records[0]["run_id"] == runs[0]["id"], (records[0], runs[0])

    # 同参数重跑 ⇒ 复用 ⇒ 不新增运行行，当前指向不动。
    second = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert second.status_code == 200, second.text
    assert second.json()["reused"] is True, second.json()
    assert len(_run_rows(demo_factory, "syn-batch-a")) == 1, _run_rows(demo_factory, "syn-batch-a")
    assert len(_current_run_rows(demo_factory, "syn-batch-a")) == 1

    # 第二轮返修补强（原断言**全部保留**，只在后面补）：上面那两条证明的是「输入被
    # 摘要了」，**不是**「输入被存下来了」—— 摘要是单向的，能校验、不能恢复。真正的
    # 「能重建输入」要求**规范化文本本身**落在库里，且能回算出同一枚摘要（可回算 ⇒
    # 不可伪造）。
    assert "input_snapshot" in runs[0], f"judgment_run 缺 input_snapshot 列：{sorted(runs[0])}"
    snapshot = str(runs[0]["input_snapshot"])
    assert snapshot, f"输入快照不得为空：{runs[0]}"
    assert sha256(snapshot.encode("utf-8")).hexdigest() == runs[0]["input_digest"], runs[0]


def test_the_run_row_carries_the_canonical_input_text_itself(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """运行行承载**规范化输入文本本身**，而不只是它的一枚摘要。

    `judgment_run` 原有 12 列，唯一与输入相关的是 `input_digest`（64 位十六进制、
    单向）⇒ 只能拿来「校验两份输入是否相同」，**恢复不出**当时的读数。本条要的是
    「快照可回算」：`sha256(input_snapshot) == input_digest`。改一条读数再跑 ⇒ 两次
    快照必须不同（否则它就是个常量，不承载任何输入）。
    """
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)

    first = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert first.status_code == 200, first.text
    assert first.json()["reused"] is False, first.json()

    runs = _run_rows(demo_factory, "syn-batch-a")
    assert len(runs) == 1, runs
    assert "input_snapshot" in runs[0], f"judgment_run 缺 input_snapshot 列：{sorted(runs[0])}"
    snapshot = str(runs[0]["input_snapshot"])
    assert snapshot, f"输入快照不得为空：{runs[0]}"
    assert sha256(snapshot.encode("utf-8")).hexdigest() == runs[0]["input_digest"], runs[0]
    # 快照得真的承载读数内容，不能是一枚与输入无关的常量串。
    assert "0.09" in snapshot, f"快照里看不到本次的读数：{snapshot}"

    # 改一条读数再跑 ⇒ 输入变了 ⇒ 快照必须跟着变。
    _update_reading(demo_factory, field_id="syn-batch-a-page-1-field-0", normalized_value="0.01")
    second = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert second.status_code == 200, second.text

    both = _run_rows(demo_factory, "syn-batch-a")
    assert len(both) == 2, both
    snapshots = [str(row["input_snapshot"]) for row in both]
    assert snapshots[0] != snapshots[1], f"改了读数，两次快照却相同 ⇒ 快照不承载输入：{snapshots}"
    for row in both:
        assert (
            sha256(str(row["input_snapshot"]).encode("utf-8")).hexdigest() == row["input_digest"]
        ), row


def test_a_blocked_run_also_records_its_input_snapshot(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """阻断的那次运行**也要**留输入快照。

    阻断恰恰是最需要复查的那一次：它没产出结论，审计行 + 输入快照是「当时喂进去的是
    什么、为什么没判」唯一留在库里的证据。只给成功路径存快照 ⇒ 一次阻断过后照样
    重建不出输入。

    标准项还没读出来就阻断的分支，快照里标准侧如实留空 —— **不得**拿 `spec_version`
    冒充标准内容（那正是「身份当内容」的老病）。
    """
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory, item_code=UNMAPPED_ITEM_CODE)

    response = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert response.status_code == 409, response.text
    assert response.json()["code"] == SPEC_MISSING, response.json()

    runs = _run_rows(demo_factory, "syn-batch-a")
    assert len(runs) == 1, runs
    assert runs[0]["status"] == "blocked", runs[0]
    assert "input_snapshot" in runs[0], f"judgment_run 缺 input_snapshot 列：{sorted(runs[0])}"
    snapshot = str(runs[0]["input_snapshot"])
    assert snapshot, f"阻断的运行同样要留输入快照：{runs[0]}"
    assert sha256(snapshot.encode("utf-8")).hexdigest() == runs[0]["input_digest"], runs[0]


# ⚠️ 下面这条**当前是红的**，红的原因不在本文件、也不在本轮我负责的那一半：
# `JudgmentService._persist`（`src/application/judgment_service.py`）判定「复用」时只数
# `(batch_id, spec_version, policy_version)` 三列，**没有**纳入 `input_digest`，所以改了
# 读数重跑仍然报 `reused=True`，旧结论被当成新结论继续用。
# team-lead 的分工里这条归 rw-impl-service（该文件是其独占文件，本轮我不得改动）。
# **不要**把它改成 xfail / skip / 放宽断言 —— 它就是要一直红到 `_persist` 修好为止。
def test_changing_the_readings_writes_a_new_row_instead_of_reusing_the_old_verdict(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """幂等键**含输入**：改了读数重跑 ⇒ 写新行，不得「复用」上一份已经过期的结论。

    修复前幂等键只有四列（不含 `input_digest`）⇒ 改了读数重跑仍然命中同一个键 ⇒
    `_persist` 报 `reused=True` ⇒ 库里那份按旧读数算出来的结论被当成「本次结论」继续用。
    这是复核方第 4 条要求「能重建当时的输入」的落点。
    """
    readings = ({"field_name": FIELD_NAME, "normalized_value": "0.09"},)
    _seed_batch(demo_factory, batch_id="syn-batch-a", readings=readings)
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory)

    first = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert first.status_code == 200, first.text
    assert first.json()["reused"] is False, first.json()
    assert first.json()["quality_status"] == "fail", first.json()

    # 同一条读数改值（0.09 ⇒ 0.01）⇒ 输入摘要变 ⇒ 幂等键变 ⇒ 必须写新行。
    _update_reading(demo_factory, field_id="syn-batch-a-page-1-field-0", normalized_value="0.01")

    second = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert second.status_code == 200, second.text
    assert second.json()["reused"] is False, "改了读数就不得再复用上一份结论"
    assert second.json()["quality_status"] == "pass", second.json()

    records = _record_rows(demo_factory, "syn-batch-a")
    assert len(records) == 2, records
    digests = {str(record["input_digest"]) for record in records}
    assert "" not in digests, f"输入摘要列没有被填上：{records}"
    assert len(digests) == 2, f"两次不同输入必须有不同摘要：{digests}"

    # 当前结果只有第二次那一行。
    body = _get(api_client, "syn-batch-a").json()
    assert len(body["records"]) == 1, body
    assert body["quality_status"] == "pass", body


def test_a_second_run_on_another_version_does_not_bleed_into_the_current_result(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """P1-5 用例 1：同批次跑两次不同策略 ⇒ `get` 只汇总**当前**那次。

    修复前 `JudgmentQueryService.get` 按 `batch_id` 一把抓全部 `judgment_record`
    ⇒ 历史的 PASS 与当前的 FAIL **共 2 条**一起参与批次汇总（实测可复现）。修复后
    必须只剩当前那一条。
    """
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_two_versions(demo_factory, pass_usl="0.50", fail_usl="0.05")

    first = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert first.status_code == 200, first.text
    first_run_id = first.json()["run_id"]
    assert first.json()["quality_status"] == "pass", first.json()

    # 换生效版本：V1 窗口收窄到检测日期之前，V2 放开 ⇒ 第二轮选中 V2（严限 ⇒ FAIL）。
    _update_spec_version_window(
        demo_factory, spec_version="SYN-SPEC-V1", effective_to=date(2026, 1, 10)
    )
    _update_spec_version_window(demo_factory, spec_version="SYN-SPEC-V2", effective_to=None)

    second = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert second.status_code == 200, second.text
    second_run_id = second.json()["run_id"]
    assert second_run_id != first_run_id, "每次运行都要有新的运行编号"

    # 库里确实是两条（历史不删除），但当前汇总只有一条。
    assert len(_record_rows(demo_factory, "syn-batch-a")) == 2, _record_rows(
        demo_factory, "syn-batch-a"
    )
    body = _get(api_client, "syn-batch-a").json()
    assert len(body["records"]) == 1, body
    assert body["quality_status"] == "fail", body
    assert body["workflow_status"] == "pending_review", body


def test_a_historical_run_is_readable_by_its_run_id_and_stays_separate(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """P1-5 用例 2：`runs/{run_id}` 取到**指定**历史运行，且与当前运行互不污染。"""
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_two_versions(demo_factory, pass_usl="0.50", fail_usl="0.05")

    first = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert first.status_code == 200, first.text
    first_run_id = first.json()["run_id"]

    _update_spec_version_window(
        demo_factory, spec_version="SYN-SPEC-V1", effective_to=date(2026, 1, 10)
    )
    _update_spec_version_window(demo_factory, spec_version="SYN-SPEC-V2", effective_to=None)
    second = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert second.status_code == 200, second.text

    historical = _get_run(api_client, "syn-batch-a", first_run_id)
    assert historical.status_code == 200, historical.text
    old = historical.json()
    assert len(old["records"]) == 1, old
    assert old["quality_status"] == "pass", old
    assert old["records"][0]["items"][0]["spec_version"] == "SYN-SPEC-V1", old

    current = _get_run(api_client, "syn-batch-a", second.json()["run_id"]).json()
    assert len(current["records"]) == 1, current
    assert current["quality_status"] == "fail", current
    assert current["records"][0]["items"][0]["spec_version"] == "SYN-SPEC-V2", current

    listed = _get_runs(api_client, "syn-batch-a")
    assert listed.status_code == 200, listed.text
    runs = listed.json()["runs"]
    assert [item["run_id"] for item in runs] == [first_run_id, second.json()["run_id"]], runs
    assert [item["is_current"] for item in runs] == [False, True], runs


def test_an_unknown_run_id_is_a_404_and_never_the_current_result(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """找不到那次运行 ⇒ 404，**不得**悄悄回落成「当前结果」或「最新一条」。"""
    _seed_batch(demo_factory, batch_id="syn-batch-a", readings=({"field_name": FIELD_NAME},))
    missing = _get_run(api_client, "syn-batch-a", "syn-run-does-not-exist")
    assert missing.status_code == 404, missing.text
    assert missing.json()["code"] == "RUN_NOT_FOUND", missing.json()


def test_a_blocked_run_is_recorded_with_its_block_facts_and_zero_verdict_rows(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """P1-5 用例 3：阻断一次 ⇒ 库里**有** `judgment_run` 行，判定表**零行**。

    修复前阻断只在 HTTP 层返回一个错误码，库里什么都不留 ⇒ 「当时为什么被阻断、
    输入是什么」无法复查（复核方第一条）。
    """
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory, item_code=UNMAPPED_ITEM_CODE)

    response = _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE})
    assert response.status_code == 409, response.text
    assert response.json()["code"] == SPEC_MISSING, response.json()

    runs = _run_rows(demo_factory, "syn-batch-a")
    assert len(runs) == 1, runs
    run = runs[0]
    assert run["status"] == "blocked", run
    assert run["blocked_code"] == SPEC_MISSING, run
    assert run["blocked_detail"], f"阻断明细不得为空：{run}"
    assert run["policy_version"] == POLICY_VERSION_DIGEST, run
    assert int(run["record_count"]) == 0, run
    assert _record_count(demo_factory, "syn-batch-a") == 0
    assert not _item_rows(demo_factory, "syn-batch-a")


def test_a_blocked_run_leaves_the_batch_at_not_judged_and_is_listable(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """阻断的那次运行也进历史列表（可复查），但当前结果仍是 `not_judged`。"""
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory, item_code=UNMAPPED_ITEM_CODE)

    assert (
        _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE}).status_code == 409
    )

    listed = _get_runs(api_client, "syn-batch-a").json()["runs"]
    assert [item["status"] for item in listed] == ["blocked"], listed
    assert listed[0]["blocked_code"] == SPEC_MISSING, listed

    body = _get(api_client, "syn-batch-a").json()
    assert body["quality_status"] == "not_judged", body
    assert body["workflow_status"] == "not_judged", body
    assert body["records"] == [], body


def test_exactly_one_run_of_a_batch_is_current_after_two_successful_runs(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    """P1-5 用例 5：同批次成功跑两次 ⇒ `is_current=True` **恰好一条**。

    「当前」必须是**明确的指针**，不能靠「按 finished_at 取最新一条」排序选出来
    （复核方明确要求）。
    """
    _seed_batch(
        demo_factory,
        batch_id="syn-batch-a",
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_two_versions(demo_factory, pass_usl="0.50", fail_usl="0.05")

    assert (
        _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE}).status_code == 200
    )
    _update_spec_version_window(
        demo_factory, spec_version="SYN-SPEC-V1", effective_to=date(2026, 1, 10)
    )
    _update_spec_version_window(demo_factory, spec_version="SYN-SPEC-V2", effective_to=None)
    assert (
        _post(api_client, "syn-batch-a", field_item_map={FIELD_NAME: ITEM_CODE}).status_code == 200
    )

    current = _current_run_rows(demo_factory, "syn-batch-a")
    all_runs = _run_rows(demo_factory, "syn-batch-a")
    assert len(current) == 1, f"is_current=True 必须恰好一条，实测 {len(current)}：{all_runs}"

    listed = _get_runs(api_client, "syn-batch-a").json()["runs"]
    assert sum(1 for item in listed if item["is_current"]) == 1, listed


# -- 9. 测试只碰 tmp_path -------------------------------------------------------------------


def test_the_judgment_endpoints_only_reach_the_throwaway_database(
    api_client: TestClient, demo_db_path: Path, tmp_path: Path
) -> None:
    """同族守卫：本文件用到的库在 ``tmp_path`` 下，不是开发库。"""
    engine_url = str(api_client.app.state.resources.engine.url)
    assert str(demo_db_path) in engine_url, engine_url
    assert str(tmp_path) in engine_url, engine_url
    assert "var/inspection.db" not in engine_url, engine_url


def _alert_preview(client: TestClient, batch_id: str):
    return client.get(f"/api/v1/batches/{batch_id}/judgments/alert-preview")


@pytest.mark.parametrize("is_ctq", [True, False])
def test_alert_preview_from_saved_judgment_is_stable_and_read_only(
    api_client: TestClient, demo_factory: sessionmaker[Session], is_ctq: bool
) -> None:
    batch_id = "syn-alert-batch"
    _seed_batch(
        demo_factory,
        batch_id=batch_id,
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory, is_ctq=is_ctq)
    first = _post(api_client, batch_id, field_item_map={FIELD_NAME: ITEM_CODE})
    assert first.status_code == 200, first.text
    original_rows = _run_rows(demo_factory, batch_id)
    preview = _alert_preview(api_client, batch_id)
    assert preview.status_code == 200, preview.text
    assert preview.headers["cache-control"] == "no-store"
    assert preview.json()["status"] == "candidate"
    candidate = preview.json()["candidate"]
    assert candidate == {
        "run_id": first.json()["run_id"],
        "alert_key": sha256(
            f'["x20-judgment-alert-v1","{batch_id}","{first.json()["run_id"]}"]'.encode()
        ).hexdigest(),
        "trigger": "ctq_failed" if is_ctq else "batch_failed",
        "failed_records": 1,
        "ctq_failed_records": int(is_ctq),
        "duplicate_records": 0,
    }
    assert _alert_preview(api_client, batch_id).json() == preview.json()
    assert _run_rows(demo_factory, batch_id) == original_rows

    retried = _post(api_client, batch_id, field_item_map={FIELD_NAME: ITEM_CODE})
    assert retried.status_code == 200 and retried.json()["reused"]
    assert _alert_preview(api_client, batch_id).json() == preview.json()
    assert _record_count(demo_factory, batch_id) == 1

    _update_reading(demo_factory, field_id=f"{batch_id}-page-1-field-0", normalized_value="0.04")
    passed = _post(api_client, batch_id, field_item_map={FIELD_NAME: ITEM_CODE})
    assert passed.status_code == 200 and passed.json()["quality_status"] == "pass"
    assert _alert_preview(api_client, batch_id).json() == {
        "batch_id": batch_id,
        "status": "no_failure",
        "candidate": None,
    }
    _update_reading(demo_factory, field_id=f"{batch_id}-page-1-field-0", normalized_value="0.10")
    new_failure = _post(api_client, batch_id, field_item_map={FIELD_NAME: ITEM_CODE})
    assert new_failure.status_code == 200 and new_failure.json()["quality_status"] == "fail"
    new_candidate = _alert_preview(api_client, batch_id).json()["candidate"]
    assert new_candidate["run_id"] == new_failure.json()["run_id"]
    assert new_candidate["alert_key"] != candidate["alert_key"]


@pytest.mark.parametrize(
    "inconsistency", ["missing_count", "wrong_digest", "two_current", "blocked"]
)
def test_alert_preview_requires_an_unambiguous_complete_current_run(
    api_client: TestClient, demo_factory: sessionmaker[Session], inconsistency: str
) -> None:
    batch_id = "syn-alert-incomplete"
    _seed_batch(
        demo_factory,
        batch_id=batch_id,
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    assert _alert_preview(api_client, batch_id).json()["status"] == "unavailable"
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory, is_ctq=True)
    result = _post(api_client, batch_id, field_item_map={FIELD_NAME: ITEM_CODE})
    assert result.status_code == 200, result.text

    with demo_factory.begin() as session:
        runs = _table("judgment_run")
        if inconsistency == "two_current":
            _seed_run(
                demo_factory,
                batch_id=batch_id,
                run_id="second-current",
                spec_version=SPEC_VERSION,
                policy_version=POLICY_VERSION,
                status="ok",
                record_count=1,
                is_current=True,
            )
        elif inconsistency == "wrong_digest":
            records = _table("judgment_record")
            session.execute(
                records.update().where(records.c.batch_id == batch_id).values(input_digest="wrong")
            )
        else:
            changes = (
                {"record_count": 2} if inconsistency == "missing_count" else {"status": "blocked"}
            )
            session.execute(runs.update().where(runs.c.batch_id == batch_id).values(**changes))

    assert _alert_preview(api_client, batch_id).json() == {
        "batch_id": batch_id,
        "status": "unavailable",
        "candidate": None,
    }


def test_alert_preview_refuses_access_to_other_owners(
    api_client: TestClient, demo_factory: sessionmaker[Session]
) -> None:
    batch_id = "syn-alert-other-owner"
    _seed_batch(demo_factory, batch_id=batch_id, readings=())
    with demo_factory.begin() as session:
        batch = session.get(ScanBatch, batch_id)
        batch.owner_user_id = "other-user"
    assert _alert_preview(api_client, batch_id).status_code == 404
    assert _alert_preview(api_client, "missing").status_code == 404


@pytest.mark.parametrize(("reading", "trigger"), [("0.04", "batch_failed"), ("0.09", "ctq_failed")])
def test_alert_preview_keeps_saved_ctq_veto_with_duplicate_record(
    api_client: TestClient, demo_factory: sessionmaker[Session], reading: str, trigger: str
) -> None:
    batch_id = "syn-alert-duplicate"
    ownership = {"group_key": DUPLICATE_GROUP_KEY, "record_no": DUPLICATE_RECORD_NO}
    row = {"field_name": FIELD_NAME, "normalized_value": reading, "overrides": ownership}
    _seed_batch(demo_factory, batch_id=batch_id, readings=(row, row))
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory, is_ctq=True)
    judged = _post(api_client, batch_id, field_item_map={FIELD_NAME: ITEM_CODE})
    assert judged.status_code == 200, judged.text
    record = judged.json()["records"][0]
    assert record["duplicate"]
    assert record["ctq_veto"] == (trigger == "ctq_failed")
    preview = _alert_preview(api_client, batch_id)
    assert preview.status_code == 200, preview.text
    candidate = preview.json()["candidate"]
    assert candidate["trigger"] == trigger
    assert candidate["duplicate_records"] == candidate["failed_records"] == 1
    assert candidate["ctq_failed_records"] == int(record["ctq_veto"])


@pytest.mark.parametrize("sink_raises", [False, True])
def test_alert_simulation_blocks_duplicates_across_workers_and_restarts(
    api_client: TestClient, demo_factory: sessionmaker[Session], sink_raises: bool, tmp_path: Path
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from src.application.judgment_alert_simulation import AlertSimulationService
    from src.application.judgment_query_service import JudgmentAlertCandidate

    simulation_file = tmp_path / "local-alert-simulation.sqlite"
    batch_id = "syn-alert-dispatch"
    _seed_batch(
        demo_factory,
        batch_id=batch_id,
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory, is_ctq=True)
    entered, release = Event(), Event()
    mock_calls: list[JudgmentAlertCandidate] = []

    def sink(candidate: JudgmentAlertCandidate) -> None:
        mock_calls.append(candidate)
        entered.set()
        if not release.wait(5) or sink_raises:
            raise RuntimeError("simulated interruption after acceptance")

    service = AlertSimulationService(demo_factory, simulation_file, sink)
    assert service.run(batch_id).status == "unavailable"
    response = _post(api_client, batch_id, field_item_map={FIELD_NAME: ITEM_CODE})
    assert response.status_code == 200, response.text
    preview = _alert_preview(api_client, batch_id).json()
    key = preview["candidate"]["alert_key"]

    with ThreadPoolExecutor(max_workers=1) as pool:
        winner = pool.submit(service.run, batch_id)
        try:
            assert entered.wait(5)
            other = AlertSimulationService(demo_factory, simulation_file, sink).run(batch_id)
            assert (other.status, other.alert_key) == ("in_progress", key)
        finally:
            release.set()
        done = winner.result(timeout=5)
    assert done.status == ("uncertain" if sink_raises else "delivered")
    rerun = _post(api_client, batch_id, field_item_map={FIELD_NAME: ITEM_CODE})
    assert rerun.status_code == 200 and rerun.json()["reused"]
    assert AlertSimulationService(demo_factory, simulation_file, sink).run(batch_id) == done
    assert len(mock_calls) == 1 and mock_calls[0].trigger == "ctq_failed"


def test_alert_simulation_refuses_a_business_database_through_an_alias(
    api_client: TestClient, demo_factory: sessionmaker[Session], demo_db_path: Path, tmp_path: Path
) -> None:
    from src.application.judgment_alert_simulation import AlertSimulationService

    batch_id = "syn-alert-wrong-db"
    _seed_batch(
        demo_factory,
        batch_id=batch_id,
        readings=({"field_name": FIELD_NAME, "normalized_value": "0.09"},),
    )
    _seed_spec_version(demo_factory)
    _seed_spec_item(demo_factory, is_ctq=True)
    assert _post(api_client, batch_id, field_item_map={FIELD_NAME: ITEM_CODE}).status_code == 200
    alias = tmp_path / "not-a-simulation.sqlite"
    alias.symlink_to(demo_db_path)
    calls = []
    service = AlertSimulationService(demo_factory, alias, calls.append)
    with pytest.raises(ValueError, match="dedicated SQLite file"):
        service.run(batch_id)
    assert not calls
    with demo_factory() as session:
        connection = session.connection()
        assert connection.exec_driver_sql("PRAGMA application_id").scalar() == 0
        assert (
            connection.exec_driver_sql(
                "SELECT name FROM sqlite_schema WHERE name = 'alert_simulation'"
            ).first()
            is None
        )
