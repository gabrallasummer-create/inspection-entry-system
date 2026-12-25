"""M4-a2 判定接入层的**运行期**常驻用例（§7 阻断 / §15 写事务 / §9.3 读侧 / §10 表形态）。

与同系列两个文件分工：

* `test_judgment_access_codec.py` 钉 codec 的往返与摘要；
* `test_judgment_access_projection.py` 钉 §5 / §12 / §13 / §14 的**纯函数**；
* **本文件**钉那些必须连库才能走到的路径 —— `JudgmentService.run_batch` 的六条阻断码、
  写事务的幂等与 rollback、注入的 clock / token、`JudgmentQueryService` 的读侧聚合，
  以及 4 张表的列形态（Decimal 必须是 `Text`）。

一律用**临时 sqlite**（`tmp_path`）+ 可注入的 clock / token_factory：不读真实时间、
不读环境、不起子进程、不碰 `var/inspection.db`。所有数据一律合成（`syn-` 前缀）。
"""

import json
from collections.abc import Iterator, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Text, create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from src.application.judgment_query_service import JudgmentQueryService
from src.application.judgment_service import (
    BLOCK_AUDIT_WRITE_FAILED,
    BLOCK_BATCH_NOT_FOUND,
    BLOCK_INPUT_PRECISION_EXCEEDED,
    BLOCK_PERSIST_FAILED,
    BLOCK_READING_FIELD_NAME_MISSING,
    BLOCK_RECORD_OWNERSHIP_UNRESOLVED,
    BLOCK_SPEC_MISSING,
    BLOCK_SPEC_VERSION_AMBIGUOUS,
    BLOCK_SPEC_VERSION_NOT_FOUND,
    JudgmentRunOutcome,
    JudgmentService,
    Reading,
    _canonical_context_of,
    spec_digest_of,
)
from src.application.spec_codec import (
    CriterionPayload,
    SpecCodecError,
    criterion_digest,
    decode_criterion,
    encode_criterion,
)
from src.domain.judgment.types import (
    UNTRUSTED_VALUE_CODE,
    BilateralTolerance,
    BooleanCriterion,
    CompareTarget,
    EnumCriterion,
    FormulaCriterion,
    GradeBand,
    GradeCriterion,
    Interval,
    JudgmentPolicy,
    QualityStatus,
    RangeCriterion,
    RuleStatus,
    StandardKind,
    UnilateralLower,
    UnilateralUpper,
    policy_digest,
)
from src.domain.judgment.types import (
    # 别名：本文件里的 `SpecItem` 已经是 `judgment_tables` 那张表的 ORM 行（先到先占），
    # domain 的 `SpecItem` 必须另起一个名字，否则 `_seed` / `_spec_item_row` 全被换成
    # domain 那个 —— 重建用例要的恰恰是 domain 那个（判定输入），不是库行。
    SpecItem as DomainSpecItem,
)
from src.infrastructure.db.base import Base
from src.infrastructure.db.extraction_tables import (
    ExtractedField,
    ScanBatch,
    ScanDocument,
    ScanPage,
)
from src.infrastructure.db.judgment_tables import (
    JUDGMENT_STATUS_NOT_JUDGED,
    SEVERITY_INFO,
    WORKFLOW_NOT_JUDGED,
    JudgmentItem,
    JudgmentRecord,
    JudgmentRun,
    SpecItem,
    SpecVersion,
)

# §10：judgment_* 的时间列是 DateTime + 应用层传 naive UTC（无 server_default）。
NOW = datetime(2026, 1, 15, 12, 0, 0)
DETECTION_DATE = date(2026, 1, 15)

BATCH = "syn-batch-1"
MODEL = "syn-model-1"
SPEC_VERSION = "SYN-SPEC-V1"
ITEM_CODE = "SYN-ITEM-DIAM"
FIELD = "syn-field"
UNIT = "mm"

#: N-2：与抽取校验共用同一份单位表，当前同传 `None`（**不得** `or {}`，P1-3）。
POLICY = JudgmentPolicy(
    minor_band_width_ratio=Decimal("0.20"),
    formula_precision=28,
    unit_table=None,
    unit_dimensions=None,
)

#: 61 位有效数字 > `INPUT_PRECISION_BOUND`(60)。
PRECISION_OVERFLOW = "0." + "1" * 61


# --------------------------------------------------------------------------- #
# 库 / 服务 fixture                                                            #
# --------------------------------------------------------------------------- #


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """一次性 sqlite（`tmp_path` 下）+ session factory；用例结束后释放引擎。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'unit-judgment.db'}")
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False, future=True)
    finally:
        engine.dispose()


def _insert(factory: sessionmaker[Session], *rows: Any) -> None:
    with factory() as session:
        session.add_all(list(rows))
        session.commit()


def _seed_current_run(
    factory: sessionmaker[Session],
    *,
    run_id: str = "syn-run-1",
    batch_id: str = BATCH,
    record_count: int = 1,
) -> None:
    """首轮返修：读侧只汇总 `is_current=True` 那次运行的记录行。

    所以直接落 `judgment_record` 的用例**必须**再落一枚运行行并指它为当前 —— 少了这枚
    行，那些记录就没有「运行身份」，不该出现在「当前结果」里。
    """
    _insert(
        factory,
        JudgmentRun(
            id=run_id,
            batch_id=batch_id,
            spec_version=SPEC_VERSION,
            policy_version=policy_digest(POLICY),
            input_digest="",
            status="ok",
            blocked_code=None,
            blocked_detail=None,
            record_count=record_count,
            is_current=True,
            started_at=NOW,
            finished_at=NOW,
        ),
    )


def _scalar(factory: sessionmaker[Session], statement: Any) -> Any:
    with factory() as session:
        return session.scalar(statement)


def _rows(factory: sessionmaker[Session], statement: Any) -> tuple[Any, ...]:
    with factory() as session:
        return tuple(session.scalars(statement).all())


def _service(
    factory: sessionmaker[Session],
    *,
    clock: Any = None,
    tokens: Any = None,
    policy: JudgmentPolicy = POLICY,
) -> JudgmentService:
    """注入 clock / token_factory / policy：run_id 与时间戳都由服务端产出（§15.3）。

    `policy` 可注入（第四轮返修 ② 的重建用例要用）：重建出来的策略必须能被**真喂回**
    服务里再跑一次，否则「重建」只是把 JSON 读回来而已，证明不了它可复现结论。
    """
    return JudgmentService(
        session_factory=factory,
        policy=policy,
        clock=clock or (lambda: NOW),
        token_factory=tokens or _token_factory(),
    )


def _token_factory() -> Any:
    """每次调用给一枚新序列：`run_id` 由服务端产出，逐次递增以便断言「不是同一个」。"""
    counter = iter(f"syn-run-{index}" for index in range(1, 10_000))
    return lambda: next(counter)


# --------------------------------------------------------------------------- #
# 落库助手                                                                      #
# --------------------------------------------------------------------------- #


def _field_values(page_id: str, field_id: str, spec: Mapping[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {
        "id": field_id,
        "page_id": page_id,
        "field_name": FIELD,
        "raw_text": "0.09",
        "normalized_value": "0.09",
        "unit": UNIT,
        "value_qualifier": "none",
        "value_uncertainty": None,
        "uncertainty_invalid": False,
        "confidence": 0.95,
        "provider": "syn-provider",
        "provider_version": "syn-1",
        "source": "table_cell",
        "group_key": None,
        "record_no": None,
        "needs_review": False,
        "review_reasons": "[]",
        "anomalies": "[]",
        "suggestions": "[]",
        "model_bound_id": MODEL,
        "model_state": "bound",
        "model_binding_basis": "exact",
        "model_template_applied": False,
        "model_evidence": None,
        "model_guard": None,
        "created_at": NOW,
        "updated_at": NOW,
    }
    # `page_no` 是**建页**的入参，不是 `extracted_field` 的列（§5.3 第 3 条）。
    values.update({key: value for key, value in spec.items() if key != "page_no"})
    return values


def _seed(
    factory: sessionmaker[Session],
    *,
    batch_id: str = BATCH,
    detection_date: date | None = DETECTION_DATE,
    fields: Sequence[Mapping[str, Any]] = (),
    versions: Sequence[Mapping[str, Any]] = (),
    items: Sequence[Mapping[str, Any]] = (),
) -> None:
    """一个合成批次：一份文档、若干页、若干读数 + 标准版本 / 标准项。

    `fields` 的每项可覆写任意列；`page_no` 缺省 1（页面由本函数按用到的页号建齐）。
    """
    used_pages = sorted({int(spec.get("page_no", 1)) for spec in fields}) or [1]
    with factory() as session:
        session.add(
            ScanBatch(
                id=batch_id,
                source="upload",
                uploaded_by="syn-tester",
                file_name="syn-page.png",
                file_digest=f"syn-digest-{batch_id}",
                ingest_identity=f"syn-identity-{batch_id}",
                digest_protocol="page-bundle-v1",
                byte_size=64,
                page_count=len(used_pages),
                status="done",
                attempt_count=1,
                failed_stage=None,
                failure_reason=None,
                detection_date=detection_date,
                detection_date_source=None if detection_date is None else "manual",
                trace_id=f"syn-trace-{batch_id}",
                attempt_token=f"syn-token-{batch_id}",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            ScanDocument(
                id=f"{batch_id}-doc-0",
                batch_id=batch_id,
                slot_no=0,
                file_name="syn-page.png",
                storage_prefix=f"{batch_id}/doc-0",
                mime="image/png",
                extension="png",
                byte_size=64,
                page_count=len(used_pages),
                digest=f"syn-doc-{batch_id}",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        for page_no in used_pages:
            session.add(
                ScanPage(
                    id=f"{batch_id}-page-{page_no}",
                    document_id=f"{batch_id}-doc-0",
                    page_no=page_no,
                    orig_path=f"{batch_id}/doc-0/orig/page-{page_no}.png",
                    page_digest=f"syn-page-{batch_id}-{page_no}",
                    byte_size=64,
                    width=800,
                    height=600,
                    layout_type="table",
                    transform_ref="identity",
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
        for index, spec in enumerate(fields):
            page_no = int(spec.get("page_no", 1))
            values = _field_values(f"{batch_id}-page-{page_no}", f"{batch_id}-field-{index}", spec)
            session.add(ExtractedField(**values))
        for version in versions:
            session.add(_spec_version_row(version))
        for item in items:
            session.add(_spec_item_row(item))
        session.commit()


def _spec_version_row(spec: Mapping[str, Any]) -> SpecVersion:
    defaults: dict[str, Any] = {
        "id": f"syn-ver-{SPEC_VERSION}",
        "spec_version": SPEC_VERSION,
        "model_id": MODEL,
        "version_no": "V1",
        "status": "effective",
        "effective_from": date(2026, 1, 1),
        "effective_to": None,
        "published_by": "syn-tester",
        "created_at": NOW,
        "updated_at": NOW,
    }
    defaults.update(spec)
    return SpecVersion(**defaults)


def _spec_item_row(spec: Mapping[str, Any]) -> SpecItem:
    """一条标准项；条件载荷与摘要**由 codec 自己写**（§11.2，测试不猜载荷格式）。"""
    item_code = str(spec.get("item_code", ITEM_CODE))
    # `or`：调用方显式传 `None` 时也要落回默认判据，而不是拿 `None` 去撞 codec。
    criterion = spec.get("criterion") or UnilateralUpper(usl=Decimal("0.05"), closed=True)
    encoded = encode_criterion(criterion)
    defaults: dict[str, Any] = {
        "id": f"syn-item-{item_code}",
        "spec_item_id": f"syn-spec-item-{item_code}",
        "spec_version": SPEC_VERSION,
        "standard_kind": "customer",
        "item_code": item_code,
        "item_name": f"SYNTHETIC {item_code}",
        "unit": UNIT,
        "is_ctq": False,
        "compare_target": "measured",
        "criterion_type": encoded.criterion_type,
        "criterion_payload": encoded.payload,
        "criterion_digest": encoded.digest,
        "created_at": NOW,
        "updated_at": NOW,
    }
    defaults.update({key: value for key, value in spec.items() if key != "criterion"})
    return SpecItem(**defaults)


def _single_item_batch(
    factory: sessionmaker[Session],
    *,
    criterion: Any = None,
    fields: Sequence[Mapping[str, Any]] = (),
    item_code: str = ITEM_CODE,
    **seed_kwargs: Any,
) -> None:
    """一枚生效标准版本 + 一条标准项 + 传入的读数（多数用例的起点）。"""
    _seed(
        factory,
        fields=fields,
        versions=[{}],
        items=[{"item_code": item_code, "criterion": criterion}],
        **seed_kwargs,
    )


# --------------------------------------------------------------------------- #
# §7 六条阻断码                                                                 #
# --------------------------------------------------------------------------- #


def _assert_blocked_shape(outcome: JudgmentRunOutcome) -> None:
    """阻断的统一出参：无记录、无批次两列、`spec_version` 为 `None`（§7）。"""
    assert outcome.records == ()
    assert outcome.batch is None
    assert outcome.spec_version is None
    assert outcome.reused is False
    assert outcome.reason


def test_an_unknown_batch_is_blocked_with_batch_not_found(factory: sessionmaker[Session]) -> None:
    outcome = _service(factory).run_batch(batch_id="syn-missing", field_item_map={})

    assert outcome.blocked_code == BLOCK_BATCH_NOT_FOUND
    _assert_blocked_shape(outcome)


def test_a_reading_without_a_field_name_blocks_the_whole_batch(
    factory: sessionmaker[Session],
) -> None:
    """§5.1：`field_name` 为 NULL ⇒ 整批阻断，**不得**填 `"unknown"` 一类占位串。"""
    _single_item_batch(factory, fields=[{"field_name": None}])

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code == BLOCK_READING_FIELD_NAME_MISSING
    _assert_blocked_shape(outcome)
    assert "field_id=" in (outcome.blocked_detail or "")


def test_a_batch_without_any_reading_is_blocked(factory: sessionmaker[Session]) -> None:
    """无读数 ⇒ 取不到型号 ⇒ 与「版本未命中」同通道阻断（§4.2）。"""
    _single_item_batch(factory, fields=[])

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code == BLOCK_SPEC_VERSION_NOT_FOUND


def test_readings_bound_to_two_models_are_blocked(factory: sessionmaker[Session]) -> None:
    """读数跨型号 ⇒ 「取第一条」会把这个事实抹掉 ⇒ 阻断（§4.2）。"""
    _single_item_batch(
        factory,
        fields=[
            {"field_name": "syn-first", "model_bound_id": "syn-model-a"},
            {"field_name": "syn-second", "model_bound_id": "syn-model-b"},
        ],
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={})

    assert outcome.blocked_code == BLOCK_SPEC_VERSION_NOT_FOUND


def test_no_version_in_force_is_blocked(factory: sessionmaker[Session]) -> None:
    _seed(factory, fields=[{}], versions=[], items=[{}])

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code == BLOCK_SPEC_VERSION_NOT_FOUND


def test_two_versions_in_force_are_blocked(factory: sessionmaker[Session]) -> None:
    """歧义必须被看见：**不**取最新一条蒙过去。"""
    _seed(
        factory,
        fields=[{}],
        versions=[
            {"id": "syn-ver-1", "spec_version": "SYN-SPEC-V1", "version_no": "V1"},
            {"id": "syn-ver-2", "spec_version": "SYN-SPEC-V2", "version_no": "V2"},
        ],
        items=[{}],
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code == BLOCK_SPEC_VERSION_AMBIGUOUS


def test_an_item_code_absent_from_the_spec_is_blocked(factory: sessionmaker[Session]) -> None:
    """§13.1 方向二：读数有、标准里没有 ⇒ 整批阻断，**不得**静默忽略多余读数。"""
    _seed(
        factory,
        fields=[{}],
        versions=[{}],
        items=[{"item_code": "SYN-ITEM-OTHER"}],
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code == BLOCK_SPEC_MISSING
    assert ITEM_CODE in (outcome.blocked_detail or "")


def test_input_precision_overflow_is_blocked(factory: sessionmaker[Session]) -> None:
    """§7：位数越界 ⇒ 阻断，**不**静默舍入后重算；四要素由 `detail` 结构化带出。"""
    _single_item_batch(factory, fields=[{"normalized_value": PRECISION_OVERFLOW}])

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code == BLOCK_INPUT_PRECISION_EXCEEDED
    detail = outcome.blocked_detail or ""
    assert "field=" in detail and "digits=" in detail


def test_a_blocked_run_writes_no_judgment_row(factory: sessionmaker[Session]) -> None:
    """阻断 ⇒ judgment 表**零写入**（§7 纪律在 §15 的落法）。"""
    _seed(factory, fields=[{}], versions=[], items=[{}])

    _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    counted = _scalar(factory, _record_count(BATCH))
    assert int(counted or 0) == 0


def _record_count(batch_id: str) -> Any:
    return (
        select(func.count()).select_from(JudgmentRecord).where(JudgmentRecord.batch_id == batch_id)
    )


# --------------------------------------------------------------------------- #
# §15 写事务：幂等 / rollback / 注入的 clock 与 token                           #
# --------------------------------------------------------------------------- #


def test_the_second_identical_run_is_reused(factory: sessionmaker[Session]) -> None:
    _single_item_batch(factory, fields=[{}])
    service = _service(factory, tokens=_token_factory())

    first = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})
    second = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert first.blocked_code is None and first.reused is False
    assert second.reused is True
    # 首轮返修（P1-3 / P1-4）：复用的语义是「这次什么都没做、沿用上次那次运行」⇒
    # 出参的 `run_id` 必须是**那次已保存运行的** run_id，而不是本次新生成的那枚。
    assert second.run_id == first.run_id, "复用必须交出上次那次已保存运行的 run_id（§15.3）"
    assert second.records == first.records, "复用必须交出库里读回的既有结论"


def test_a_conflicting_existing_row_rolls_the_whole_write_back(
    factory: sessionmaker[Session],
) -> None:
    """唯一冲突由**约束**兜底（不是「先查后写」）：冲突 ⇒ rollback ⇒ 本次一行都不落。

    造法：先跑一遍拿到 2 条记录，删掉其中一条 ⇒ 既存行数(1) ≠ 本次记录数(2) ⇒ 走到写入，
    剩下的那条撞唯一键 ⇒ `IntegrityError` ⇒ rollback。

    首轮返修 P1-4 收紧后的判定：**唯一冲突 ≠ 可复用**。只有回滚后读回的 `record_key`
    集合与本次**完全一致**才算复用；这里库里 1 条 vs 本次 2 条，说明库里那次跑的和这次
    不是一回事 ⇒ 明确报 `BLOCK_PERSIST_FAILED`，**不得**再 `reused=True`
    （旧实现会把「一行都没写进去」报告成「已复用」）。
    """
    _single_item_batch(
        factory,
        fields=[{"page_no": 1}, {"page_no": 2}],
    )
    service = _service(factory, tokens=_token_factory())
    service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    with factory() as session:
        stale = session.scalar(select(JudgmentRecord).where(JudgmentRecord.record_key == "p:2"))
        assert stale is not None
        session.delete(stale)
        session.commit()

    outcome = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code == BLOCK_PERSIST_FAILED
    assert outcome.reused is False
    assert outcome.records == ()
    assert outcome.batch is None
    remaining = _rows(factory, select(JudgmentRecord).where(JudgmentRecord.batch_id == BATCH))
    assert len(remaining) == 1, "rollback 后不得留下本次写入的任何一行"
    assert remaining[0].record_key == "p:1"


def _rewrite_one_record_key(factory: sessionmaker[Session], old: str, new: str) -> None:
    """把库里 `record_key == old` 的那条**原地改写**成 `new`（只动键，不动别的列）。

    刻意**不**动 `input_digest`：本组用例要钉的是「只有键变了」这一种变化，
    连输入摘要一起改会让那行直接掉出 `_existing_run` 的查询条件（条数也跟着变），
    于是「条数比较」也能撞出来 —— 用例就退化成上面那一条了。
    """
    with factory() as session:
        row = session.scalar(select(JudgmentRecord).where(JudgmentRecord.record_key == old))
        assert row is not None, f"库里应当有一条 record_key={old} 的记录"
        row.record_key = new
        session.commit()


def test_a_rewritten_record_key_refuses_the_reuse(factory: sessionmaker[Session]) -> None:
    """M4 复用判据的真身：**键集合**一致，不是**条数**一致（单条记录那一档）。

    形状：跑一次 ⇒ 库里一条 `p:1`；把它的 `record_key` 就地改成 `p:9` —— **条数仍是 1**、
    `input_digest` **一个字节都没动**，变的只有键本身。重跑同一份输入 ⇒ 必须**拒绝复用**：
    库里那一次运行已经不是「同参数、同键集合」的那一次了。

    **为什么必须带控制组**：只断言「改键后不复用」证明不了任何东西 —— 一个把复用整个
    删掉的退化实现同样能让这条断言通过。所以中间先原样重跑一次并断言 `reused is True`：
    证明改键**之前**这套输入确实命中复用，第三次的变化**只**可能来自那枚被改掉的键。

    第三条断言「键变了 ⇒ 真的另落一次运行、而不是沿用旧行」：`reused is False` +
    `run_id` **不是**第一次那枚 + 库里新老两行并存 —— 复用若被误判，库里只会有一条
    `p:9`，本次那条 `p:1` 永远写不进去，两条断言同时红。
    """
    _single_item_batch(factory, fields=[{}])
    service = _service(factory, tokens=_token_factory())

    first = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})
    assert first.blocked_code is None and first.reused is False

    control = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})
    assert control.reused is True, "控制组：改键之前，同一份输入必须命中复用"
    assert control.run_id == first.run_id

    _rewrite_one_record_key(factory, "p:1", "p:9")

    third = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert third.reused is False, "键集合已经变了，不得沿用上一次运行"
    assert third.run_id != first.run_id, "拒绝复用 ⇒ 本次必须是一次新的落库"
    assert third.records, "拒绝复用 ⇒ 本次要真跑出结论，不是空手而归"
    keys = {
        row.record_key
        for row in _rows(factory, select(JudgmentRecord).where(JudgmentRecord.batch_id == BATCH))
    }
    assert keys == {"p:1", "p:9"}, keys


def test_a_renamed_record_key_among_two_records_refuses_the_reuse(
    factory: sessionmaker[Session],
) -> None:
    """同一件事的**多条记录**那一档：改掉其中一条的键，**条数一个不少**（2 ⇒ 2）。

    这一档才是「条数比较」真正骗人的地方：库里仍是 2 条、本次也是 2 条 ⇒
    `len(rows) == len(wanted)` 成立 ⇒ 条数口径会**判成复用**，而这两条里有一条
    根本不属于本次要的那组键。集合口径 `{p:1, p:9} != {p:1, p:2}` ⇒ 拒绝。

    结局为什么是 `BLOCK_PERSIST_FAILED` 而不是「另落一次运行」：本次要的 `p:1` 在库里
    还在（被改掉的是 `p:2`），插入时撞 `uq_judgment_record_identity` ⇒ `IntegrityError`
    ⇒ 整段回滚 ⇒ 回滚后读回仍对不上 ⇒ **明确失败**。**不得**把它报成 `reused=True`
    （P1-4：那是「一行都没写进去」被说成「已复用」）。

    与 `test_a_conflicting_existing_row_rolls_the_whole_write_back` 的分工：那条**删行**
    ⇒ 条数也变了（1 vs 2），条数口径照样抓得到；本条**行数不变**，只有集合口径抓得到。
    """
    _single_item_batch(factory, fields=[{"page_no": 1}, {"page_no": 2}])
    service = _service(factory, tokens=_token_factory())

    first = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})
    assert first.blocked_code is None and first.reused is False

    control = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})
    assert control.reused is True, "控制组：改键之前，同一份输入必须命中复用"

    _rewrite_one_record_key(factory, "p:2", "p:9")

    third = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert third.reused is False, "键集合已经变了，不得沿用上一次运行"
    assert third.run_id != first.run_id, "拒绝复用 ⇒ 不得交出上次那次运行的 run_id"
    assert third.blocked_code == BLOCK_PERSIST_FAILED
    rows = _rows(factory, select(JudgmentRecord).where(JudgmentRecord.batch_id == BATCH))
    assert len(rows) == 2, rows
    assert {row.record_key for row in rows} == {"p:1", "p:9"}, rows
    assert "existing_keys_mismatch=True" in (third.blocked_detail or "")


def test_the_run_id_comes_from_the_injected_token_factory(factory: sessionmaker[Session]) -> None:
    """`run_id` 服务端生成，调用方**不得**传入（防敌意自带 token）。"""
    _single_item_batch(factory, fields=[{}])

    outcome = _service(factory, tokens=lambda: "syn-fixed-token").run_batch(
        batch_id=BATCH, field_item_map={FIELD: ITEM_CODE}
    )

    assert outcome.run_id == "syn-fixed-token"


def test_timestamps_come_from_the_injected_clock(factory: sessionmaker[Session]) -> None:
    """DateTime 列无 `server_default` ⇒ 时间戳只能由注入的 clock 产出（§10）。"""
    _single_item_batch(factory, fields=[{}])

    service = _service(factory, clock=lambda: NOW)
    service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    rows = _rows(factory, select(JudgmentRecord).where(JudgmentRecord.batch_id == BATCH))
    assert rows
    assert all(row.created_at == NOW for row in rows)
    assert all(row.updated_at == NOW for row in rows)


# --------------------------------------------------------------------------- #
# 读事务 → 纯计算：证据列 / 未映射读数 / FORMULA 变量                            #
# --------------------------------------------------------------------------- #


def test_unparsable_review_reasons_make_the_reading_untrusted(
    factory: sessionmaker[Session],
) -> None:
    """证据文本读不出 ⇒ **判为不可信**（fail-closed），而不是「当它为空」——
    后者会把 `duplicate_field` 标记吃掉，让一条不可信读数被当成可信的去供给 FORMULA。"""
    _single_item_batch(factory, fields=[{"review_reasons": "{oops"}])

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code is None
    assert outcome.batch is not None and outcome.batch.quality_status is QualityStatus.NOT_JUDGED
    codes = {judgment.reason_code for record in outcome.records for judgment in record.judgments}
    assert UNTRUSTED_VALUE_CODE in codes


def test_a_non_list_review_reasons_payload_is_untrusted(factory: sessionmaker[Session]) -> None:
    """合法 JSON 但不是数组 ⇒ 同样不可信（形状不对就是读不出，不是「空」）。"""
    _single_item_batch(factory, fields=[{"review_reasons": '{"syn-key": 1}'}])

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    codes = {judgment.reason_code for record in outcome.records for judgment in record.judgments}
    assert UNTRUSTED_VALUE_CODE in codes


def test_a_reading_without_an_injected_mapping_is_not_judged(
    factory: sessionmaker[Session],
) -> None:
    """N-7：未映射的读数**不参与**判定（不猜下标对应），也不因此阻断整批。"""
    _single_item_batch(
        factory,
        fields=[{"field_name": "syn-mapped"}, {"field_name": "syn-orphan"}],
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={"syn-mapped": ITEM_CODE})

    assert outcome.blocked_code is None
    assert outcome.batch is not None and outcome.batch.quality_status is QualityStatus.FAIL
    # 标准里只有一项 ⇒ 只有它出判定；那条未映射的读数既没被判，也没把整批拖进阻断。
    judged = tuple(
        judgment.spec_item_id for record in outcome.records for judgment in record.judgments
    )
    assert judged == (f"syn-spec-item-{ITEM_CODE}",)


def test_a_formula_item_consumes_the_declared_variables(factory: sessionmaker[Session]) -> None:
    """§14：变量环境 = 声明 ∩ 供给。公式项**没有自己的读数**，环境仍要填上，
    否则每条 FORMULA 都会被误判成「结果缺失」（`NOT_JUDGED / result_missing`）。

    变量名 = 供给方读数经 `field_item_map` 翻译出的 `item_code`：所以公式声明的
    `variables` 就是**同记录内其它标准项的编码**（这里 `syn_a` / `syn_b`）。

    **本用例必须显式给出 `group_key` / `record_no`**（第四轮返修 ① 之后新增的理由）：
    这条用例要钉的是「公式能不能吃到声明的变量」，而它的形态恰好是「两项拼一个公式」
    —— 归属未定时，这正是「不同项拼出公式」那一类不可信拼装的形状，会先被
    `RECORD_OWNERSHIP_UNRESOLVED` 拦掉，§14 的供给根本走不到。填上归属四列 ⇒ 走
    §12 的优先分支 ⇒ 本用例继续只钉变量供给这一件事。「归属未定的同形状」由下面两条
    独立用例钉（`test_an_unowned_formula_stitched_from_two_items_blocks_the_batch` /
    `test_an_owned_formula_stitched_from_two_items_still_runs`）。
    """
    _seed(
        factory,
        fields=[
            {
                "field_name": "syn-var-a",
                "normalized_value": "1.5",
                "group_key": "syn-formula-group",
                "record_no": 1,
            },
            {
                "field_name": "syn-var-b",
                "normalized_value": "2.5",
                "group_key": "syn-formula-group",
                "record_no": 1,
            },
        ],
        versions=[{}],
        items=[
            {
                "item_code": "syn_sum",
                "criterion": FormulaCriterion(
                    expression="syn_a + syn_b",
                    variables=("syn_a", "syn_b"),
                    allowed=Interval(high=Decimal("10"), high_closed=True),
                ),
            },
            {"item_code": "syn_a", "criterion": UnilateralUpper(usl=Decimal("100"))},
            {"item_code": "syn_b", "criterion": UnilateralUpper(usl=Decimal("100"))},
        ],
    )

    outcome = _service(factory).run_batch(
        batch_id=BATCH,
        field_item_map={"syn-var-a": "syn_a", "syn-var-b": "syn_b"},
    )

    assert outcome.blocked_code is None
    judgments = tuple(judgment for record in outcome.records for judgment in record.judgments)
    formula = tuple(item for item in judgments if item.spec_item_id.endswith("syn_sum"))
    assert len(formula) == 1, "公式项自己也要出一条判定"
    assert formula[0].status is RuleStatus.PASS
    assert formula[0].measured == Decimal("4.0")


#: 「不同项拼出公式」那一组两条用例共用的标准项：一枚 FORMULA 吃 `syn_a` / `syn_b`
#: 两个变量（它们分别由**两个不同** `field_name` 的读数供给），外加这两个变量自己的
#: 标准项（缺了它们，读数会先撞 §13.1 方向二的 `SpecNotFoundError`，看不见本缺陷）。
_STITCH_ITEMS = (
    {
        "item_code": "syn_stitch_sum",
        "criterion": FormulaCriterion(
            expression="syn_a + syn_b",
            variables=("syn_a", "syn_b"),
            allowed=Interval(high=Decimal("10"), high_closed=True),
        ),
    },
    {"item_code": "syn_a", "criterion": UnilateralUpper(usl=Decimal("100"))},
    {"item_code": "syn_b", "criterion": UnilateralUpper(usl=Decimal("100"))},
)

#: 两个不同 `field_name` ⇒ 两个不同 `item_code` ⇒ **零碰撞**（老判据完全看不出问题）。
_STITCH_ITEM_MAP = {"syn-stitch-a": "syn_a", "syn-stitch-b": "syn_b"}


def test_an_unowned_formula_stitched_from_two_items_blocks_the_batch(
    factory: sessionmaker[Session],
) -> None:
    """第四轮缺陷 ①：**不同项拼出公式** ⇒ 归属未定 ⇒ 整批阻断（不再等碰撞发生）。

    形状：一页上两条读数，`field_name` 不同 ⇒ 经 `field_item_map` 落到**两个不同**
    `item_code`；配一个 FORMULA 标准项以这两个变量求值。`group_key` / `record_no`
    都是 `None` ⇒ §12 回落成「一页一条记录」。

    为什么它比「同项碰撞」更难发现：碰撞至少还留下「同一个码有两条读数」这个痕迹；
    这里**两个码各一条、零碰撞**，只查碰撞的老判据会**完全放行**。可这一页上完全可能
    是两条物理记录各贡献了一个字段：公式于是把两条不同记录的读数拼成一个值
    （`1.5 + 2.5 = 4.0`），落在允许区间里 ⇒ **判为合格**。这个值在库里、在 API 上、
    在报表里与真合格**完全同形**，事后无从发现 —— 编造比漏判更危险，因为它会被采信。

    所以判据必须是**前置**的：不看碰撞、也不看算出来的值是否「看起来协调」，只看
    「这一项要不要吃掉 ≥2 条不同读数」与「归属是否已定」这两件事；两者同时成立 ⇒ 阻断。

    断言三层，缺一层都可能被退化绕过：

    1. 码**精确等于** `RECORD_OWNERSHIP_UNRESOLVED`（不是包含关系）；
    2. `detail` 带 `cause=multi_source` —— 与 4-B 那条 `cause=collision` 分开，
       两种成因共用一个码，靠它才能说出「这次是哪一种」；
    3. 结论表 `judgment_record` **零行** —— 阻断 = 结论不落库。
    """
    _seed(
        factory,
        fields=[
            {"field_name": "syn-stitch-a", "normalized_value": "1.5"},
            {"field_name": "syn-stitch-b", "normalized_value": "2.5"},
        ],
        versions=[{}],
        items=_STITCH_ITEMS,
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map=_STITCH_ITEM_MAP)

    assert outcome.blocked_code == BLOCK_RECORD_OWNERSHIP_UNRESOLVED, outcome
    detail = outcome.blocked_detail or ""
    assert "cause=multi_source" in detail, detail
    assert "page_no=1" in detail, detail
    assert "item_code=syn_stitch_sum" in detail, detail
    assert "syn-stitch-a" in detail and "syn-stitch-b" in detail, detail

    # 阻断 = 结论不落库（不是「零行 + 假装通过」）。
    assert outcome.records == (), outcome
    assert outcome.batch is None, outcome
    written = _rows(factory, select(JudgmentRecord).where(JudgmentRecord.batch_id == BATCH))
    assert written == (), f"归属未定的拼装公式不得产出任何结论行：{written}"


def test_an_owned_formula_stitched_from_two_items_still_runs(
    factory: sessionmaker[Session],
) -> None:
    """反向守卫：**完全同样的形状**（同一个 FORMULA、同样两条不同项的读数），只把
    `group_key` / `record_no` 填上 ⇒ **不阻断**，批次正常跑出结论。

    这一条防的是「把归属判定整个删掉 / 写成永不放行，正例照样全绿」：上一条只断言了
    「会阻断」，而「永不放行」这一种退化 —— 归属已定却仍然整批阻断 —— **只有**这条
    反向用例抓得到（它会直接红在 `blocked_code` 非 `None` 或结论表零行上）。没有它，
    把 `_multi_source_items` 那道闸门里的 `if not ownership_resolved` 去掉也能全绿。

    它同时钉住「本闸门**不是**一刀切」：处置动作就是补 `group_key` / `record_no`，
    四列一填、无需改任何代码，本闸门自动解除。
    """
    _seed(
        factory,
        fields=[
            {
                "field_name": "syn-stitch-a",
                "normalized_value": "1.5",
                "group_key": "syn-stitch-group",
                "record_no": 3,
            },
            {
                "field_name": "syn-stitch-b",
                "normalized_value": "2.5",
                "group_key": "syn-stitch-group",
                "record_no": 3,
            },
        ],
        versions=[{}],
        items=_STITCH_ITEMS,
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map=_STITCH_ITEM_MAP)

    assert outcome.blocked_code is None, outcome
    assert outcome.records, outcome

    # 真跑出结论（不是「零行 + 假装通过」）：归属已定 ⇒ 两条读数合成**一条**记录。
    rows = _rows(factory, select(JudgmentRecord).where(JudgmentRecord.batch_id == BATCH))
    assert len(rows) == 1, rows
    assert rows[0].record_key == "p:1|g:syn-stitch-group|r:3", rows[0].record_key

    judgments = tuple(judgment for record in outcome.records for judgment in record.judgments)
    formula = tuple(item for item in judgments if item.spec_item_id.endswith("syn_stitch_sum"))
    assert len(formula) == 1, "公式项自己也要出一条判定（且只有一条）"
    assert formula[0].status is RuleStatus.PASS
    assert formula[0].measured == Decimal("4.0")


#: 第五轮返修 ② 那一组两条用例共用的标准项：**两个普通（非 FORMULA）检测项**。
#: 与上面 `_STITCH_ITEMS` 的差别是刻意的：那里靠「某一项要吃两条读数」才报得出
#: （`cause=multi_source`），这里**一个公式都没有** —— 两个项各自被自己的那条读数
#: 供给，既不碰撞、也不拼装，只剩「两个不同检测项同处一组」这一件事实。
_PLAIN_PAIR_ITEMS = (
    {"item_code": "syn_plain_a", "criterion": UnilateralUpper(usl=Decimal("100"))},
    {"item_code": "syn_plain_b", "criterion": UnilateralUpper(usl=Decimal("100"))},
)

#: 两个不同 `field_name` ⇒ 两个不同 `item_code` ⇒ 零碰撞、零多源。
_PLAIN_PAIR_ITEM_MAP = {"syn-plain-a": "syn_plain_a", "syn-plain-b": "syn_plain_b"}


def test_two_unowned_ordinary_items_on_one_page_block_the_batch(
    factory: sessionmaker[Session],
) -> None:
    """第五轮缺陷 ②：**不同的普通检测项**、归属未定 ⇒ 整批阻断，**不得**默认
    「整页就是一条记录」。

    ### 为什么前两道闸门都抓不到它

    一页表格上两个检测项各测一次，是生产里**最常见**的形状，而它身上没有任何可疑痕迹：

    * 不碰撞 —— 两个 `item_code` **各一条**读数（`sorted(collisions)` 为空）；
    * 不多源 —— 标准里**没有** FORMULA，没有任何一项要吃掉两条读数
      （`_multi_source_items` 为空）。

    于是老实现走 §12 的回落分支 `p:{page_no}`，把这一页的两条读数并成**一条**记录：
    两次测量共用一条记录身份，两个检测项各自拿对方的记录归属 —— 结论照样算得出来、
    照样落库，与真结论**完全同形**。

    ### 断言三层（与另两道闸门同一口径）

    1. 码**精确等于** `RECORD_OWNERSHIP_UNRESOLVED`；
    2. `detail` 带 `cause=page_fallback` —— 与 `multi_source` / `collision` 分开，
       否则运维分不清这次要补归属四列还是修公式；
    3. `judgment_record` **零行** —— 阻断 = 不产出结论。
    """
    _seed(
        factory,
        fields=[
            {"field_name": "syn-plain-a", "normalized_value": "1.5"},
            {"field_name": "syn-plain-b", "normalized_value": "2.5"},
        ],
        versions=[{}],
        items=_PLAIN_PAIR_ITEMS,
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map=_PLAIN_PAIR_ITEM_MAP)

    assert outcome.blocked_code == BLOCK_RECORD_OWNERSHIP_UNRESOLVED, outcome
    detail = outcome.blocked_detail or ""
    assert "cause=page_fallback" in detail, detail
    assert "page_no=1" in detail, detail
    # 确定性：同一组里多个编码同时命中时，「先报哪一个」不能依赖读数遍历顺序。
    assert "item_code=syn_plain_a" in detail, detail
    assert "syn-plain-a" in detail and "syn-plain-b" in detail, detail

    assert outcome.records == (), outcome
    assert outcome.batch is None, outcome
    written = _rows(factory, select(JudgmentRecord).where(JudgmentRecord.batch_id == BATCH))
    assert written == (), f"归属未定的一组读数不得产出任何结论行：{written}"


def test_two_owned_ordinary_items_on_one_page_still_run(
    factory: sessionmaker[Session],
) -> None:
    """反向守卫：**完全同样的形状**（同样两个普通项、同样两条读数），只把 `group_key` /
    `record_no` 填上 ⇒ **不阻断**，两条读数合成一条记录、两个项各出一条判定。

    这一条防的是「把闸门写成永不放行」那种退化：上一条只断言了「会阻断」，而
    「归属已定却仍然整批阻断」**只有**这条反向用例抓得到（它直接红在
    `blocked_code` 非 `None` 或结论表零行上）。没有它，把闸门三里的
    `if not ownership_resolved` 去掉也能全绿。

    它同时钉住「本闸门**不是**一刀切」：处置动作就是补归属四列，无需改任何代码，
    四列一填本闸门自动解除 —— 这正是 `RECORD_OWNERSHIP_UNRESOLVED` 这条阻断码
    对运维承诺的东西。
    """
    _seed(
        factory,
        fields=[
            {
                "field_name": "syn-plain-a",
                "normalized_value": "1.5",
                "group_key": "syn-plain-group",
                "record_no": 2,
            },
            {
                "field_name": "syn-plain-b",
                "normalized_value": "2.5",
                "group_key": "syn-plain-group",
                "record_no": 2,
            },
        ],
        versions=[{}],
        items=_PLAIN_PAIR_ITEMS,
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map=_PLAIN_PAIR_ITEM_MAP)

    assert outcome.blocked_code is None, outcome
    rows = _rows(factory, select(JudgmentRecord).where(JudgmentRecord.batch_id == BATCH))
    assert len(rows) == 1, rows
    assert rows[0].record_key == "p:1|g:syn-plain-group|r:2", rows[0].record_key

    judgments = tuple(judgment for record in outcome.records for judgment in record.judgments)
    assert len(judgments) == 2, judgments
    assert {str(item.spec_item_id).removeprefix("syn-spec-item-") for item in judgments} == {
        "syn_plain_a",
        "syn_plain_b",
    }, "归属已定 ⇒ 两个检测项各出一条判定，一个都不少"


def test_grouped_readings_share_one_record_key(factory: sessionmaker[Session]) -> None:
    """§12 优先分支：四列齐 ⇒ 同一逻辑记录落到同一条 `judgment_record`。

    首轮返修 P1-2：优先分支原先返回的 key **不含页身份** ⇒ 跨页同组同记录会被并成
    一条（漏判）。修后 key 形态是 `p:{page_no}|g:{group_key}|r:{record_no}`；
    「同一逻辑记录」的合并范围因此限定在**同一页内**，跨页是两条记录。
    """
    _single_item_batch(
        factory,
        fields=[
            {"page_no": 1, "group_key": "syn-group", "record_no": 7},
            {"page_no": 1, "group_key": "syn-group", "record_no": 7},
        ],
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code is None
    rows = _rows(factory, select(JudgmentRecord).where(JudgmentRecord.batch_id == BATCH))
    assert len(rows) == 1
    assert rows[0].record_key == "p:1|g:syn-group|r:7"


def test_the_same_group_and_record_on_two_pages_are_two_records(
    factory: sessionmaker[Session],
) -> None:
    """P1-2 的服务级回归：跨页同组同记录**不得**合并成一条（否则第二页的读数没被判）。"""
    _single_item_batch(
        factory,
        fields=[
            {"page_no": 1, "group_key": "syn-group", "record_no": 7},
            {"page_no": 2, "group_key": "syn-group", "record_no": 7},
        ],
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code is None
    rows = _rows(factory, select(JudgmentRecord).where(JudgmentRecord.batch_id == BATCH))
    assert len(rows) == 2
    assert sorted(row.record_key for row in rows) == [
        "p:1|g:syn-group|r:7",
        "p:2|g:syn-group|r:7",
    ]


# --------------------------------------------------------------------------- #
# §9.3 读侧聚合                                                                 #
# --------------------------------------------------------------------------- #


def test_an_unknown_batch_queries_as_none(factory: sessionmaker[Session]) -> None:
    """服务侧不抛错、不发 HTTP 语义：不存在就是 `None`，404 由 router 翻。"""
    assert JudgmentQueryService(session_factory=factory).get("syn-missing") is None


def test_a_run_asked_for_under_an_absent_batch_is_none(factory: sessionmaker[Session]) -> None:
    """`get_run` 的**第一道**判空：批次行不存在 ⇒ `None`（M10 存活变异体的落点）。

    为什么必须造一枚「孤儿运行行」：第二道判据是 `run is None or run.batch_id != batch_id`，
    在「批次不存在 + run_id 属于别的批次」时**也会**返回 `None`。两支给出的出参完全一样，
    只问 `(不存在的 batch_id, 真实 run_id)` 的话，把第一道判空删掉（改成 `if False:`）
    的变异体照样存活 —— 它不是被抓到，是没人走到那一行。

    所以这里让运行行的 `batch_id` 与查询的 `batch_id` **一致**、而 `ScanBatch` 行缺失：
    第一道判空在 ⇒ 立即 `None`；判空被删 ⇒ 走到 `_view_for_run`，带着空记录给出一枚
    视图（不再是 `None`）。两支由此可分。

    末位那条断言是同一事实的用户视角写法（真实 run_id + 一个从未建过的 batch_id），
    它顺带证明「批次不存在」时不会因为 run_id 真实就给出别的批次的数据。
    """
    _single_item_batch(factory, fields=[{}])
    outcome = _service(factory, tokens=_token_factory()).run_batch(
        batch_id=BATCH, field_item_map={FIELD: ITEM_CODE}
    )
    assert outcome.blocked_code is None
    assert outcome.run_id is not None

    # 一枚「属于 syn-batch-absent、但批次行从未落库」的运行行（数据不一致的真实形态）。
    _seed_current_run(factory, run_id="syn-run-orphan", batch_id="syn-batch-absent")

    service = JudgmentQueryService(session_factory=factory)
    assert service.get_run("syn-batch-absent", "syn-run-orphan") is None
    assert service.get_run("syn-batch-never-created", outcome.run_id) is None


def test_a_batch_without_any_record_is_not_judged_on_both_columns(
    factory: sessionmaker[Session],
) -> None:
    """§8：空输入聚合 ⇒ 两列 `not_judged`，**不得** `pass`。"""
    _seed(factory, fields=[{}])

    view = JudgmentQueryService(session_factory=factory).get(BATCH)

    assert view is not None
    assert view.quality_status == JUDGMENT_STATUS_NOT_JUDGED
    assert view.workflow_status == WORKFLOW_NOT_JUDGED
    assert view.records == ()


def test_a_corrupt_status_text_rolls_up_as_not_judged(factory: sessionmaker[Session]) -> None:
    """库里出现域外状态串是数据损坏：fail-closed 到 `NOT_JUDGED`，绝不朝 `pass` 猜。"""
    _seed(factory, fields=[{}])
    _seed_current_run(factory)
    _insert(
        factory,
        JudgmentRecord(
            id="syn-rec-1",
            batch_id=BATCH,
            record_key="p:1",
            run_id="syn-run-1",
            spec_version=SPEC_VERSION,
            policy_version=policy_digest(POLICY),
            quality_status="syn-bogus",
            workflow_status="syn-bogus",
            duplicate=False,
            ctq_veto=False,
            reason_code=None,
            reason="",
            created_at=NOW,
            updated_at=NOW,
        ),
    )

    view = JudgmentQueryService(session_factory=factory).get(BATCH)

    assert view is not None
    assert view.quality_status == JUDGMENT_STATUS_NOT_JUDGED
    assert view.workflow_status == WORKFLOW_NOT_JUDGED
    assert len(view.records) == 1


def test_items_are_grouped_by_their_own_record(factory: sessionmaker[Session]) -> None:
    """项级行必须挂在各自的记录上；没有项级行的记录给出空元组，不是 `None`。"""
    _seed(factory, fields=[{}])
    _seed_current_run(factory, record_count=2)
    rows = tuple(
        JudgmentRecord(
            id=f"syn-rec-{key}",
            batch_id=BATCH,
            record_key=key,
            run_id="syn-run-1",
            spec_version=SPEC_VERSION,
            policy_version=policy_digest(POLICY),
            quality_status="fail",
            workflow_status="pending_review",
            duplicate=False,
            ctq_veto=False,
            reason_code="major_deviation",
            reason="SYNTHETIC",
            created_at=NOW,
            updated_at=NOW,
        )
        for key in ("p:1", "p:2")
    )
    _insert(
        factory,
        *rows,
        JudgmentItem(
            id="syn-item-row-1",
            record_id="syn-rec-p:1",
            spec_item_id="syn-spec-item",
            spec_version=SPEC_VERSION,
            policy_version=policy_digest(POLICY),
            standard_kind="customer",
            compare_target="measured",
            judgment_type="unilateral_upper",
            is_ctq=False,
            status="fail",
            measured="0.090",
            allowed_high="0.05",
            severity="major",
            reason_code="major_deviation",
            reason="SYNTHETIC",
            created_at=NOW,
        ),
    )

    view = JudgmentQueryService(session_factory=factory).get(BATCH)

    assert view is not None
    assert [record.record_key for record in view.records] == ["p:1", "p:2"]
    assert len(view.records[0].items) == 1
    assert view.records[1].items == ()
    # Decimal 一律文本：尾随零不能被解析成浮点再格式化掉。
    assert view.records[0].items[0].measured == "0.090"


# --------------------------------------------------------------------------- #
# §11 codec：8 类往返 + fail-closed                                             #
# --------------------------------------------------------------------------- #

_ALL_CRITERIA = (
    BilateralTolerance(nominal=Decimal("1.000"), upper_deviation=Decimal("0.10")),
    UnilateralUpper(usl=Decimal("0.05"), closed=True),
    UnilateralLower(lsl=Decimal("-0.05"), closed=False),
    RangeCriterion(low=Decimal("0"), low_closed=True, high=Decimal("1"), high_closed=False),
    EnumCriterion(allowed=("SYN-A", "SYN-B")),
    GradeCriterion(bands=(GradeBand(grade="A", high=Decimal("0.5")),), allowed=("A",)),
    BooleanCriterion(true_tokens=("YES",), false_tokens=("NO",), expected=True),
    FormulaCriterion(
        expression="a + b",
        variables=("a", "b"),
        allowed=Interval(low=Decimal("0"), high=Decimal("10")),
    ),
)


def test_eight_criterion_types_round_trip_verbatim() -> None:
    """§11.3 第 1 条：往返恒等，且 `str(Decimal)` 逐字一致（尾数也是判据的一部分）。"""
    for criterion in _ALL_CRITERIA:
        encoded = encode_criterion(criterion)
        decoded = decode_criterion(encoded)

        assert type(decoded) is type(criterion)
        assert decoded == criterion
        assert encoded.digest == criterion_digest(criterion)
        assert encoded.digest == criterion_digest(decoded)


def test_an_unregistered_criterion_type_is_refused() -> None:
    """§11.3 第 3 条：未知类型 fail-closed —— **不**回退成空条件。"""
    with pytest.raises(SpecCodecError):
        encode_criterion(Interval())
    with pytest.raises(SpecCodecError):
        criterion_digest(Interval())
    with pytest.raises(SpecCodecError):
        decode_criterion(CriterionPayload("SynBogus", "{}", "0" * 64))


def test_a_payload_missing_a_field_is_refused() -> None:
    """缺字段不得按 dataclass 默认值补齐 —— 那等于凭空补一个判据。"""
    with pytest.raises(SpecCodecError):
        decode_criterion(CriterionPayload("UnilateralUpper", json.dumps({"usl": "0.05"}), "0"))


def test_a_payload_with_an_unregistered_field_is_refused() -> None:
    """多出来的字段不得静默丢弃 —— 那等于承认有一半标准没被读懂。"""
    body = json.dumps({"usl": "0.05", "closed": True, "syn-extra": 1})
    with pytest.raises(SpecCodecError):
        decode_criterion(CriterionPayload("UnilateralUpper", body, "0"))


def test_a_payload_that_is_not_a_json_object_is_refused() -> None:
    with pytest.raises(SpecCodecError):
        decode_criterion(CriterionPayload("UnilateralUpper", "[1, 2]", "0"))
    with pytest.raises(SpecCodecError):
        decode_criterion(CriterionPayload("UnilateralUpper", "{oops", "0"))


def test_a_decimal_that_is_not_decimal_text_is_refused() -> None:
    """`Decimal` 必须是**十进制文本**：裸 JSON number 会被解析成二进制近似值。"""
    with pytest.raises(SpecCodecError):
        decode_criterion(
            CriterionPayload("UnilateralUpper", json.dumps({"usl": 5, "closed": True}), "0")
        )
    with pytest.raises(SpecCodecError):
        decode_criterion(
            CriterionPayload("UnilateralUpper", json.dumps({"usl": "syn-nan", "closed": True}), "0")
        )


def test_a_flag_that_is_not_a_bool_is_refused() -> None:
    """`closed` 是一比特事实：不接受 `0` / `1` / `"yes"` 顶替。"""
    with pytest.raises(SpecCodecError):
        decode_criterion(
            CriterionPayload("UnilateralUpper", json.dumps({"usl": "0.05", "closed": "yes"}), "0")
        )


def test_a_text_field_that_is_not_a_string_is_refused() -> None:
    body = json.dumps(
        {
            "expression": 123,
            "variables": [],
            "allowed": {"low": None, "low_closed": True, "high": "1", "high_closed": True},
        }
    )
    with pytest.raises(SpecCodecError):
        decode_criterion(CriterionPayload("FormulaCriterion", body, "0"))


def test_a_tuple_field_that_is_not_a_list_of_strings_is_refused() -> None:
    with pytest.raises(SpecCodecError):
        decode_criterion(CriterionPayload("EnumCriterion", json.dumps({"allowed": "ABC"}), "0"))
    with pytest.raises(SpecCodecError):
        decode_criterion(
            CriterionPayload("EnumCriterion", json.dumps({"allowed": ["SYN-A", 2]}), "0")
        )


def test_grade_bands_that_are_not_a_list_are_refused() -> None:
    with pytest.raises(SpecCodecError):
        decode_criterion(
            CriterionPayload("GradeCriterion", json.dumps({"allowed": [], "bands": 5}), "0")
        )


# --------------------------------------------------------------------------- #
# §10 表形态：Decimal 列是 Text，列默认值由应用层口径产出                        #
# --------------------------------------------------------------------------- #

_DECIMAL_COLUMNS = (
    "measured",
    "measured_low",
    "measured_high",
    "allowed_low",
    "allowed_high",
    "nominal",
    "deviation",
    "usl",
    "lsl",
)


def test_every_decimal_column_is_text_and_never_float() -> None:
    """§10.4：Decimal 一律 `Text`（十进制文本），**不得** Float —— 落成 REAL 就没了尾数。"""
    table = Base.metadata.tables["judgment_item"]
    for name in _DECIMAL_COLUMNS:
        assert isinstance(table.c[name].type, Text), name


def test_column_defaults_are_applied_when_the_row_is_written(
    factory: sessionmaker[Session],
) -> None:
    """只填必填列：其余列落到**模块显式声明**的默认值（两列默认 `not_judged`，不是 `pass`）。"""
    _seed(factory, fields=[{}])
    _insert(
        factory,
        JudgmentRecord(
            id="syn-rec-default",
            batch_id=BATCH,
            record_key="p:1",
            run_id="syn-run-default",
            spec_version=SPEC_VERSION,
            policy_version=policy_digest(POLICY),
            created_at=NOW,
            updated_at=NOW,
        ),
        JudgmentItem(
            id="syn-item-default",
            record_id="syn-rec-default",
            spec_item_id="syn-spec-item",
            spec_version=SPEC_VERSION,
            policy_version=policy_digest(POLICY),
            judgment_type="unilateral_upper",
            created_at=NOW,
        ),
    )

    statement = select(JudgmentRecord).where(JudgmentRecord.id == "syn-rec-default")
    record = _rows(factory, statement)[0]
    assert record.quality_status == JUDGMENT_STATUS_NOT_JUDGED
    assert record.workflow_status == WORKFLOW_NOT_JUDGED
    assert record.duplicate is False
    assert record.ctq_veto is False
    assert record.reason == ""

    item = _rows(factory, select(JudgmentItem).where(JudgmentItem.id == "syn-item-default"))[0]
    assert item.status == JUDGMENT_STATUS_NOT_JUDGED
    assert item.severity == SEVERITY_INFO
    assert item.is_ctq is False
    assert item.measured is None
    assert item.measured_low_closed is False
    assert item.allowed_high_closed is False


def test_decimal_text_survives_a_round_trip_verbatim(factory: sessionmaker[Session]) -> None:
    """`str(Decimal)` 写进去、原样读出来：`"0.100"` 不得变成 `0.1`。"""
    _seed(factory, fields=[{}])
    _insert(
        factory,
        JudgmentRecord(
            id="syn-rec-text",
            batch_id=BATCH,
            record_key="p:1",
            run_id="syn-run-text",
            spec_version=SPEC_VERSION,
            policy_version=policy_digest(POLICY),
            quality_status="fail",
            workflow_status="pending_review",
            reason="SYNTHETIC",
            created_at=NOW,
            updated_at=NOW,
        ),
        JudgmentItem(
            id="syn-item-text",
            record_id="syn-rec-text",
            spec_item_id="syn-spec-item",
            spec_version=SPEC_VERSION,
            policy_version=policy_digest(POLICY),
            judgment_type="unilateral_upper",
            status="fail",
            measured="0.100",
            nominal="1.000",
            deviation="-0.900",
            severity="major",
            reason="SYNTHETIC",
            created_at=NOW,
        ),
    )

    item = _rows(factory, select(JudgmentItem).where(JudgmentItem.id == "syn-item-text"))[0]

    assert item.measured == "0.100"
    assert item.nominal == "1.000"
    assert item.deviation == "-0.900"
    assert not isinstance(item.measured, float)


def test_the_record_identity_constraint_is_the_idempotency_key() -> None:
    """§15.3 幂等键：有名字，且**含输入摘要**（首轮返修从四列扩成五列）。

    四列版本不含输入 ⇒ 改了读数重跑仍然命中同一个键 ⇒ 服务端会「复用」一份其实已经
    过期的结论。加上 `input_digest` 之后，「同样的输入 + 同样的版本 + 同样的策略」才是
    同一次判定。
    """
    table = Base.metadata.tables["judgment_record"]
    named = {
        constraint.name: tuple(column.name for column in constraint.columns)
        for constraint in table.constraints
        if constraint.name
    }
    assert "uq_judgment_record_identity" in named
    assert named["uq_judgment_record_identity"] == (
        "batch_id",
        "record_key",
        "spec_version",
        "policy_version",
        "input_digest",
    )


# --------------------------------------------------------------------------- #
# 第二轮返修：审计提交的原子回滚（三条）                                        #
# --------------------------------------------------------------------------- #
#
# 这一组钉的是「审计行与结论行是不是同一次提交」：
#
# * `_persist` 在自己 session 里 commit 结论行、`_write_run_row` 在**另一个** session
#   里写审计行 ⇒ 两者之间隔着一次已经成功的提交，审计写失败时结论行已经生效；
# * `run_batch` 的错误处理不回滚那次提交，而是再补一枚 `status="blocked"` /
#   `record_count=0` 的审计行去描述一个其实已经落库成功的运行 ⇒ 库里出现自相矛盾的
#   审计行，调用方同时收到「本次判定未生效」。
#
# 失败一律用**真实的库故障**造（DROP 掉 `judgment_run` 表），不 mock：mock 只能证明
# 「我调到了那个假对象」，证明不了「这两个写真的在同一事务里」。


def _drop_run_table(factory: sessionmaker[Session]) -> None:
    """把 `judgment_run` 表从这个用例的临时库里 DROP 掉（真实故障，不是 mock）。"""
    Base.metadata.tables["judgment_run"].drop(factory.kw["bind"])


def test_a_failed_audit_write_rolls_the_verdict_rows_back(
    factory: sessionmaker[Session],
) -> None:
    """成功路径的原子性：审计行写不进去 ⇒ **结论行一并回滚**，不得留下半截结论。

    修法前 `_persist` 先 commit 结论行、`_write_run_row` 后写审计行；后者失败 ⇒ 库里
    躺着本次算出来的 `judgment_record` / `judgment_item`，`run_batch` 却再去写一枚
    `status="blocked"` / `record_count=0` 的审计行 —— 一枚**自相矛盾**的审计行：它说
    「阻断、0 行」，而同 `run_id` 的结论行就在库里。调用方同时收到 HTTP 500
    「判定结论未能落库，本次判定未生效」，而结论其实已经生效。

    修法：审计行与结论行并进**同一个事务** ⇒ 任一失败则整段回滚。
    """
    _single_item_batch(factory, fields=[{}])
    service = _service(factory, tokens=_token_factory())
    _drop_run_table(factory)

    outcome = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code is not None, "审计行写失败 ⇒ 必须阻断，不得报成功"
    assert outcome.blocked_code == BLOCK_AUDIT_WRITE_FAILED, outcome
    # 与 `BLOCK_PERSIST_FAILED` 分属两条通道：后者说「结论没落库」，本码说
    # 「审计没落库 ⇒ 这次运行毫无留痕」。混成一个码，运维看到 500 只会无脑重跑。
    assert outcome.blocked_code != BLOCK_PERSIST_FAILED, outcome
    assert outcome.records == (), outcome

    record_rows = _rows(factory, select(JudgmentRecord).where(JudgmentRecord.batch_id == BATCH))
    assert record_rows == (), f"审计写失败 ⇒ 结论行必须一并回滚，实测 {len(record_rows)} 行"
    item_rows = _rows(factory, select(JudgmentItem))
    assert item_rows == (), f"审计写失败 ⇒ 项级行必须一并回滚，实测 {len(item_rows)} 行"


def test_a_blocked_run_whose_audit_row_fails_is_surfaced(
    factory: sessionmaker[Session],
) -> None:
    """阻断路径**必须检查** `_write_run_row` 的返回值（成功路径检查了、阻断路径没检查）。

    修法前 `_finish_blocked` 吞掉返回值 ⇒ 「阻断也要留痕」这条硬要求**没有执行保障**：
    审计行没落下去，调用方拿到的却是一份看起来正常的阻断响应（有码、有原因、无告警）。
    """
    _seed(factory, fields=[{}], versions=[{}], items=[{"item_code": "SYN-ITEM-OTHER"}])
    service = _service(factory, tokens=_token_factory())
    _drop_run_table(factory)

    outcome = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    # 不是「看起来正常的 `SPEC_MISSING` 阻断」，而是独立的稳定码。
    assert outcome.blocked_code == BLOCK_AUDIT_WRITE_FAILED, outcome
    assert outcome.blocked_code != BLOCK_SPEC_MISSING, "审计没写下去，不得报成普通的阻断"
    assert outcome.blocked_code != BLOCK_PERSIST_FAILED, outcome
    assert outcome.records == (), outcome


def test_the_run_row_existence_check_is_scoped_to_the_batch(
    factory: sessionmaker[Session],
) -> None:
    """`_write_run_row` 的存在性判断必须带 `batch_id`。

    修法前只按主键 `id` 过滤 ⇒ 跨批次同 token 时它判定「行已存在」⇒ 走 UPDATE 分支，
    而那条 UPDATE **带** `batch_id` 条件 ⇒ 打到 0 行 ⇒ commit 照样成功 ⇒ 返回「成功」。
    本批次一行都没有，调用方却拿到了成功 —— 一次**静默空写**。
    """
    _seed(factory, batch_id="syn-batch-other", fields=[{}])
    _seed(factory, fields=[{}])
    _insert(
        factory,
        JudgmentRun(
            id="syn-shared-token",
            batch_id="syn-batch-other",
            spec_version=SPEC_VERSION,
            policy_version=policy_digest(POLICY),
            status="ok",
            record_count=0,
            is_current=True,
            started_at=NOW,
            finished_at=NOW,
        ),
    )
    service = _service(factory)

    failure = service._write_run_row(
        run_id="syn-shared-token",
        batch_id=BATCH,
        spec_version=SPEC_VERSION,
        policy_version=policy_digest(POLICY),
        input_digest="syn-digest",
        status="ok",
        blocked_code=None,
        blocked_detail=None,
        record_count=1,
    )

    assert failure is not None, "跨批次同 token ⇒ 必须报失败，不得静默返回「成功」"
    written = _rows(factory, select(JudgmentRun).where(JudgmentRun.batch_id == BATCH))
    assert written == (), f"本批次不得留下任何运行行：{written}"


# --------------------------------------------------------------------------- #
# M7：`spec_item.criterion_digest` 必须是**关卡**，不是旁注                       #
# --------------------------------------------------------------------------- #
#
# `decode_criterion` 刻意不校验 `payload.digest`（§11.3 的往返契约与「防漂移」是两件
# 事，codec 的 docstring 明写比对由调用方做）。但全仓**没有任何调用方比** —— 唯一读侧
# `_spec_item_of` 把库里那一列读出来传给解码器，解码器一次都没比就丢掉了。
#
# 后果（41 号实测）：把 RangeCriterion 的 high 从 0.05 改成 0.50（JSON 合法、字段结构
# 合法）⇒ 解码成功、不抛异常、重算摘要与库里存的摘要不一致 ⇒ 没有 raise、没有 `_Block`、
# 没有阻断 ⇒ 被改宽的判据直接参与判定，把 FAIL 洗成 PASS。


def _range(low: str, high: str) -> RangeCriterion:
    """闭区间判据（`low_closed` / `high_closed` 恒 True，避免与开闭语义纠缠）。"""
    return RangeCriterion(low=Decimal(low), low_closed=True, high=Decimal(high), high_closed=True)


def test_a_criterion_payload_that_disagrees_with_its_digest_is_blocked(
    factory: sessionmaker[Session],
) -> None:
    """M7：载荷能解码、但重算摘要与库里那列对不上 ⇒ **整批阻断**，不得参与判定。

    造法照 41 号实测那条最硬的路径：`criterion_payload` 被改成**宽**区间（0.00–0.50，
    读数 0.09 落在里面 ⇒ PASS），而 `criterion_digest` 还留着**窄**区间（0.00–0.05 ⇒
    FAIL）那一枚。两者都是合法 JSON、字段结构都对，解码器**不会**抛异常。

    「只告警」在这里等于没关卡：告警没人看，而判定照样拿被改宽的判据算出 PASS。
    """
    narrow = _range("0.00", "0.05")
    wide = _range("0.00", "0.50")
    # 自证：两份判据的摘要确实不同（否则这条用例什么都没造出来）。
    assert encode_criterion(narrow).digest != encode_criterion(wide).digest

    _seed(
        factory,
        fields=[{"normalized_value": "0.09"}],
        versions=[{}],
        # 载荷换成宽区间，摘要仍是窄区间那一枚 ⇒ 两列互相矛盾。
        items=[
            {
                "item_code": ITEM_CODE,
                "criterion": narrow,
                "criterion_payload": encode_criterion(wide).payload,
            }
        ],
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code == BLOCK_SPEC_MISSING, outcome
    assert outcome.records == (), outcome
    assert outcome.batch is None, outcome
    written = _rows(factory, select(JudgmentRecord).where(JudgmentRecord.batch_id == BATCH))
    assert written == (), f"被篡改的判据不得产出任何结论行：{written}"


def test_m7_guard_a_consistent_criterion_still_runs(factory: sessionmaker[Session]) -> None:
    """反向守卫：载荷与摘要**一致**的标准项不得被 M7 的关卡一起拦掉。

    少了这条，「摘要比对」会被修成「永不放行」—— 那比不比更糟：判定彻底跑不起来。
    """
    wide = _range("0.00", "0.50")
    _seed(
        factory,
        fields=[{"normalized_value": "0.09"}],
        versions=[{}],
        items=[{"item_code": ITEM_CODE, "criterion": wide}],
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code is None, outcome
    assert outcome.batch is not None
    assert outcome.batch.quality_status is QualityStatus.PASS, outcome


# --------------------------------------------------------------------------- #
# 第四轮返修 ②：判定语境快照 + 历史运行重建                                      #
# --------------------------------------------------------------------------- #
#
# 下面这组助手是 `judgment_service._canonical_input_of` 那个**长度前缀**线格式的逆变换。
# 写在这儿而不是让服务导出一个解码器，是刻意的：重建必须由**读侧**独立做一遍 —— 若复用
# 服务自己的编码逻辑，那叫回读，不叫重建。格式是**自定界**的（`<长度>:<文本>`），所以
# 逆变换是确定的；解析没耗尽输入就在断言里炸，不会静默给出一份「差不多」的读数。


def _unwrap_one(text: str, pos: int) -> tuple[str, int]:
    """从 `pos` 处解一个 `_wrap_text` 块 ⇒ `(原文, 新位置)`。"""
    colon = text.index(":", pos)
    length = int(text[pos:colon])
    start = colon + 1
    return text[start : start + length], start + length


def _unwrap_all(text: str) -> tuple[str, ...]:
    """整串 `_wrap_text` 块流 ⇒ 逐个原文；末尾有残余 ⇒ 直接炸（格式不容许残余）。"""
    chunks: list[str] = []
    pos = 0
    while pos < len(text):
        chunk, pos = _unwrap_one(text, pos)
        chunks.append(chunk)
    return tuple(chunks)


def _unrender_entries(text: str) -> dict[str, str]:
    """`_render_entries` 的逆变换：`"<条数>\\n<键长>:<键>=<值长>:<值>…"` ⇒ 原字典。"""
    if text == "0":
        return {}
    count_text, _, body = text.partition("\n")
    entries = body.split("\n")
    assert len(entries) == int(count_text), f"条目数前缀与实际条数不符：{text!r}"
    rebuilt: dict[str, str] = {}
    for entry in entries:
        key, _, rest = entry.partition("=")
        rebuilt[key.split(":", 1)[1]] = rest.split(":", 1)[1]
    return rebuilt


def _unrender_scalar(text: str) -> str | bool | None:
    """`_render_scalar` 的逆变换：`n` / `b0` / `b1` / `s<原文>`。"""
    if text == "n":
        return None
    if text == "b0":
        return False
    if text == "b1":
        return True
    assert text.startswith("s"), f"无法解析的标量与类型字符：{text!r}"
    return text[1:]


def _unrender_tuple(text: str) -> tuple[str, ...]:
    """`_render_tuple` 的逆变换：`t<条数>` + 逐个 `_wrap_text`（条数**只取一位**）。

    只取一位不是偷懒：`_render_tuple` 的条数前缀与后面的长度前缀**同为数字且无分隔符**，
    条数 ≥10 时编码本身就是歧义的。本文件的用例一律用 0 / 1 条 `review_reasons`
    （默认 `"[]"` ⇒ 0 条）⇒ 一位足够；解析后**必须正好耗尽**输入，耗尽不了就炸 ——
    所以这里不会静默解析出一个错位数。
    """
    assert text.startswith("t"), f"元组串必须以 t 开头：{text!r}"
    count = int(text[1:2])
    rest = text[2:]
    items: list[str] = []
    pos = 0
    for _ in range(count):
        chunk, pos = _unwrap_one(rest, pos)
        items.append(chunk)
    assert pos == len(rest), f"元组解析未耗尽输入：{text!r}"
    return tuple(str(_unrender_scalar(item)) for item in items)


def _reading_from(chunk: str) -> Reading:
    """一条读数的 `_render_entries` 块 ⇒ `Reading`（十二个输入维度全部还原）。"""
    entries = _unrender_entries(chunk)

    def opt_str(key: str) -> str | None:
        value = _unrender_scalar(entries[key])
        return None if value is None else str(value)

    raw_record_no = _unrender_scalar(entries["record_no"])
    return Reading(
        page_no=int(str(_unrender_scalar(entries["page_no"]))),
        field_name=str(_unrender_scalar(entries["field_name"])),
        raw_text=str(_unrender_scalar(entries["raw_text"])),
        normalized_value=opt_str("normalized_value"),
        unit=opt_str("unit"),
        value_qualifier=str(_unrender_scalar(entries["value_qualifier"])),
        value_uncertainty=opt_str("value_uncertainty"),
        uncertainty_invalid=bool(_unrender_scalar(entries["uncertainty_invalid"])),
        needs_review=bool(_unrender_scalar(entries["needs_review"])),
        review_reasons=_unrender_tuple(entries["review_reasons"]),
        group_key=opt_str("group_key"),
        record_no=None if raw_record_no is None else int(str(raw_record_no)),
    )


def _reconstruct_input(snapshot: str) -> tuple[tuple[Reading, ...], dict[str, str]]:
    """`judgment_run.input_snapshot` ⇒ `(读数, field_item_map)`。"""
    chunks = _unwrap_all(snapshot)
    assert chunks[0].split("=", 1)[0] == "batch_id", chunks[0]
    count = int(chunks[1].split("=", 1)[1])
    readings = tuple(_reading_from(chunk) for chunk in chunks[2 : 2 + count])
    map_chunk = chunks[2 + count]
    assert map_chunk.split("=", 1)[0] == "field_item_map", map_chunk
    return readings, _unrender_entries(map_chunk.split("=", 1)[1])


def _reconstruct_context(
    snapshot: str,
) -> tuple[JudgmentPolicy, tuple[DomainSpecItem, ...], str, str | None]:
    """`judgment_run.context_snapshot` ⇒ `(策略, 标准项, spec_digest, spec_version)`。"""
    payload: dict[str, Any] = json.loads(snapshot)
    policy_payload = payload["policy"]
    unit_table = policy_payload["unit_table"]
    policy = JudgmentPolicy(
        minor_band_width_ratio=Decimal(policy_payload["minor_band_width_ratio"]),
        formula_precision=int(policy_payload["formula_precision"]),
        unit_table=None if unit_table is None else {k: Decimal(v) for k, v in unit_table.items()},
        unit_dimensions=policy_payload["unit_dimensions"],
    )
    # 判据本体由 `criterion_type` + `criterion_payload` 喂回 codec 还原 —— 这才是「重建」，
    # 不是把摘要读回来。
    spec_items = tuple(
        DomainSpecItem(
            spec_item_id=entry["spec_item_id"],
            spec_version=entry["spec_version"],
            standard_kind=StandardKind(entry["standard_kind"]),
            item_code=entry["item_code"],
            item_name=entry["item_name"],
            unit=entry["unit"],
            is_ctq=bool(entry["is_ctq"]),
            compare_target=CompareTarget(entry["compare_target"]),
            criterion=decode_criterion(
                CriterionPayload(
                    entry["criterion_type"], entry["criterion_payload"], entry["criterion_digest"]
                )
            ),
        )
        for entry in payload["spec_items"]
    )
    return policy, spec_items, str(payload["spec_digest"]), payload["spec_version"]


def _field_overrides_of(reading: Reading) -> dict[str, Any]:
    """重建出来的 `Reading` ⇒ `_seed` 能吃的字段覆写（落成一个**新**批次）。"""
    return {
        "page_no": reading.page_no,
        "field_name": reading.field_name,
        "raw_text": reading.raw_text,
        "normalized_value": reading.normalized_value,
        "unit": reading.unit,
        "value_qualifier": reading.value_qualifier,
        "value_uncertainty": reading.value_uncertainty,
        "uncertainty_invalid": reading.uncertainty_invalid,
        "needs_review": reading.needs_review,
        "review_reasons": json.dumps(list(reading.review_reasons)),
        "group_key": reading.group_key,
        "record_no": reading.record_no,
    }


def test_a_historical_run_is_rebuilt_from_its_two_snapshots(
    factory: sessionmaker[Session],
) -> None:
    """第四轮返修 ②：**只凭库里那一行 `judgment_run`** 的两列快照，重建这次运行并**复现结论**。

    用哪一种：**完整重跑**（不是退化断言）。理由：两条快照合起来刚好凑齐重跑需要的一切
    —— `input_snapshot` 给出读数与 `field_item_map`，`context_snapshot` 给出策略与标准项
    本体（判据由 `criterion_type` + `criterion_payload` 喂回 codec 还原）。四样齐了就没有
    理由退一步。退化断言（`spec_digest_of(重建) == spec_digest`、`policy_digest(重建) ==
    policy_version`、重新序列化逐字节相同）在下面**一并钉上**，但它们证明的是「内容没被
    改坏」，证明不了「拿这份内容能再跑出同一份结论」—— 后者才是复核方要的「重建」。

    为什么重建后要落进**另一个**批次再跑：同一批次重跑会命中幂等键（§15.3）⇒ `reused=True`
    ⇒ 出参是从库里读回的**原来那几行**，比的就是自己跟自己，什么都证明不了。所以这里把
    重建出来的读数落成另一个批次再跑一次。

    那个批次刻意换一个 **`spec_version` 字符串**（`spec_item` 上有
    `(spec_version, item_code, standard_kind)` 唯一约束，同版本同项插不进第二遍）。这不但
    不是妥协，反而把本用例钉得更死：**身份不同、内容相同 ⇒ 结论必须相同** —— 若结论是靠
    「按版本字符串回库里再读一遍」得来的，这里立刻分叉。

    两条读数刻意一合格一越界（`0.01` 过 `0.05`、`0.09` 不过）⇒ 重建若把标准项或策略弄错
    一位，两列聚合与逐条结论**立刻**分叉，不是「全 PASS 也对得上」那种空断言。
    """
    _seed(
        factory,
        fields=[
            {
                "field_name": "syn-rebuild-a",
                "normalized_value": "0.01",
                "group_key": "syn-rebuild-g",
                "record_no": 1,
            },
            {
                "field_name": "syn-rebuild-b",
                "normalized_value": "0.09",
                "group_key": "syn-rebuild-g",
                "record_no": 1,
            },
        ],
        versions=[{}],
        items=[
            {
                "item_code": "syn_rebuild_lo",
                "criterion": UnilateralUpper(usl=Decimal("0.05"), closed=True),
            },
            {
                "item_code": "syn_rebuild_hi",
                "criterion": UnilateralUpper(usl=Decimal("0.05"), closed=True),
            },
        ],
    )
    field_item_map = {"syn-rebuild-a": "syn_rebuild_lo", "syn-rebuild-b": "syn_rebuild_hi"}

    original = _service(factory).run_batch(batch_id=BATCH, field_item_map=field_item_map)
    assert original.blocked_code is None, original
    assert original.batch is not None and original.batch.quality_status is QualityStatus.FAIL

    runs = _rows(factory, select(JudgmentRun).where(JudgmentRun.batch_id == BATCH))
    assert len(runs) == 1, runs
    row = runs[0]

    # 0) 不变式：快照可回算出摘要（可回算 ⇒ 不可伪造）。这一条由契约侧那条用例钉住，
    #    这里先自证一次，下面的重建才谈得上「拿的是当时那一份」。
    assert sha256(str(row.input_snapshot).encode("utf-8")).hexdigest() == row.input_digest
    assert str(row.context_snapshot), "成功运行的语境快照不得为空"

    # 1) 只凭这两列重建：策略 + 标准项来自 context_snapshot，读数 + 映射来自 input_snapshot。
    policy, spec_items, spec_digest, spec_version = _reconstruct_context(str(row.context_snapshot))
    readings, rebuilt_map = _reconstruct_input(str(row.input_snapshot))

    # 2) 退化断言（一并钉上，但它们不是本条的主体）。
    assert policy_digest(policy) == row.policy_version, (policy, row.policy_version)
    assert spec_digest_of(spec_items) == spec_digest, spec_digest
    assert spec_version == row.spec_version, (spec_version, row.spec_version)
    assert (
        _canonical_context_of(
            policy=policy,
            spec_version=spec_version,
            spec_digest=spec_digest,
            spec_items=spec_items,
        )
        == row.context_snapshot
    ), "重建后重新序列化必须逐字节相同"
    assert rebuilt_map == field_item_map, (rebuilt_map, field_item_map)
    assert [item.field_name for item in readings] == ["syn-rebuild-a", "syn-rebuild-b"]

    # 3) 完整重跑：把重建出来的东西落成**另一个**批次（换一个版本字符串、内容同源），
    #    用重建出来的策略与映射跑一次。
    rebuilt_batch = "syn-batch-rebuilt"
    rebuilt_version = f"{spec_version}-REBUILT"
    # 型号也换一个：版本选择按「型号 + 检测日期」选唯一生效版本，若重建出来的那份标准
    # 仍挂在原型号上，两个版本会**同时生效** ⇒ `SPEC_VERSION_AMBIGUOUS` 整批阻断。型号
    # 是版本选择的**过滤维度**（§4.2），不是判定语境的一部分，所以 `context_snapshot` 里
    # 本来就不该有它 —— 这里换名只是为了让「版本选择」这一步唯一。
    rebuilt_model = "syn-model-rebuilt"
    _seed(
        factory,
        batch_id=rebuilt_batch,
        fields=[dict(_field_overrides_of(item), model_bound_id=rebuilt_model) for item in readings],
        versions=[
            {
                "id": f"syn-ver-{rebuilt_version}",
                "spec_version": rebuilt_version,
                "model_id": rebuilt_model,
            }
        ],
        items=[
            {
                # `id` 是表主键（同一张 `spec_item` 表），必须换一枚；
                # `spec_item_id` **不换** —— 它是判定结论上的稳定身份，下面的逐条比对
                # 就是靠它对齐两次运行的项级结论。
                "id": f"syn-item-rebuilt-{spec.item_code}",
                "item_code": spec.item_code,
                "criterion": spec.criterion,
                "spec_version": rebuilt_version,
                "standard_kind": spec.standard_kind.value,
                "unit": spec.unit,
                "is_ctq": spec.is_ctq,
                "compare_target": spec.compare_target.value,
            }
            for spec in spec_items
        ],
    )
    # token 也要换一串：`judgment_run.id` 就是 `run_id`（主键），与上一个批次共用
    # `syn-run-1` 会撞主键 ⇒ 整段写事务回滚 ⇒ 报成 `AUDIT_WRITE_FAILED`，与本用例要
    # 证明的事无关。
    rebuilt_tokens = iter(f"syn-run-rebuilt-{index}" for index in range(1, 10_000))
    rebuilt = _service(factory, policy=policy, tokens=lambda: next(rebuilt_tokens)).run_batch(
        batch_id=rebuilt_batch, field_item_map=rebuilt_map
    )
    assert rebuilt.blocked_code is None, rebuilt
    assert rebuilt.spec_version == rebuilt_version, rebuilt.spec_version
    assert rebuilt.spec_version != original.spec_version, "两个批次的版本字符串必须不同"

    # 逐条记录：两列 + 原因码 + CTQ 否决 + 逐项结论，全部一致。
    # （`record_key` 不在 domain 的 `RecordJudgment` 上 —— 它挂在内部 `_KeyedRecord`，
    #  所以记录键单独从库里比。）
    def _shape(outcome: JudgmentRunOutcome) -> tuple[Any, ...]:
        return tuple(
            (
                record.quality_status,
                record.workflow_status,
                record.reason_code,
                record.ctq_veto,
                tuple(
                    (judgment.spec_item_id, judgment.status, judgment.reason_code)
                    for judgment in record.judgments
                ),
            )
            for record in outcome.records
        )

    assert _shape(rebuilt) == _shape(original), (_shape(rebuilt), _shape(original))

    def _record_keys(batch_id: str) -> tuple[str, ...]:
        return tuple(
            sorted(
                row.record_key
                for row in _rows(
                    factory, select(JudgmentRecord).where(JudgmentRecord.batch_id == batch_id)
                )
            )
        )

    assert _record_keys(rebuilt_batch) == _record_keys(BATCH), (
        _record_keys(rebuilt_batch),
        _record_keys(BATCH),
    )
    assert rebuilt.batch is not None and original.batch is not None
    assert rebuilt.batch.quality_status == original.batch.quality_status


def test_a_blocked_run_before_the_spec_is_loaded_leaves_the_context_snapshot_empty(
    factory: sessionmaker[Session],
) -> None:
    """阻断发生在**标准项读出来之前** ⇒ `context_snapshot` 如实留空（`""`）。

    `""` 不是「写丢了」，是一个**可判定的事实**：这次运行根本没走到「有标准项可快照」
    那一步。`_finish_blocked` 因此**不许**拿 `spec_version` 或任何摘要去填它 —— 那正好是
    第二轮缺陷 3 要消灭的「身份当内容」，而且更糟：填了摘要会让看的人以为语境可重建，
    实际那一列里一个判据都没有。

    反向守卫在上面那条重建用例里（成功运行的 `context_snapshot` 非空且能 `json.loads`）；
    少了这一条，把本列写成「永远留空」也能全绿。
    """
    outcome = _service(factory).run_batch(batch_id="syn-missing", field_item_map={})

    assert outcome.blocked_code == BLOCK_BATCH_NOT_FOUND, outcome
    rows = _rows(factory, select(JudgmentRun).where(JudgmentRun.batch_id == "syn-missing"))
    assert len(rows) == 1, rows
    assert rows[0].context_snapshot == "", f"未读出标准项就阻断 ⇒ 语境快照必须为空：{rows[0]}"
    assert rows[0].spec_version is None, rows[0]
    # 对照：`input_snapshot` 那列**不**跟着留空 —— 它是「规范化输入文本」，批次不存在时
    # 输入本身就是「空输入」那份文本（`readings=0`），照实落库；`spec_digest=` 后面是
    # 空值，即「标准侧如实留空」。两条快照的「留空」口径不同，别混为一谈。
    assert str(rows[0].input_snapshot).startswith("20:batch_id=syn-missing"), rows[0]
    assert "17:spec_version=None" in str(rows[0].input_snapshot), rows[0]
    assert str(rows[0].input_snapshot).endswith("12:spec_digest="), rows[0]
