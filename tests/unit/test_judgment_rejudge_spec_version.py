"""M4-a3 阶段二（授权范围二）常驻用例 —— **显式标准版本选择**（契约四 §4.8.4 / 契约五 §4.8.5）。

对应范围文档 §7.2 的 B1–B7 与 B9（B8 的"基线捕获"是 CLI 侧契约，落在
`tests/contract/test_judgment_rejudge_cli.py`）。

与阶段一用例的分工：本文件**只**钉"指定版本重判"这一件事 —— 选版本那一步换了函数、
失败怎么报、历史行还在不在、幂等还成不成立。编排的其余部分由 M4-a2 的既有用例覆盖，
本文件不重复断言（**B2 的判据正是"那些用例不改期望仍通过"**）。

一律用**临时 sqlite**（`tmp_path`）+ 可注入的 clock / token_factory：不读真实时间、
不读环境、不起子进程、不碰 `var/inspection.db`。所有数据一律合成（`syn-` 前缀）。
"""

from collections.abc import Iterator, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from src.application.judgment_query_service import JudgmentQueryService
from src.application.judgment_service import (
    BLOCK_SPEC_VERSION_AMBIGUOUS,
    BLOCK_SPEC_VERSION_NOT_FOUND,
    JudgmentService,
)
from src.application.spec_codec import encode_criterion
from src.domain.judgment.types import (
    SPEC_VERSION_AMBIGUOUS,
    JudgmentPolicy,
    UnilateralUpper,
    policy_digest,
)
from src.domain.judgment.versioning import (
    # 别名：本文件里的 `SpecVersion` 是 `judgment_tables` 那张表的 ORM 行（先到先占），
    # domain 的那个必须另起一个名字，否则 B5 的内核段会拿到 ORM 行去构造。
    SpecVersion as DomainSpecVersion,
)
from src.domain.judgment.versioning import (
    SpecVersionStatus,
    select_by_exact_version,
)
from src.infrastructure.db.base import Base
from src.infrastructure.db.extraction_tables import (
    ExtractedField,
    ScanBatch,
    ScanDocument,
    ScanPage,
)
from src.infrastructure.db.judgment_tables import (
    JudgmentRecord,
    JudgmentRun,
    SpecItem,
    SpecVersion,
)

NOW = datetime(2026, 1, 15, 12, 0, 0)
DETECTION_DATE = date(2026, 1, 15)

BATCH = "syn-s2-batch"
MODEL = "syn-s2-model"
OTHER_MODEL = "syn-s2-other-model"

#: 两个版本都挂在**同一个型号**上；`V1` 在检测日期内生效，`V2` 不在 ⇒ 自动选择必得 `V1`。
V1 = "SYN-S2-V1"
V2 = "SYN-S2-V2"
#: 挂在**另一个型号**上的版本（B3：指定它 ⇒ 不属于本批次绑定型号 ⇒ NOT_FOUND）。
OTHER_MODEL_VERSION = "SYN-S2-OTHER"

ITEM = "SYN-S2-ITEM"
FIELD = "syn-s2-field"
UNIT = "mm"

#: N-2：与抽取校验共用同一份单位表，当前同传 `None`（**不得** `or {}`，P1-3）。
POLICY = JudgmentPolicy(
    minor_band_width_ratio=Decimal("0.20"),
    formula_precision=28,
    unit_table=None,
    unit_dimensions=None,
)
MAPPING = {FIELD: ITEM}


# --------------------------------------------------------------------------- #
# 库 / 服务 fixture                                                            #
# --------------------------------------------------------------------------- #


@pytest.fixture
def factory(tmp_path: Any) -> Iterator[sessionmaker[Session]]:
    """一次性 sqlite（`tmp_path` 下）+ session factory；用例结束后释放引擎。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'unit-s2.db'}")
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False, future=True)
    finally:
        engine.dispose()


def _token_factory() -> Any:
    """每次调用给一枚新序列 ⇒ 非复用时两次运行的 `run_id` **必定不同**（B8/B9 要靠它）。"""
    counter = iter(f"syn-s2-run-{index}" for index in range(1, 10_000))
    return lambda: next(counter)


def _service(factory: sessionmaker[Session]) -> JudgmentService:
    return JudgmentService(
        session_factory=factory,
        policy=POLICY,
        clock=lambda: NOW,
        token_factory=_token_factory(),
    )


# --------------------------------------------------------------------------- #
# 落库助手                                                                      #
# --------------------------------------------------------------------------- #


def _seed(
    factory: sessionmaker[Session],
    *,
    batch_id: str = BATCH,
    detection_date: date | None = DETECTION_DATE,
    versions: Sequence[dict[str, Any]] | None = None,
    items: Sequence[dict[str, Any]] | None = None,
) -> None:
    """一个合成批次：一份文档 / 一页 / 一条读数 + 传入的标准版本与标准项。"""
    page_id = f"{batch_id}-page-1"
    encoded = encode_criterion(UnilateralUpper(usl=Decimal("0.05"), closed=True))
    with factory() as session:
        session.add(
            ScanBatch(
                id=batch_id,
                source="upload",
                uploaded_by="syn-tester",
                file_name="syn-s2.png",
                file_digest=f"syn-s2-digest-{batch_id}",
                ingest_identity=f"syn-s2-identity-{batch_id}",
                digest_protocol="page-bundle-v1",
                byte_size=64,
                page_count=1,
                status="done",
                attempt_count=1,
                failed_stage=None,
                failure_reason=None,
                detection_date=detection_date,
                detection_date_source=None if detection_date is None else "manual",
                trace_id=f"syn-s2-trace-{batch_id}",
                attempt_token=f"syn-s2-token-{batch_id}",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            ScanDocument(
                id=f"{batch_id}-doc-0",
                batch_id=batch_id,
                slot_no=0,
                file_name="syn-s2.png",
                storage_prefix=f"{batch_id}/doc-0",
                mime="image/png",
                extension="png",
                byte_size=64,
                page_count=1,
                digest=f"syn-s2-doc-{batch_id}",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            ScanPage(
                id=page_id,
                document_id=f"{batch_id}-doc-0",
                page_no=1,
                orig_path=f"{batch_id}/doc-0/orig/page-1.png",
                page_digest=f"syn-s2-page-{batch_id}",
                byte_size=64,
                width=800,
                height=600,
                layout_type="table",
                transform_ref="identity",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.add(
            ExtractedField(
                id=f"{batch_id}-field-0",
                page_id=page_id,
                field_name=FIELD,
                raw_text="0.09",
                normalized_value="0.09",
                unit=UNIT,
                value_qualifier="none",
                value_uncertainty=None,
                uncertainty_invalid=False,
                confidence=0.95,
                provider="syn-provider",
                provider_version="syn-1",
                source="table_cell",
                group_key=None,
                record_no=None,
                needs_review=False,
                review_reasons="[]",
                anomalies="[]",
                suggestions="[]",
                model_bound_id=MODEL,
                model_state="bound",
                model_binding_basis="exact",
                model_template_applied=False,
                model_evidence=None,
                model_guard=None,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        for version in versions if versions is not None else ():
            session.add(SpecVersion(**version))
        for item in items if items is not None else ():
            session.add(
                SpecItem(
                    id=str(item["id"]),
                    spec_item_id=str(item["spec_item_id"]),
                    spec_version=str(item["spec_version"]),
                    standard_kind="customer",
                    item_code=str(item["item_code"]),
                    item_name=f"SYNTHETIC {item['item_code']}",
                    unit=UNIT,
                    is_ctq=False,
                    compare_target="measured",
                    criterion_type=encoded.criterion_type,
                    criterion_payload=encoded.payload,
                    criterion_digest=encoded.digest,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
        session.commit()


def _version_row(
    *,
    row_id: str,
    spec_version: str,
    model_id: str = MODEL,
    effective_from: date = date(2026, 1, 1),
    effective_to: date | None = date(2026, 6, 1),
    status: str = "effective",
) -> dict[str, Any]:
    """一条 `SpecVersion` 行的入参。缺省区间覆盖 `DETECTION_DATE` ⇒ 自动选择会命中它。"""
    return {
        "id": row_id,
        "spec_version": spec_version,
        "model_id": model_id,
        "version_no": "V1",
        "status": status,
        "effective_from": effective_from,
        "effective_to": effective_to,
        "published_by": "syn-tester",
        "created_at": NOW,
        "updated_at": NOW,
    }


def _item_row(*, row_id: str, spec_version: str, item_code: str = ITEM) -> dict[str, Any]:
    return {
        "id": row_id,
        "spec_item_id": f"{row_id}-spec-item",
        "spec_version": spec_version,
        "item_code": item_code,
    }


#: V1 在检测日期内生效；V2 的生效区间在检测日期**之后** ⇒ 自动选择不会命中它，
#: 而显式指定可以（这正是"指定版本重判"要覆盖的场景）。
VERSIONS = (
    _version_row(row_id="syn-s2-ver-v1", spec_version=V1),
    _version_row(
        row_id="syn-s2-ver-v2",
        spec_version=V2,
        effective_from=date(2026, 6, 1),
        effective_to=None,
    ),
)
ITEMS = (
    _item_row(row_id="syn-s2-item-v1", spec_version=V1),
    _item_row(row_id="syn-s2-item-v2", spec_version=V2),
)


def _record_count(factory: sessionmaker[Session]) -> int:
    with factory() as session:
        return int(session.scalar(select(func.count()).select_from(JudgmentRecord)) or 0)


def _run_rows(factory: sessionmaker[Session]) -> tuple[JudgmentRun, ...]:
    with factory() as session:
        return tuple(session.scalars(select(JudgmentRun).order_by(JudgmentRun.id)).all())


# --------------------------------------------------------------------------- #
# B1 / B2：指定版本命中；缺省仍是自动选择                                        #
# --------------------------------------------------------------------------- #


def test_b1_explicit_version_is_used(factory: sessionmaker[Session]) -> None:
    """B1：`run_batch(spec_version=V2)` ⇒ 用 V2 判定。"""
    _seed(factory, versions=VERSIONS, items=ITEMS)
    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map=MAPPING, spec_version=V2)
    assert outcome.blocked_code is None, outcome.reason
    assert outcome.spec_version == V2


def test_b2_default_selection_unchanged(factory: sessionmaker[Session]) -> None:
    """B2：缺省不传 ⇒ **既有行为兼容**（按型号 + 检测日期选，这里必得 V1）。

    判据是"兼容"不是"逐字节不变"：断言的是**版本选择的结果**与 M4-a2 一致，
    而不是断言服务内部一步不差。
    """
    _seed(factory, versions=VERSIONS, items=ITEMS)
    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map=MAPPING)
    assert outcome.blocked_code is None, outcome.reason
    assert outcome.spec_version == V1


# --------------------------------------------------------------------------- #
# B3 / B4 / B5：三种"指定不到"的阻断，且**零写入**                               #
# --------------------------------------------------------------------------- #


def test_b3_version_of_another_model_is_not_found(factory: sessionmaker[Session]) -> None:
    """B3：指定**不属于本批次绑定型号**的版本 ⇒ 阻断（候选集按 `model_id` 全量加载）。"""
    _seed(
        factory,
        versions=(
            *VERSIONS,
            _version_row(
                row_id="syn-s2-ver-other", spec_version=OTHER_MODEL_VERSION, model_id=OTHER_MODEL
            ),
        ),
        items=ITEMS,
    )
    outcome = _service(factory).run_batch(
        batch_id=BATCH, field_item_map=MAPPING, spec_version=OTHER_MODEL_VERSION
    )
    assert outcome.blocked_code == BLOCK_SPEC_VERSION_NOT_FOUND
    assert outcome.spec_version is None
    # 结论表零写入（审计行照写是既有口径，不在本用例断言范围内）。
    assert _record_count(factory) == 0


def test_b4_missing_version_is_not_found(factory: sessionmaker[Session]) -> None:
    """B4：指定一个压根不存在的版本 ⇒ 阻断。"""
    _seed(factory, versions=VERSIONS, items=ITEMS)
    outcome = _service(factory).run_batch(
        batch_id=BATCH, field_item_map=MAPPING, spec_version="SYN-S2-NOPE"
    )
    assert outcome.blocked_code == BLOCK_SPEC_VERSION_NOT_FOUND
    assert _record_count(factory) == 0


def test_b5_duplicate_rows_impossible_and_branch_still_holds(
    factory: sessionmaker[Session],
) -> None:
    """B5：同一 `spec_version` 两条 ⇒ `SPEC_VERSION_AMBIGUOUS`。

    **实测推翻了 B5 的前提（如实登记，不粉饰）**：`spec_version.spec_version` 在库上
    **有唯一约束** ⇒ "库里两条同版本"这件事**插不进去** ⇒ 服务侧那条 `AMBIGUOUS`
    分支在真实库上**不可达**。范围文档 §7.2 的 B5 判据因此写不到服务层。

    于是拆成两半，各测一件**能**测的事：

    * **库层**：重复插入必然失败 —— 这条不变量正是"不可达"的根据，必须钉住，
      否则哪天约束被去掉就没人知道；
    * **内核**：`select_by_exact_version` 收到重复输入**仍然**报 `AMBIGUOUS`
      —— 防御性分支本身是对的：万一约束被移除或数据被手工改坏，它得站得住。
    """
    with pytest.raises(IntegrityError):
        _seed(
            factory,
            versions=(*VERSIONS, _version_row(row_id="syn-s2-ver-dup", spec_version=V1)),
            items=ITEMS,
        )

    duplicate = (
        DomainSpecVersion(
            spec_version=V1,
            model_id=MODEL,
            version_no="V1",
            status=SpecVersionStatus.EFFECTIVE,
            effective_from=date(2026, 1, 1),
            effective_to=None,
            published_by="syn-tester",
        ),
        DomainSpecVersion(
            spec_version=V1,
            model_id=MODEL,
            version_no="V1",
            status=SpecVersionStatus.EFFECTIVE,
            effective_from=date(2026, 2, 1),
            effective_to=None,
            published_by="syn-tester",
        ),
    )
    selection = select_by_exact_version(duplicate, spec_version=V1)
    assert selection.version is None
    assert selection.reason_code == SPEC_VERSION_AMBIGUOUS
    assert BLOCK_SPEC_VERSION_AMBIGUOUS == "SPEC_VERSION_AMBIGUOUS"


# --------------------------------------------------------------------------- #
# B7：N-5 不放宽                                                                #
# --------------------------------------------------------------------------- #


def test_b7_missing_detection_date_still_blocks(factory: sessionmaker[Session]) -> None:
    """B7：`detection_date` 缺失 + 显式指定版本 ⇒ **仍阻断**。

    这不是本轮新加的分支：`_load_batch` 在**读事务**里就因缺检测日期整批阻断，
    **早于**版本选择那一步 ⇒ 指定版本根本走不到。本用例把这条钉住，防止以后有人
    为了"让指定版本能用"而把检测日期检查挪后。
    """
    _seed(factory, detection_date=None, versions=VERSIONS, items=ITEMS)
    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map=MAPPING, spec_version=V2)
    assert outcome.blocked_code is not None
    assert outcome.spec_version is None
    assert _record_count(factory) == 0


# --------------------------------------------------------------------------- #
# B6：跨版本重判 ⇒ 历史行仍在，且 `is_current` 恰好一条                          #
# --------------------------------------------------------------------------- #


def test_b6_history_rows_survive_and_one_current(factory: sessionmaker[Session]) -> None:
    """B6：跨版本重判 ⇒ 旧运行**可读回**、`is_current=True` **恰好一条**。

    "恰好一条"是**服务事务的维护目标**，库上**没有唯一约束**（F6）—— 断言它只能证明
    写侧这次做到了，不能证明数据库会替我们保证。措辞不升级为约束。
    """
    _seed(factory, versions=VERSIONS, items=ITEMS)
    service = _service(factory)

    first = service.run_batch(batch_id=BATCH, field_item_map=MAPPING)
    assert first.blocked_code is None, first.reason
    second = service.run_batch(batch_id=BATCH, field_item_map=MAPPING, spec_version=V2)
    assert second.blocked_code is None, second.reason
    assert second.spec_version == V2
    # 换的是第 3 列（`spec_version`）⇒ 幂等键不命中 ⇒ 新行并存、不是复用。
    assert second.reused is False
    assert second.run_id != first.run_id

    runs = _run_rows(factory)
    assert len(runs) == 2
    assert sum(1 for run in runs if run.is_current) == 1

    query = JudgmentQueryService(factory)
    # 旧运行**可读回**（历史保留，ADR 0004 §4.3）：不是被覆盖，也不是被删。
    assert query.get_run(batch_id=BATCH, run_id=first.run_id) is not None
    assert query.get_run(batch_id=BATCH, run_id=second.run_id) is not None


# --------------------------------------------------------------------------- #
# B9：输入全同 ⇒ 命中幂等                                                       #
# --------------------------------------------------------------------------- #


def test_b9_identical_input_is_reused(factory: sessionmaker[Session]) -> None:
    """B9：六类输入全同再跑一次 ⇒ 命中幂等、不出新 run。

    三条必须齐全（§4.4）：`reused=True` + 实际生效的 `run_id`（= 上次那次）
    + "未产生新结果"这件事本身（那句话由 CLI 打印，本用例钉前两条与"没有新行"）。
    """
    _seed(factory, versions=VERSIONS, items=ITEMS)
    service = _service(factory)

    first = service.run_batch(batch_id=BATCH, field_item_map=MAPPING, spec_version=V2)
    assert first.blocked_code is None, first.reason
    count_after_first = _record_count(factory)

    second = service.run_batch(batch_id=BATCH, field_item_map=MAPPING, spec_version=V2)
    assert second.blocked_code is None, second.reason
    assert second.reused is True
    # `run_id` 是"本次生效的那次运行"，不是"本次调用" ⇒ 复用时指回上次那次。
    assert second.run_id == first.run_id
    assert second.spec_version == V2
    # 一行都没新增。
    assert _record_count(factory) == count_after_first
    assert len(_run_rows(factory)) == 1
    assert second.policy_version == policy_digest(POLICY)
