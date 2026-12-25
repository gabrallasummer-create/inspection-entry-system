"""M4-a2 判定接入层**首轮返修**的常驻用例：P1-1 / P1-2 / P1-3 / P1-4 / P2。

写作顺序是硬约束：**本文件先于修复落笔**，五条缺陷各自在这里先有一条（或一组）必然红的
断言，红完再改 `src/application/judgment_service.py`。本文件的用例因此不是「描述实现」，
而是「描述该成立的事实」。

五条缺陷各是什么（与复核方口径一致）：

* **P1-1** `formula_environment` 把带限定符（`>1`）/ 带不确定度（`1±2`）的读数当成
  精确标量供给公式；同一 `item_code` 被两条不同读数映射时**静默取第一条**。
  ⇒ 三条新判据：非 `Qualifier.NONE` 不供给、有不确定度不供给、同码多读数（歧义）不供给。
* **P1-2** `record_key_of` 的**优先分支不含页身份** ⇒ 第 1 页与第 2 页的「组 g / 记录 1」
  塌缩成同一个 key；而**回落分支反而有**页身份。⇒ 两个分支都必须含 `page_no`。
* **P1-3** 幂等身份只比「记录条数」不比「输入」⇒ 改了读数重跑仍报 `reused=True`，
  库里留着旧结论。⇒ 幂等身份必须绑定 `input_digest`（输入摘要）。
* **P1-4** `_persist` 把所有 `SQLAlchemyError` 吞成 `return True`（=「已复用」）⇒
  落库失败被报告成成功。⇒ 只有「确认是幂等唯一键冲突 + 回滚后读回一致」才算复用，
  其余一律 `BLOCK_PERSIST_FAILED`。
* **P2** `SpecCodecError` 从标准读取 / 解码边界逃逸，没变成承诺的 `SPEC_MISSING` 阻断。

约定（与 `tests/unit/test_judgment_*.py` 同系列一致）：一律合成命名（`syn-` 前缀）、
一律临时 sqlite（`tmp_path`）、时钟与 token 全注入、不读真实时间与环境。
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from src.application import judgment_service
from src.application.judgment_service import (
    BLOCK_PERSIST_FAILED,
    BLOCK_SPEC_MISSING,
    JudgmentRunOutcome,
    JudgmentService,
    Reading,
    formula_environment,
    input_digest_of,
    record_key_of,
)
from src.application.spec_codec import encode_criterion
from src.domain.judgment.types import (
    JudgmentPolicy,
    QualityStatus,
    UnilateralUpper,
    policy_digest,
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
    SpecItem,
    SpecVersion,
)

NOW = datetime(2026, 1, 15, 12, 0, 0)
DETECTION_DATE = date(2026, 1, 15)

BATCH = "syn-batch-r1"
MODEL = "syn-model-r1"
SPEC_VERSION = "SYN-SPEC-R1"
ITEM_CODE = "SYN-ITEM-R1"
FIELD = "syn-field-r1"
UNIT = "mm"

#: N-2：与抽取校验共用同一份单位表，当前同传 `None`（**不得** `or {}`，P1-3）。
POLICY = JudgmentPolicy(
    minor_band_width_ratio=Decimal("0.20"),
    formula_precision=28,
    unit_table=None,
    unit_dimensions=None,
)

#: 标准判据：`UnilateralUpper(usl=0.05)` ⇒ 0.01 判 PASS、0.09 判 FAIL（P1-3 用）。
USL = Decimal("0.05")

#: P1-3 的服务级用例依赖 `judgment_record.input_digest` 列与扩到五列的唯一键；
#: 该列由另一路 worker 建。列没落地时该用例**跳过**而不是改写成「必然绿」的断言。
_INPUT_DIGEST_COLUMN_READY = hasattr(JudgmentRecord, "input_digest")


# --------------------------------------------------------------------------- #
# 读数 / 摘要的构造                                                             #
# --------------------------------------------------------------------------- #


def reading(
    *,
    page_no: int = 1,
    field_name: str = FIELD,
    raw_text: str = "1",
    normalized_value: str | None = "1",
    unit: str | None = None,
    value_qualifier: str = "none",
    value_uncertainty: str | None = None,
    uncertainty_invalid: bool = False,
    needs_review: bool = False,
    review_reasons: tuple[str, ...] = (),
    group_key: str | None = None,
    record_no: int | None = None,
) -> Reading:
    """一条合成读数（`Reading` 是 NamedTuple，一律关键字传参）。"""
    return Reading(
        page_no=page_no,
        field_name=field_name,
        raw_text=raw_text,
        normalized_value=normalized_value,
        unit=unit,
        value_qualifier=value_qualifier,
        value_uncertainty=value_uncertainty,
        uncertainty_invalid=uncertainty_invalid,
        needs_review=needs_review,
        review_reasons=review_reasons,
        group_key=group_key,
        record_no=record_no,
    )


def digest_of(
    readings: Sequence[Reading],
    field_item_map: Mapping[str, str],
    *,
    batch_id: str = BATCH,
    spec_version: str = SPEC_VERSION,
    policy_version: str = "syn-policy-1",
) -> str:
    return input_digest_of(
        batch_id=batch_id,
        readings=readings,
        field_item_map=field_item_map,
        spec_version=spec_version,
        policy_version=policy_version,
    )


# --------------------------------------------------------------------------- #
# P1-1 FORMULA 供给：限定符 / 不确定度 / 同码歧义                                #
# --------------------------------------------------------------------------- #


def test_p1_1_a_qualified_value_is_not_supplied() -> None:
    """`>1` 不是精确标量 1：供给它等于让公式拿一个「下界」当值算。

    接入层**不做区间公式计算**，只做「可信 / 不可信」；不可信 ⇒ 不供给 ⇒ 内核报
    `FORMULA_UNKNOWN_VARIABLE` ⇒ `NOT_JUDGED`。
    """
    got = formula_environment(
        (reading(field_name="syn-a", raw_text=">1", normalized_value="1", value_qualifier=">"),),
        declared=("x",),
        field_item_map={"syn-a": "x"},
    )

    assert dict(got) == {}, f"限定符 '>' 的读数被当精确值供给：{dict(got)}"


def test_p1_1_b_a_value_carrying_an_uncertainty_is_not_supplied() -> None:
    """`1±2` 不是精确标量 1。既有判据只管 `uncertainty_invalid=True`（写了但用不了），
    这里补的是「不确定度**写了且有效**」—— 有不确定度就不是精确标量。"""
    got = formula_environment(
        (reading(field_name="syn-a", normalized_value="1", value_uncertainty="2"),),
        declared=("x",),
        field_item_map={"syn-a": "x"},
    )

    assert dict(got) == {}, f"带不确定度的读数被当精确值供给：{dict(got)}"


def test_p1_1_c_two_readings_mapped_to_one_variable_drop_the_variable() -> None:
    """同一 `item_code` 被两条**不同**读数映射 ⇒ 歧义 ⇒ 整条不供给：
    不取第一条、不取最后一条、不抛异常。取第一条等于替数据决定「这份是对的」."""
    got = formula_environment(
        (
            reading(field_name="syn-a", normalized_value="1"),
            reading(field_name="syn-b", normalized_value="99"),
        ),
        declared=("x",),
        field_item_map={"syn-a": "x", "syn-b": "x"},
    )

    assert dict(got) == {}, f"歧义变量被静默取值供给：{dict(got)}"


def test_p1_1_guard_an_exact_value_is_still_supplied() -> None:
    """反向守卫：精确值（`none` + 无不确定度 + 单条）**必须**照旧供给 ——
    防止上面三条判据被写成「一律不供给」。"""
    got = formula_environment(
        (reading(field_name="syn-a", raw_text="2.500", normalized_value="2.500"),),
        declared=("x",),
        field_item_map={"syn-a": "x"},
    )

    assert dict(got) == {"x": Decimal("2.500")}


def test_p1_1_d_an_unparsable_qualifier_is_never_supplied() -> None:
    """`value_qualifier` **解析不出来** ⇒ 与 `>` 同判：不供给，且不抛异常。

    这一条钉住 `_carries_qualifier` 的 `except ValueError: return True` 分支（M9 存活
    变异体的落点）。该列恒由抽取侧写入，读不出值意味着这行数据已经损坏；把它当
    `Qualifier.NONE` 供给公式，等于替损坏的数据编一个「它是精确标量」的结论 ——
    §14 明令禁止的静默猜测。合法的 `none` / `<` / `<=` / `>` / `>=` 之外的串（这里用
    `maybe`）必须走 fail-closed：变量不进环境 ⇒ 内核报 `FORMULA_UNKNOWN_VARIABLE`
    ⇒ `NOT_JUDGED`，而不是拿数算出一个结论。
    """
    got = formula_environment(
        (
            reading(
                field_name="syn-a",
                raw_text="1",
                normalized_value="1",
                value_qualifier="maybe",
            ),
        ),
        declared=("x",),
        field_item_map={"syn-a": "x"},
    )

    assert dict(got) == {}, f"无法解析的限定符被当 NONE 供给：{dict(got)}"


def test_p1_1_e_one_trusted_and_one_untrusted_reading_for_one_variable_is_not_supplied() -> None:
    """第二轮缺陷 5：歧义计数必须发生在**过滤之前**。

    现状（缺陷）：先按六条判据过滤，再数「剩几条可信的」。于是「一条带 `<` + 一条干净」
    只剩一条可信 ⇒ 被当成无歧义 ⇒ **供给**了那条干净的（实测
    `{'x': Decimal('0.05')}`，内核据此算出 `status=PASS / measured=0.10`）。
    但这两条读数**确实**是同一个 `item_code` 的两份不同说法 —— 「一可信一不可信」
    与「两条都可信」同样是歧义，取可信的那条等于替数据决定「这份是对的」，正是
    本仓红线「不得静默猜测」的破口。

    **语义外溢（必须写明）**：修法后「同 `item_code` 两条、一条 `needs_review=True`、
    一条干净」也会变成**不供给**（现状会供给那条干净的）。这是同一条红线的正确延伸 ——
    「低置信未确认」本身就是「这份可能不对」，有它在就说明这个变量有第二份说法。
    """
    got = formula_environment(
        (
            reading(
                field_name="syn-a",
                raw_text="<0.05",
                normalized_value="0.05",
                value_qualifier="<",
            ),
            reading(field_name="syn-b", raw_text="0.05", normalized_value="0.05"),
        ),
        declared=("x",),
        field_item_map={"syn-a": "x", "syn-b": "x"},
    )

    assert dict(got) == {}, f"一可信一不可信被当成无歧义供给：{dict(got)}"


def test_p1_1_f_one_reviewed_and_one_clean_reading_for_one_variable_is_not_supplied() -> None:
    """上一条点名的语义外溢：`needs_review=True` 那条也是「第二份说法」⇒ 整条不供给。"""
    got = formula_environment(
        (
            reading(field_name="syn-a", normalized_value="0.05", needs_review=True),
            reading(field_name="syn-b", normalized_value="0.05"),
        ),
        declared=("x",),
        field_item_map={"syn-a": "x", "syn-b": "x"},
    )

    assert dict(got) == {}, f"带 needs_review 的第二份说法被忽略：{dict(got)}"


# --------------------------------------------------------------------------- #
# 第二轮缺陷 4-B：记录归属无从判定 ⇒ 阻断，不得静默丢弃第二条                    #
# --------------------------------------------------------------------------- #


def test_unresolved_record_ownership_blocks_instead_of_silently_dropping_the_second_reading(
    factory: sessionmaker[Session],
) -> None:
    """4-B：一页、归属四列全 `None` ⇒ 回落成「一页一条记录」⇒ 同页两条读数同码
    ⇒ `_plan_items` 的 `setdefault` 取第一条、第二条**无声丢弃**。

    实测（缺陷）：`field_1=0.01` / `field_3=0.09` 都映射到 `L`（标准 `usl=0.05`）
    ⇒ 只判了 0.01，越界的 0.09 **从未进入判定**，批次结论却是 `pass`。
    把「漏判」显示成「合格」，正是文件头「不静默降级 / 不猜」禁止的那一类。

    修法：这种情形翻成稳定码 `RECORD_OWNERSHIP_UNRESOLVED`（`detail` 四要素）。
    **与 4-A 的边界**：4-A（归属四列恒为 None ⇒ 100% 回落）是已披露但未填补的数据缺口，
    保持披露不动；本码只在「回落分支形成的组 + 同组内同码 ≥2 条」时触发，
    四列一旦填上就自动不触发。
    """
    _single_item_batch(
        factory,
        fields=[
            {"field_name": "syn-f1", "normalized_value": "0.01"},
            {"field_name": "syn-f3", "normalized_value": "0.09"},
        ],
        item_code="L",
    )

    outcome = _service(factory).run_batch(
        batch_id=BATCH, field_item_map={"syn-f1": "L", "syn-f3": "L"}
    )

    assert outcome.blocked_code == "RECORD_OWNERSHIP_UNRESOLVED", (
        f"同码第二条被静默丢弃、批次报成了合格："
        f"blocked_code={outcome.blocked_code!r} "
        f"quality={outcome.batch.quality_status if outcome.batch else None}"
    )
    assert outcome.records == ()
    assert outcome.batch is None
    detail = outcome.blocked_detail or ""
    assert "page_no=1" in detail, detail
    assert "item_code=L" in detail, detail
    assert "syn-f1" in detail and "syn-f3" in detail, detail
    # 稳定码必须能从模块导出（稳定契约的一部分），不 echo 异常文本。
    assert "BLOCK_RECORD_OWNERSHIP_UNRESOLVED" in judgment_service.__all__


def test_resolved_ownership_never_raises_the_unresolved_block(
    factory: sessionmaker[Session],
) -> None:
    """反向守卫：归属四列**填了** ⇒ 优先分支 ⇒ **不**触发 4-B 的阻断
    （四列填上后该码自动失效，这是与 4-A 口径的衔接点）。

    本守卫**只**钉「新码不误触发」这一件事：**不**在这里断言批次结论。归属已定时
    同码两条仍沿用既有的「取第一条」口径 —— 那是 4-A 之外、本条修法明确不碰的范围
    （见 `_plan_items` 的 docstring）；把它也改成阻断会越界，且会让四列一旦填上就
    整批跑不动。
    """
    _single_item_batch(
        factory,
        fields=[
            {
                "field_name": "syn-f1",
                "normalized_value": "0.01",
                "group_key": "syn-group",
                "record_no": 1,
            },
            {
                "field_name": "syn-f3",
                "normalized_value": "0.09",
                "group_key": "syn-group",
                "record_no": 1,
            },
        ],
        item_code="L",
    )

    outcome = _service(factory).run_batch(
        batch_id=BATCH, field_item_map={"syn-f1": "L", "syn-f3": "L"}
    )

    assert outcome.blocked_code is None, "归属已定时 4-B 的新码不得触发"
    assert outcome.batch is not None


# --------------------------------------------------------------------------- #
# P1-2 记录分组：两个分支都必须含页身份                                          #
# --------------------------------------------------------------------------- #


def test_p1_2_the_same_group_and_record_on_two_pages_are_two_records() -> None:
    """第 1 页与第 2 页的「组 g1 / 记录 1」是**两条**记录，不得塌缩成一个 key。

    现状（缺陷）：优先分支返回 `g:g1|r:1`（无页身份），回落分支反而返回 `p:1`（有）。
    判重键 `(page_no, group_key, record_no, field_name)` 含页 ⇒ 跨页不会被判重；
    `_plan_items` 又取第一条 ⇒ 一条完整的漏判路径。
    """
    first = record_key_of(group_key="g1", record_no=1, page_no=1)
    second = record_key_of(group_key="g1", record_no=1, page_no=2)

    assert first != second, f"跨页塌缩成同一个 key：{first!r}"
    assert first == "p:1|g:g1|r:1"
    assert second == "p:2|g:g1|r:1"


def test_p1_2_the_fallback_branch_still_carries_the_page_identity() -> None:
    """回落分支的页身份是本来就有的，修优先分支时不得把它改掉。"""
    assert record_key_of(group_key=None, record_no=None, page_no=7) == "p:7"
    assert record_key_of(group_key="g1", record_no=None, page_no=7) == "p:7"
    assert record_key_of(group_key=None, record_no=3, page_no=7) == "p:7"


# --------------------------------------------------------------------------- #
# P1-3 幂等身份必须绑定输入摘要                                                  #
# --------------------------------------------------------------------------- #


def test_p1_3_the_digest_is_stable_for_the_same_input() -> None:
    readings = (
        reading(page_no=1, field_name="syn-b", normalized_value="2"),
        reading(page_no=1, field_name="syn-a", normalized_value="1"),
    )
    mapping = {"syn-a": "x", "syn-b": "y"}

    assert digest_of(readings, mapping) == digest_of(readings, mapping)


def test_p1_3_the_digest_ignores_the_order_of_the_readings_and_the_mapping() -> None:
    """口径必须与字典序无关：读数按 `(page_no, field_name)` 排序、映射按键排序后才入串。"""
    first = digest_of(
        (reading(field_name="syn-b", normalized_value="2"), reading(field_name="syn-a")),
        {"syn-a": "x", "syn-b": "y"},
    )
    second = digest_of(
        (reading(field_name="syn-a"), reading(field_name="syn-b", normalized_value="2")),
        {"syn-b": "y", "syn-a": "x"},
    )

    assert first == second


def test_p1_3_the_digest_changes_when_a_reading_value_changes() -> None:
    """这条是 P1-3 的核心：改了读数 ⇒ 摘要必须变 ⇒ 幂等身份不再命中 ⇒ 不复用。"""
    before = digest_of((reading(field_name="syn-a", normalized_value="0.01"),), {"syn-a": "x"})
    after = digest_of((reading(field_name="syn-a", normalized_value="0.09"),), {"syn-a": "x"})

    assert before != after


def test_p1_3_the_digest_covers_every_input_dimension() -> None:
    """限定符 / 不确定度 / 证据 / 分组 / 映射 / 版本 —— 任一变了摘要都要变，
    漏一维就有一条「改了输入仍被判复用」的漏判路径。"""
    base = (reading(field_name="syn-a", normalized_value="1"),)
    mapping = {"syn-a": "x"}

    variants = (
        digest_of(
            (reading(field_name="syn-a", normalized_value="1", value_qualifier=">"),), mapping
        ),
        digest_of(
            (reading(field_name="syn-a", normalized_value="1", value_uncertainty="2"),), mapping
        ),
        digest_of((reading(field_name="syn-a", normalized_value="1", needs_review=True),), mapping),
        digest_of(
            (reading(field_name="syn-a", normalized_value="1", review_reasons=("syn-r",)),), mapping
        ),
        digest_of((reading(field_name="syn-a", normalized_value="1", group_key="g1"),), mapping),
        digest_of((reading(field_name="syn-a", normalized_value="1", record_no=2),), mapping),
        digest_of((reading(page_no=2, field_name="syn-a", normalized_value="1"),), mapping),
        digest_of(base, {"syn-a": "y"}),
        digest_of(base, mapping, spec_version="SYN-SPEC-R2"),
        digest_of(base, mapping, policy_version="syn-policy-2"),
        digest_of(base, mapping, batch_id="syn-batch-r2"),
    )

    base_digest = digest_of(base, mapping)
    assert base_digest not in variants, "有输入维度没进摘要 ⇒ 改了输入仍会被判复用"
    assert len(set(variants)) == len(variants), "不同改动落到同一个摘要 ⇒ 摘要不可分辨"


# --------------------------------------------------------------------------- #
# 库 / 服务 fixture                                                             #
# --------------------------------------------------------------------------- #


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    """一次性 sqlite（`tmp_path` 下）+ session factory；用例结束后释放引擎。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'unit-judgment-r1.db'}")
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False, future=True)
    finally:
        engine.dispose()


def _field_values(page_id: str, field_id: str, spec: Mapping[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {
        "id": field_id,
        "page_id": page_id,
        "field_name": FIELD,
        "raw_text": "0.01",
        "normalized_value": "0.01",
        "unit": UNIT,
        "value_qualifier": "none",
        "value_uncertainty": None,
        "uncertainty_invalid": False,
        "confidence": 0.95,
        "bbox_clipped": False,
        "provider_bbox_space": "ORIG",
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
    values.update({key: value for key, value in spec.items() if key not in {"page_no"}})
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
    """一个合成批次：一份文档、若干页、若干读数 + 标准版本 / 标准项。"""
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
    item_code = str(spec.get("item_code", ITEM_CODE))
    criterion = spec.get("criterion") or UnilateralUpper(usl=USL, closed=True)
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
    fields: Sequence[Mapping[str, Any]] = (),
    **item_spec: Any,
) -> None:
    _seed(factory, fields=fields, versions=[{}], items=[item_spec])


def _token_factory() -> Any:
    """每次调用给一枚新序列：`run_id` 由服务端产出（§15.3），逐次递增以便断言。"""
    counter = iter(f"syn-run-r1-{index}" for index in range(1, 10_000))
    return lambda: next(counter)


def _service(
    factory: sessionmaker[Session],
    *,
    clock: Any = None,
    tokens: Any = None,
) -> JudgmentService:
    return JudgmentService(
        session_factory=factory,
        policy=POLICY,
        clock=clock or (lambda: NOW),
        token_factory=tokens or _token_factory(),
    )


def _record_keys(factory: sessionmaker[Session], batch_id: str = BATCH) -> tuple[str, ...]:
    with factory() as session:
        rows = tuple(
            session.scalars(select(JudgmentRecord).where(JudgmentRecord.batch_id == batch_id)).all()
        )
    return tuple(row.record_key for row in rows)


def _count(factory: sessionmaker[Session], batch_id: str = BATCH) -> int:
    with factory() as session:
        return int(
            session.scalar(
                select(func.count())
                .select_from(JudgmentRecord)
                .where(JudgmentRecord.batch_id == batch_id)
            )
            or 0
        )


# --------------------------------------------------------------------------- #
# P1-3（服务级）：改了读数重跑 ⇒ 不得复用、库里必须是新结论                       #
# --------------------------------------------------------------------------- #


@pytest.mark.skipif(
    not _INPUT_DIGEST_COLUMN_READY,
    reason="待 `judgment_record.input_digest` 列 + 五列唯一键落地（另一路 worker 在建）",
)
def test_p1_3_a_changed_reading_is_never_reused(factory: sessionmaker[Session]) -> None:
    """现状（缺陷）：只比记录条数 ⇒ 改了读数重跑，`reused=True`、库里仍是旧 PASS。

    先跑 0.01（PASS），再把读数改成 0.09（FAIL）重跑：必须**不复用**，
    且库里读回的结论必须是 FAIL，而不是沿用第一次的 PASS。
    """
    _single_item_batch(factory, fields=[{"normalized_value": "0.01"}])
    service = _service(factory)

    first = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})
    assert first.blocked_code is None and first.reused is False
    assert first.batch is not None and first.batch.quality_status is QualityStatus.PASS

    with factory() as session:
        field = session.scalars(
            select(ExtractedField).where(ExtractedField.page_id.like("%page-1"))
        ).all()
        assert len(field) == 1
        field[0].normalized_value = "0.09"
        field[0].raw_text = "0.09"
        session.commit()

    second = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert second.blocked_code is None
    assert second.reused is False, "改了读数仍被判复用 ⇒ 幂等身份没绑输入"
    assert second.batch is not None and second.batch.quality_status is QualityStatus.FAIL


# --------------------------------------------------------------------------- #
# P1-4 落库失败不得被报告成「已复用」                                            #
# --------------------------------------------------------------------------- #


def test_p1_4_a_failed_write_is_blocked_and_never_reported_as_reused(
    factory: sessionmaker[Session],
) -> None:
    """现状（缺陷）：`except SQLAlchemyError: rollback; return True` ⇒
    删掉 `judgment_item` 表后跑，`blocked_code=None`、`reused=True`、结论 PASS、
    而库里实际一行都没有 —— 写入失败被报告成成功。

    修后：除「确认的幂等唯一键冲突」外的一切写入失败 ⇒ `BLOCK_PERSIST_FAILED`。
    """
    _single_item_batch(factory, fields=[{}])

    with factory() as session:
        session.execute(text("DROP TABLE judgment_item"))
        session.commit()

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code == BLOCK_PERSIST_FAILED, (
        f"落库失败被吞掉了：blocked_code={outcome.blocked_code!r} reused={outcome.reused!r}"
    )
    assert outcome.reused is False
    assert outcome.records == ()
    assert outcome.batch is None


def test_p1_4_a_failed_write_leaves_no_partial_row(factory: sessionmaker[Session]) -> None:
    """失败就是失败：rollback 后 `judgment_record` 里不得留下本次写入的任何一行。"""
    _single_item_batch(factory, fields=[{}])

    with factory() as session:
        session.execute(text("DROP TABLE judgment_item"))
        session.commit()

    _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert _count(factory) == 0


def test_p1_4_an_ambiguous_unique_conflict_is_not_a_reuse(factory: sessionmaker[Session]) -> None:
    """唯一键冲突**不等于**可复用：回滚后读回的 `record_key` 集合必须与本次完全一致，
    否则这次冲突说明「库里的那次跑的和这次不是一回事」⇒ 明确失败，不是复用。

    造法：跑一遍拿到 2 条（两页），删掉第 2 页那条 ⇒ 本次 2 条 vs 库里 1 条。
    """
    _single_item_batch(factory, fields=[{"page_no": 1}, {"page_no": 2}])
    service = _service(factory)
    service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    with factory() as session:
        stale = session.scalar(select(JudgmentRecord).where(JudgmentRecord.record_key == "p:2"))
        assert stale is not None
        session.delete(stale)
        session.commit()

    outcome = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code == BLOCK_PERSIST_FAILED
    assert outcome.reused is False


def test_p1_4_guard_a_clean_second_run_is_still_reused(factory: sessionmaker[Session]) -> None:
    """反向守卫：输入一字未改地重跑，仍必须复用（不得把 P1-4 修成「永不复用」）；
    且复用时返回的必须是**那次已保存运行的 `run_id` 与既有结论**，不是本次新生成的
    `run_id` + 新算的结论却沿用旧库行。"""
    _single_item_batch(factory, fields=[{}])
    service = _service(factory)

    first = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})
    second = service.run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert first.blocked_code is None and first.reused is False
    assert second.blocked_code is None
    assert second.reused is True
    assert second.run_id == first.run_id, "复用必须交出上次那次运行的 run_id"
    assert second.records == first.records, "复用必须交出库里读回的既有结论"


# --------------------------------------------------------------------------- #
# P2 `SpecCodecError` 不得从标准读取 / 解码边界逃逸                              #
# --------------------------------------------------------------------------- #


def test_p2_an_unknown_criterion_type_blocks_the_batch(factory: sessionmaker[Session]) -> None:
    """现状（缺陷）：把 `spec_item.criterion_type` 改成未知值 ⇒ `SpecCodecError` 从
    `_load_spec_items` 逃逸，没有变成承诺的 `SPEC_MISSING` 阻断。"""
    _single_item_batch(
        factory,
        fields=[{}],
        criterion_type="SynBogus",
        criterion_payload="{}",
        criterion_digest="0" * 64,
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    assert outcome.blocked_code == BLOCK_SPEC_MISSING
    assert outcome.records == ()
    assert outcome.batch is None


def test_p2_the_block_detail_names_the_item_without_echoing_the_exception(
    factory: sessionmaker[Session],
) -> None:
    """`detail` 带**结构化的标准项身份**（`spec_item_id` / `spec_version` /
    `criterion_type`），**不 echo `str(exc)`**（`errors.py:8-9` 纪律）。"""
    _single_item_batch(
        factory,
        fields=[{}],
        item_code=ITEM_CODE,
        criterion_type="SynBogus",
        criterion_payload="{}",
        criterion_digest="0" * 64,
    )

    outcome = _service(factory).run_batch(batch_id=BATCH, field_item_map={FIELD: ITEM_CODE})

    detail = outcome.blocked_detail or ""
    assert f"spec_item_id=syn-spec-item-{ITEM_CODE}" in detail, detail
    assert f"spec_version={SPEC_VERSION}" in detail, detail
    assert "criterion_type=SynBogus" in detail, detail
    assert not isinstance(outcome, Exception)


def test_p2_guard_a_known_criterion_type_still_runs(factory: sessionmaker[Session]) -> None:
    """反向守卫：合法判据不得被 P2 的 `try/except` 一起吞掉 ⇒ 该跑的还得跑出结论。"""
    _single_item_batch(factory, fields=[{}])

    outcome: JudgmentRunOutcome = _service(factory).run_batch(
        batch_id=BATCH, field_item_map={FIELD: ITEM_CODE}
    )

    assert outcome.blocked_code is None
    assert outcome.batch is not None and outcome.batch.quality_status is QualityStatus.PASS
    assert policy_digest(POLICY) == outcome.policy_version
