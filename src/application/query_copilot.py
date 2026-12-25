"""Local, read-only queries over current judgment records in the authorized scope."""

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Literal

from sqlalchemy import CTE, and_, case, func, select, true
from sqlalchemy.orm import Session

from src.application.judgment_snapshot_codec import (
    ContextSnapshot,
    SnapshotError,
    parse_context_snapshot,
    parse_input_snapshot,
    verify_snapshots,
)
from src.application.resource_ownership import batch_owner_filter
from src.domain.judgment.engine import validate_criterion
from src.domain.judgment.evaluators import allowed_interval, violation_code
from src.domain.judgment.qualifier import classify
from src.domain.judgment.types import (
    RESULT_MISSING,
    CompareTarget,
    Interval,
    JudgmentType,
    RuleStatus,
    SpecItem,
    StandardKind,
    criterion_type,
    policy_digest,
)
from src.domain.statistics.capability import measure_capability
from src.domain.statistics.decimal_values import finite_fraction
from src.domain.statistics.spc import SpcRule, detect_spc_signals
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.db.judgment_tables import (
    RUN_STATUS_OK,
    JudgmentItem,
    JudgmentRecord,
    JudgmentRun,
    SpecVersion,
)
from src.infrastructure.db.model_tables import ModelMaster

_STATUS = {
    "全部": None,
    "合格": "pass",
    "不合格": "fail",
    "待复核": "pending_review",
    "未判定": "not_judged",
}
_QUESTION = re.compile(
    r"(?P<start>[0-9]{4}-[0-9]{2}-[0-9]{2})\s*至\s*"
    r"(?P<end>[0-9]{4}-[0-9]{2}-[0-9]{2})\s*"
    r"的?(?P<status>全部|不合格|合格|待复核|未判定)检测记录[？?]?"
)
_OVER_LIMIT_QUESTION = re.compile(
    r"把\s*(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})\s*批次"
    r"(?:\s+(?P<batch>[A-Za-z0-9_-]{1,64})\s*)?里\s*"
    r"(?P<item>[^\r\n]+?)\s*项超差的记录列出来[。？?]?"
)
_OVER_LIMIT_TYPES = (
    JudgmentType.BILATERAL_TOLERANCE.value,
    JudgmentType.UNILATERAL_UPPER.value,
    JudgmentType.UNILATERAL_LOWER.value,
    JudgmentType.RANGE.value,
    JudgmentType.FORMULA.value,
)
_MAX_OVER_LIMIT_ROWS = 1000
_MAX_OVER_LIMIT_RUNS = 30
_MAX_RESULTS = 100
_MAX_FAILURE_GROUPS = 500
_MAX_SNAPSHOT_LENGTH = 1_000_000
_FAILURE_LIMIT = 5
_MAX_MODEL_GROUPS = 100
_MAX_CAPABILITY_ROWS = 10_000
_MAX_CAPABILITY_RUNS = 100
_MAX_CAPABILITY_SERIES = 100
_CAPABILITY_TYPES = (
    JudgmentType.RANGE.value,
    JudgmentType.UNILATERAL_LOWER.value,
    JudgmentType.UNILATERAL_UPPER.value,
)


@dataclass(frozen=True)
class DetectionQuery:
    start: date
    end: date
    status: str


@dataclass(frozen=True)
class DetectionResult:
    batch_id: str
    detection_date: date
    record_key: str
    quality_status: str
    workflow_status: str


@dataclass(frozen=True)
class DetectionSummary:
    total: int
    passed: int
    failed: int
    not_judged: int


@dataclass(frozen=True)
class DetectionResults:
    summary: DetectionSummary
    records: list[DetectionResult]
    has_next: bool


def parse_question(question: str) -> DetectionQuery:
    match = _QUESTION.fullmatch(question.strip()) if len(question) <= 128 else None
    if match is None:
        raise ValueError("请按示例填写日期范围和检测状态")
    try:
        start = date.fromisoformat(match["start"])
        end = date.fromisoformat(match["end"])
    except ValueError:
        raise ValueError("请输入有效的检测日期") from None
    if not 0 <= (end - start).days < 366:
        raise ValueError("检测日期范围应按先后顺序填写，且最多覆盖 366 天")
    return DetectionQuery(start, end, match["status"])


@dataclass(frozen=True)
class FailedItem:
    standard_kind: str
    item_code: str
    item_name: str
    count: int


@dataclass(frozen=True)
class FailureRanking:
    items: list[FailedItem]
    unmapped_failures: int


@dataclass(frozen=True)
class OverLimitRecord:
    batch_id: str
    detection_date: date
    record_key: str
    standard_kind: str
    spec_version: str
    item_name: str


@dataclass(frozen=True)
class OverLimitResults:
    detection_date: date
    batch_id: str | None
    item_code: str
    records: list[OverLimitRecord]
    unmapped_items: int


def _owned_records(query: DetectionQuery, owner_user_id: str | None) -> CTE:
    return (
        select(
            ScanBatch.id.label("batch_id"),
            ScanBatch.detection_date,
            JudgmentRecord.id.label("record_id"),
            JudgmentRecord.run_id,
            JudgmentRun.spec_version.label("run_spec_version"),
            JudgmentRun.input_digest.label("run_input_digest"),
            case(
                (
                    and_(
                        JudgmentRecord.spec_version == JudgmentRun.spec_version,
                        JudgmentRecord.policy_version == JudgmentRun.policy_version,
                        JudgmentRecord.input_digest == JudgmentRun.input_digest,
                    ),
                    True,
                ),
                else_=False,
            ).label("record_matches_run"),
            JudgmentRecord.record_key,
            JudgmentRecord.duplicate.label("record_duplicate"),
            JudgmentRecord.quality_status,
            JudgmentRecord.workflow_status,
        )
        .select_from(ScanBatch)
        .join(JudgmentRun, JudgmentRun.batch_id == ScanBatch.id)
        .join(
            JudgmentRecord,
            and_(
                JudgmentRecord.run_id == JudgmentRun.id,
                JudgmentRecord.batch_id == ScanBatch.id,
            ),
        )
        .where(
            batch_owner_filter(owner_user_id),
            ScanBatch.detection_date.between(query.start, query.end),
            JudgmentRun.is_current.is_(True),
            JudgmentRun.status == RUN_STATUS_OK,
        )
        .cte("owned_records")
    )


@dataclass(frozen=True)
class ModelDetectionSummary:
    model_code: str | None
    total: int
    passed: int
    failed: int
    not_judged: int


def _records_with_model(owned: CTE) -> CTE:
    """Resolve a model from the run's standard version, never from editable batch fields."""
    return (
        select(owned, func.nullif(func.trim(ModelMaster.model_code), "").label("model_code"))
        .select_from(owned)
        .outerjoin(
            SpecVersion,
            and_(
                owned.c.record_matches_run.is_(True),
                SpecVersion.spec_version == owned.c.run_spec_version,
            ),
        )
        .outerjoin(ModelMaster, ModelMaster.id == SpecVersion.model_id)
        .cte("owned_model_records")
    )


def _filter_model(owned: CTE, model_code: str | None) -> CTE:
    if model_code is None:
        return owned
    mapped = _records_with_model(owned)
    return select(mapped).where(mapped.c.model_code == model_code).cte("selected_model_records")


def _verified_run_context(run: JudgmentRun) -> ContextSnapshot | None:
    if max(len(run.input_snapshot), len(run.context_snapshot)) > _MAX_SNAPSHOT_LENGTH:
        return None
    try:
        context = parse_context_snapshot(run.context_snapshot)
        inputs = parse_input_snapshot(run.input_snapshot)
        verified = verify_snapshots(
            input_text=run.input_snapshot,
            input_digest=run.input_digest,
            parsed_input=inputs,
            parsed_context=context,
            run_batch_id=run.batch_id,
            run_spec_version=run.spec_version,
            run_policy_version=run.policy_version,
            policy_digest_of=policy_digest,
        )
    except (SnapshotError, ValueError):
        return None
    return context if verified.ok else None


def _run_items(run: JudgmentRun) -> dict[tuple[str, str], tuple[str, str]]:
    context = _verified_run_context(run)
    if context is None:
        return {}
    items = {
        (item.spec_item_id, item.standard_kind.value): (item.item_code, item.item_name)
        for item in context.spec_items
    }
    # An ambiguous item identity cannot be given a label.
    return items if len(items) == len(context.spec_items) else {}


@dataclass(frozen=True, order=True)
class CapabilitySeriesKey:
    spec_version: str
    spec_digest: str
    policy_version: str
    standard_kind: str
    spec_item_id: str
    item_code: str
    item_name: str
    unit: str


@dataclass(frozen=True)
class DetectionCapabilitySeries:
    key: CapabilitySeriesKey
    lower: str | None
    upper: str | None
    sample_count: int
    below_reference_sample_size: bool
    mean: Decimal | None
    overall_sigma: Decimal | None
    pp: Decimal | None
    ppk: Decimal | None


@dataclass(frozen=True)
class DetectionCapability:
    series: list[DetectionCapabilitySeries]
    excluded_items: int


@dataclass(frozen=True)
class DetectionSpcSignal:
    rule: int
    point_index: int
    start_index: int
    end_index: int


@dataclass(frozen=True)
class DetectionSpcSeries:
    key: CapabilitySeriesKey
    observation_count: int
    missing_count: int
    signals: list[DetectionSpcSignal]


@dataclass(frozen=True)
class DetectionSpc:
    series: list[DetectionSpcSeries]
    excluded_items: int
    rules: list[int]
    baseline_source: Literal["caller_explicit"] = "caller_explicit"
    sequence_order: Literal["batch_id_record_key"] = "batch_id_record_key"
    disclaimer: str = (
        "试算基线由人工输入，生产接入前仍须核实采样顺序与控制基线。"
        "中心线和标准差按各序列显示的单位分别应用。"
        "检测日期仅用于筛选；索引从 0 开始，按批次编号和记录键排列，不能代表真实采样顺序。"
    )


def _spc_decimal(text: str, label: str, *, positive: bool = False) -> Decimal:
    text = text.strip()
    if len(text) <= 80 and re.fullmatch(
        r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text
    ):
        try:
            value = Decimal(text)
            exact = finite_fraction(value)
            if not positive or exact > 0:
                return value
        except (InvalidOperation, ValueError):
            pass
    requirement = "严格大于 0 的有限十进制数" if positive else "有限十进制数"
    raise ValueError(f"{label}必须是计算精度范围内的{requirement}")


def _spc_rules(rules: list[str] | None) -> list[SpcRule]:
    if rules is None:
        return list(SpcRule)
    message = "规则须选择 1 至 8 的整数，且至少选择一项"
    if not 1 <= len(rules) <= 8 or any(len(value) > 128 for value in rules):
        raise ValueError(message)
    tokens = rules[0].split(",") if len(rules) == 1 else rules
    tokens = [token.strip() for token in tokens]
    if any(re.fullmatch(r"[1-8]", token) is None for token in tokens):
        raise ValueError(message)
    if len(set(tokens)) != len(tokens):
        raise ValueError("规则编号不能重复")
    return sorted((SpcRule(int(token)) for token in tokens), key=lambda rule: rule.value)


def _is_missing_point(row: JudgmentItem, spec: SpecItem) -> bool:
    return (
        row.compare_target == CompareTarget.MEASURED.value
        and row.judgment_type == criterion_type(spec.criterion).value
        and row.status == RuleStatus.NOT_JUDGED.value
        and row.reason_code == RESULT_MISSING
        and row.measured is None
        and row.measured_low is None
        and row.measured_high is None
    )


def _point_from_item(row: JudgmentItem, spec: SpecItem, band: Interval) -> Decimal | None:
    if (
        row.compare_target != CompareTarget.MEASURED.value
        or row.judgment_type != criterion_type(spec.criterion).value
        or not row.measured_low_closed
        or not row.measured_high_closed
        or row.status not in ("pass", "fail")
        or row.measured is None
        or row.measured_low is None
        or row.measured_high is None
    ):
        return None
    try:
        measured = Decimal(row.measured)
        if not measured.is_finite() or not all(
            Decimal(endpoint) == measured for endpoint in (row.measured_low, row.measured_high)
        ):
            return None
    except InvalidOperation:
        return None
    if row.status == "fail" and row.reason_code != violation_code(spec.standard_kind):
        return None
    if row.status == "pass" and row.reason_code is not None:
        return None
    verdict = classify(Interval(measured, True, measured, True), band)
    return measured if verdict is (row.status == "pass") else None


def _capability_specs(context: ContextSnapshot) -> dict[tuple[str, str], tuple[SpecItem, Interval]]:
    identities = [(spec.spec_item_id, spec.standard_kind.value) for spec in context.spec_items]
    if len(set(identities)) != len(identities):
        return {}
    result = {}
    for identity, spec in zip(identities, context.spec_items, strict=True):
        if (
            criterion_type(spec.criterion).value not in _CAPABILITY_TYPES
            or spec.compare_target is not CompareTarget.MEASURED
            or not spec.unit
            or spec.unit != spec.unit.strip()
            or validate_criterion(spec.criterion) is not None
        ):
            continue
        band = allowed_interval(spec.criterion)
        if (
            band is not None
            and (band.low is not None or band.high is not None)
            and (band.low is None or band.high is None or band.low < band.high)
        ):
            result[identity] = (spec, band)
    return result


class DetectionQueryService:
    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def search(
        self, *, question: str, owner_user_id: str | None, page: int, model_code: str | None = None
    ) -> DetectionResults:
        query = parse_question(question)
        owned = _filter_model(_owned_records(query, owner_user_id), model_code)
        page_query = select(owned)
        status = _STATUS[query.status]
        if query.status == "待复核":
            page_query = page_query.where(owned.c.workflow_status == status)
        elif status is not None:
            page_query = page_query.where(owned.c.quality_status == status)
        page_rows = (
            page_query.order_by(owned.c.detection_date.desc(), owned.c.batch_id, owned.c.record_id)
            .offset((page - 1) * _MAX_RESULTS)
            .limit(_MAX_RESULTS + 1)
            .cte("page_rows")
        )
        summary = (
            select(
                func.count().label("total"),
                func.count(case((owned.c.quality_status == "pass", 1))).label("passed"),
                func.count(case((owned.c.quality_status == "fail", 1))).label("failed"),
            )
            .select_from(owned)
            .cte("date_summary")
        )
        # Read page and aggregate in one statement, even when no records match the page.
        stmt = (
            select(summary, page_rows)
            .select_from(summary.outerjoin(page_rows, true()))
            .order_by(
                page_rows.c.detection_date.desc(), page_rows.c.batch_id, page_rows.c.record_id
            )
        )
        with self._session_factory() as session, session.no_autoflush:
            rows = session.execute(stmt).all()
        total, passed, failed = rows[0].total, rows[0].passed, rows[0].failed
        records = [
            DetectionResult(
                row.batch_id,
                row.detection_date,
                row.record_key,
                row.quality_status,
                row.workflow_status,
            )
            for row in rows
            if row.batch_id is not None
        ]
        return DetectionResults(
            summary=DetectionSummary(total, passed, failed, total - passed - failed),
            records=records[:_MAX_RESULTS],
            has_next=len(records) > _MAX_RESULTS,
        )

    def summarize_models(
        self, *, question: str, owner_user_id: str | None
    ) -> list[ModelDetectionSummary]:
        query = parse_question(question)
        mapped = _records_with_model(_owned_records(query, owner_user_id))
        stmt = (
            select(
                mapped.c.model_code,
                func.count().label("total"),
                func.count(case((mapped.c.quality_status == "pass", 1))).label("passed"),
                func.count(case((mapped.c.quality_status == "fail", 1))).label("failed"),
            )
            .select_from(mapped)
            .group_by(mapped.c.model_code)
            .order_by(mapped.c.model_code)
            .limit(_MAX_MODEL_GROUPS + 1)
        )
        with self._session_factory() as session, session.no_autoflush:
            rows = session.execute(stmt).all()
        if len(rows) > _MAX_MODEL_GROUPS:
            raise ValueError("型号分组过多，请缩短检测日期范围后再查询")
        return [
            ModelDetectionSummary(
                row.model_code,
                row.total,
                row.passed,
                row.failed,
                row.total - row.passed - row.failed,
            )
            for row in rows
        ]

    def rank_failures(
        self, *, question: str, owner_user_id: str | None, model_code: str | None = None
    ) -> FailureRanking:
        query = parse_question(question)
        owned = _filter_model(_owned_records(query, owner_user_id), model_code)
        group_keys = (
            owned.c.run_id,
            owned.c.record_matches_run,
            JudgmentItem.spec_item_id,
            JudgmentItem.spec_version,
            JudgmentItem.standard_kind,
            JudgmentItem.policy_version,
        )
        failures = (
            select(*group_keys, func.count(func.distinct(owned.c.record_id)).label("fail_count"))
            .select_from(owned)
            .join(JudgmentItem, JudgmentItem.record_id == owned.c.record_id)
            .where(owned.c.quality_status == "fail", JudgmentItem.status == "fail")
            .group_by(*group_keys)
            .limit(_MAX_FAILURE_GROUPS + 1)
            .cte("failed_item_groups")
        )
        stmt = (
            select(JudgmentRun, failures)
            .select_from(JudgmentRun)
            .join(failures, failures.c.run_id == JudgmentRun.id)
            .order_by(JudgmentRun.id)
            .execution_options(yield_per=20)
        )
        counts: Counter[tuple[str, str, str]] = Counter()
        unmapped = 0
        previous_run: str | None = None
        mapped: dict[tuple[str, str], tuple[str, str]] = {}
        with self._session_factory() as session, session.no_autoflush:
            for index, row in enumerate(session.execute(stmt)):
                if index >= _MAX_FAILURE_GROUPS:
                    raise ValueError("不合格项过多，请缩短检测日期范围后再查看排名")
                run: JudgmentRun = row[0]
                if run.id != previous_run:
                    mapped = _run_items(run)
                    previous_run = run.id
                item = mapped.get((row.spec_item_id, row.standard_kind))
                if (
                    item is None
                    or not row.record_matches_run
                    or row.spec_version != run.spec_version
                    or row.policy_version != run.policy_version
                ):
                    unmapped += row.fail_count
                else:
                    counts[(row.standard_kind, *item)] += row.fail_count
        ranked = sorted(counts.items(), key=lambda entry: (-entry[1], entry[0]))
        return FailureRanking(
            items=[FailedItem(*key, count) for key, count in ranked[:_FAILURE_LIMIT]],
            unmapped_failures=unmapped,
        )

    def _read_comparable_series(
        self,
        *,
        question: str,
        owner_user_id: str | None,
        model_code: str,
        keep_missing: bool = False,
    ) -> tuple[dict[CapabilitySeriesKey, tuple[Interval, list[Decimal | None]]], int]:
        query = parse_question(question)
        owned = _filter_model(_owned_records(query, owner_user_id), model_code)
        selected = (
            select(
                JudgmentItem.id,
                owned.c.batch_id,
                owned.c.record_key,
                owned.c.run_id,
                owned.c.run_input_digest,
                owned.c.record_duplicate,
                func.count()
                .over(
                    partition_by=(
                        JudgmentItem.record_id,
                        JudgmentItem.spec_item_id,
                        JudgmentItem.standard_kind,
                    ),
                )
                .label("copies"),
            )
            .select_from(owned)
            .join(JudgmentItem, JudgmentItem.record_id == owned.c.record_id)
            .cte("owned_capability_items")
        )
        rows_stmt = (
            select(
                JudgmentItem,
                selected.c.run_id,
                selected.c.run_input_digest,
                selected.c.record_duplicate,
                selected.c.copies,
            )
            .join(selected, selected.c.id == JudgmentItem.id)
            .where(JudgmentItem.judgment_type.in_(_CAPABILITY_TYPES))
            .limit(_MAX_CAPABILITY_ROWS + 1)
        )
        if keep_missing:
            # Stable trial indices only. The store has no verified sampling order.
            rows_stmt = rows_stmt.order_by(
                selected.c.batch_id, selected.c.record_key, selected.c.id
            )
        label = "SPC 试算" if keep_missing else "过程能力"
        excluded = 0
        groups: dict[CapabilitySeriesKey, tuple[Interval, list[Decimal | None]]] = {}
        with self._session_factory() as session, session.no_autoflush:
            rows = session.execute(rows_stmt).all()
            run_ids = {row.run_id for row in rows}
            if len(rows) > _MAX_CAPABILITY_ROWS or len(run_ids) > _MAX_CAPABILITY_RUNS:
                raise ValueError(f"{label}数据量过大，请缩短检测日期范围")
            # The item query captured the current run IDs together. A later pointer
            # switch must not remove just part of that selection from the aggregate.
            runs_stmt = (
                select(JudgmentRun)
                .where(
                    JudgmentRun.id.in_(run_ids),
                    func.length(JudgmentRun.input_snapshot) <= _MAX_SNAPSHOT_LENGTH,
                    func.length(JudgmentRun.context_snapshot) <= _MAX_SNAPSHOT_LENGTH,
                )
                .execution_options(yield_per=5)
            )
            contexts = {
                run.id: (
                    run.input_digest,
                    run.spec_version,
                    run.policy_version,
                    context.spec_digest,
                    _capability_specs(context),
                )
                for run in session.scalars(runs_stmt)
                if (context := _verified_run_context(run)) is not None
            }
            for row in rows:
                item: JudgmentItem = row[0]
                source = contexts.get(row.run_id)
                if (
                    source is None
                    or row.copies != 1
                    or row.record_duplicate
                    or (row.run_input_digest, item.spec_version, item.policy_version) != source[:3]
                ):
                    excluded += 1
                    continue
                matched = source[4].get((item.spec_item_id, item.standard_kind))
                if matched is None:
                    excluded += 1
                    continue
                spec, band = matched
                point = _point_from_item(item, spec, band)
                if point is None and not (keep_missing and _is_missing_point(item, spec)):
                    excluded += 1
                    continue
                assert spec.unit is not None
                key = CapabilitySeriesKey(
                    item.spec_version,
                    source[3],
                    item.policy_version,
                    item.standard_kind,
                    item.spec_item_id,
                    spec.item_code,
                    spec.item_name,
                    spec.unit,
                )
                groups.setdefault(key, (band, []))[1].append(point)
        if len(groups) > _MAX_CAPABILITY_SERIES:
            raise ValueError(f"{label}分组过多，请缩短检测日期范围")
        return groups, excluded

    def summarize_capability(
        self, *, question: str, owner_user_id: str | None, model_code: str
    ) -> DetectionCapability:
        groups, excluded = self._read_comparable_series(
            question=question, owner_user_id=owner_user_id, model_code=model_code
        )
        series = []
        for key, (band, samples) in sorted(groups.items()):
            try:
                result = measure_capability(
                    [sample for sample in samples if sample is not None],
                    lower=band.low,
                    upper=band.high,
                )
            except ValueError:
                raise ValueError("存在超出过程能力计算精度范围的读数或限值") from None
            series.append(
                DetectionCapabilitySeries(
                    key,
                    str(band.low) if band.low is not None else None,
                    str(band.high) if band.high is not None else None,
                    result.sample_count,
                    result.below_reference_sample_size,
                    result.mean,
                    result.overall_sigma,
                    result.pp,
                    result.ppk,
                )
            )
        return DetectionCapability(series, excluded)

    def summarize_spc(
        self,
        *,
        question: str,
        owner_user_id: str | None,
        model_code: str,
        center_line: str,
        sigma: str,
        rules: list[str] | None,
    ) -> DetectionSpc:
        center = _spc_decimal(center_line, "中心线")
        deviation = _spc_decimal(sigma, "标准差", positive=True)
        enabled = _spc_rules(rules)
        model_code = model_code.strip()
        if not model_code:
            raise ValueError("请输入型号编码")
        groups, excluded = self._read_comparable_series(
            question=question, owner_user_id=owner_user_id, model_code=model_code, keep_missing=True
        )
        series = []
        for key, (_, samples) in sorted(groups.items()):
            try:
                signals = detect_spc_signals(
                    samples, center=center, sigma=deviation, enabled_rules=enabled
                )
            except ValueError:
                raise ValueError("存在超出 SPC 试算精度范围的读数") from None
            missing = samples.count(None)
            series.append(
                DetectionSpcSeries(
                    key,
                    len(samples) - missing,
                    missing,
                    [
                        DetectionSpcSignal(
                            hit.rule.value, hit.end_index, hit.start_index, hit.end_index
                        )
                        for hit in signals
                    ],
                )
            )
        return DetectionSpc(series, excluded, [rule.value for rule in enabled])

    def find_over_limit(self, *, question: str, owner_user_id: str | None) -> OverLimitResults:
        match = _OVER_LIMIT_QUESTION.fullmatch(question.strip()) if len(question) <= 280 else None
        if match is None:
            raise ValueError("请按示例填写检测日期、检测项编码和可选的批次编号")
        try:
            day = date.fromisoformat(match["date"])
        except ValueError:
            raise ValueError("请输入有效的检测日期") from None
        batch_id = match["batch"]
        item_code = match["item"].strip()
        if not 1 <= len(item_code) <= 128 or not item_code.isprintable():
            raise ValueError("请输入有效的检测项编码")
        owned = _owned_records(DetectionQuery(day, day, "不合格"), owner_user_id)
        candidates = (
            select(
                owned.c.batch_id,
                owned.c.run_id,
                owned.c.run_input_digest,
                owned.c.record_key,
                owned.c.record_matches_run,
                JudgmentItem.spec_item_id,
                JudgmentItem.standard_kind,
                JudgmentItem.spec_version,
                JudgmentItem.policy_version,
                JudgmentItem.judgment_type,
                JudgmentItem.compare_target,
                JudgmentItem.reason_code,
            )
            .select_from(owned)
            .join(JudgmentItem, JudgmentItem.record_id == owned.c.record_id)
            .where(
                owned.c.quality_status == "fail",
                owned.c.record_duplicate.is_(False),
                JudgmentItem.status == "fail",
                JudgmentItem.judgment_type.in_(_OVER_LIMIT_TYPES),
                JudgmentItem.reason_code.in_([violation_code(kind) for kind in StandardKind]),
            )
            .distinct()
            .limit(_MAX_OVER_LIMIT_ROWS + 1)
        )
        if batch_id is not None:
            candidates = candidates.where(owned.c.batch_id == batch_id)

        matches: set[OverLimitRecord] = set()
        unmapped = 0
        with self._session_factory() as session, session.no_autoflush:
            rows = session.execute(candidates).all()
            run_ids = {row.run_id for row in rows}
            if len(rows) > _MAX_OVER_LIMIT_ROWS or len(run_ids) > _MAX_OVER_LIMIT_RUNS:
                raise ValueError("超差候选记录过多，请指定单个批次后查询")
            # Candidate records capture the current run IDs in one statement.
            runs = (
                select(JudgmentRun)
                .where(
                    JudgmentRun.id.in_(run_ids),
                    func.length(JudgmentRun.input_snapshot) <= _MAX_SNAPSHOT_LENGTH,
                    func.length(JudgmentRun.context_snapshot) <= _MAX_SNAPSHOT_LENGTH,
                )
                .execution_options(yield_per=5)
            )
            bindings = {}
            for run in session.scalars(runs):
                context = _verified_run_context(run)
                if context is None:
                    continue
                specs = {
                    (spec.spec_item_id, spec.standard_kind.value): spec
                    for spec in context.spec_items
                }
                if len(specs) == len(context.spec_items):
                    bindings[run.id] = (
                        run.input_digest,
                        run.spec_version,
                        run.policy_version,
                        specs,
                    )
            for row in rows:
                binding = bindings.get(row.run_id)
                if (
                    binding is None
                    or not row.record_matches_run
                    or (row.run_input_digest, row.spec_version, row.policy_version) != binding[:3]
                ):
                    unmapped += 1
                    continue
                spec = binding[3].get((row.spec_item_id, row.standard_kind))
                if (
                    spec is None
                    or criterion_type(spec.criterion).value != row.judgment_type
                    or spec.compare_target.value != row.compare_target
                    or violation_code(spec.standard_kind) != row.reason_code
                ):
                    unmapped += 1
                elif spec.item_code == item_code:
                    matches.add(
                        OverLimitRecord(
                            row.batch_id,
                            day,
                            row.record_key,
                            row.standard_kind,
                            row.spec_version,
                            spec.item_name,
                        )
                    )
        return OverLimitResults(
            day,
            batch_id,
            item_code,
            sorted(
                matches,
                key=lambda item: (
                    item.batch_id,
                    item.record_key,
                    item.standard_kind,
                    item.spec_version,
                    item.item_name,
                ),
            ),
            unmapped,
        )
