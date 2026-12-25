"""Eight judgment semantics (`src/domain/judgment/evaluators.py`).

Scope guard
-----------
This module does **only** the semantic mapping "measurement shape + criterion → rule-level
conclusion". Everything else lives elsewhere on purpose:

* criterion well-formedness (**V1**–**V9**) → :func:`engine.validate_criterion`;
* the short-circuit pre-chain (§7 steps 0–6) and the ``SpecNotFoundError`` contract
  → :func:`engine.evaluate`;
* unit handling → :func:`src.domain.extraction.units.try_convert` (no bare number
  comparison anywhere, per ``AGENTS.md`` hard rule 7).

The four verdict states are the *rule* layer (:class:`RuleStatus`). Business disposition
(two columns: :class:`QualityStatus` / :class:`WorkflowStatus`) is aggregated later by
:func:`engine.rollup_record` / :func:`engine.rollup_batch`.
"""

from decimal import Decimal
from typing import NamedTuple

from src.domain.extraction.units import REASON_INCOMPATIBLE_UNITS
from src.domain.judgment.qualifier import classify
from src.domain.judgment.types import (
    CUSTOMER_LIMIT_VIOLATED,
    GRADE_BAND_AMBIGUOUS,
    INTERNAL_LIMIT_VIOLATED,
    QUALIFIER_INDETERMINATE,
    VALUE_UNRECOGNIZED,
    BilateralTolerance,
    Criterion,
    ExceptionType,
    FormulaCriterion,
    GradeBand,
    Interval,
    NumericBand,
    RangeCriterion,
    RuleStatus,
    Severity,
    StandardKind,
    UnilateralLower,
    UnilateralUpper,
    normalize_token,
)


class EvaluationResult(NamedTuple):
    """Rule-layer verdict produced by one evaluator.

    ``reason`` is human readable and must explain *why* a value did not pass; per §4.7.1
    P5 it may not contain volatile information (no timestamp, no unordered iteration).
    """

    status: RuleStatus
    reason_code: str | None
    reason: str


# --- §6 reason codes for the two failing kinds ----------------------------------------- #


def violation_code(standard_kind: StandardKind) -> str:
    """`FAIL` 的 `reason_code` 由**标准的来源**决定，不由「差多少」决定。

    客户标准与内控标准都可能是同一段尺寸的 FAIL，但原因码必须不同，
    否则 a2 无法按来源统计不合格。
    """
    if standard_kind is StandardKind.CUSTOMER:
        return CUSTOMER_LIMIT_VIOLATED
    if standard_kind is StandardKind.INTERNAL:
        return INTERNAL_LIMIT_VIOLATED
    raise ValueError(f"unknown StandardKind: {standard_kind!r}")  # pragma: no cover


def allowed_interval(criterion: Criterion) -> Interval | None:
    """把 criterion 解算成允许集合的区间（数值类判定 1/2/3/4/8 共用）。

    返回 `None` 有两种**语义不同**的原因，调用方必须分开处理：

    1. criterion 是文本类（`EnumCriterion` / `GradeCriterion` / `BooleanCriterion`）
       —— 允许集合根本不是区间，走各自 evaluator；
    2. criterion 是数值类但**要素缺失**（`BilateralTolerance.nominal` / 偏差为
       `None`、`UnilateralUpper.usl` / `UnilateralLower.lsl` 为 `None`）——
       标准不完整，**必须**被 `engine` 判 `NOT_JUDGED / SPEC_INCOMPLETE`，
       绝不能退化成「空集合 ⇒ FAIL」或「缺值当 0 ⇒ 一个看似确定的结论」。

    返回 `Interval` 只表示「解算成功」；**结构非法**（负偏差 / NaN / `low > high`）并
    不在本函数拦 —— 那些仍是可解算的区间，由 `engine.validate_criterion` 的
    V1 / V2 / V3 拦下，避免「缺失」与「非法」共用同一个出口。
    """
    if isinstance(criterion, BilateralTolerance):
        nominal, upper, lower = (
            criterion.nominal,
            criterion.upper_deviation,
            criterion.lower_deviation,
        )
        if nominal is None or upper is None or lower is None:
            return None
        # 两端**闭合**：「50±0.05」含 50.05，不含 50.06。
        return Interval(
            low=nominal - lower, low_closed=True, high=nominal + upper, high_closed=True
        )
    if isinstance(criterion, UnilateralUpper):
        if criterion.usl is None:
            return None
        # `closed=False` ⇒ (-∞, usl)；`closed=True` ⇒ (-∞, usl]
        return Interval(
            low=None, low_closed=False, high=criterion.usl, high_closed=criterion.closed
        )
    if isinstance(criterion, UnilateralLower):
        if criterion.lsl is None:
            return None
        # `closed=False` ⇒ (lsl, +∞)；`closed=True` ⇒ [lsl, +∞)
        return Interval(
            low=criterion.lsl, low_closed=criterion.closed, high=None, high_closed=False
        )
    if isinstance(criterion, RangeCriterion):
        return NumericBand(
            low=criterion.low,
            low_closed=criterion.low_closed,
            high=criterion.high,
            high_closed=criterion.high_closed,
        )
    if isinstance(criterion, FormulaCriterion):
        return criterion.allowed
    return None


# --- §5 three-way classification shared by every numeric type -------------------------- #


def evaluate_numeric(
    measured: Interval,
    criterion: Criterion,
    *,
    standard_kind: StandardKind,
) -> EvaluationResult:
    """类型 1/2/3/4/8 的判定：`⊆ ⇒ PASS`、`∩ = ∅ ⇒ FAIL`、其余 ⇒ `INDETERMINATE`。

    三分而不是二分，是因为限定符展开出的区间可能只是**部分**落在允许集合内
    （例如「>20」对 `[10, 30]`）：此时既不能断言合格，也不能断言不合格。
    """
    allowed = allowed_interval(criterion)
    if allowed is None:  # pragma: no cover - 类型系统保证：只被数值类 criterion 调用
        raise TypeError(f"criterion 不是数值类判定：{criterion!r}")
    verdict = classify(measured, allowed)
    if verdict is True:
        return EvaluationResult(RuleStatus.PASS, None, "实测区间完全落在允许集合内")
    if verdict is False:
        return EvaluationResult(
            RuleStatus.FAIL,
            violation_code(standard_kind),
            f"实测区间 {_fmt(measured)} 与允许集合 {_fmt(allowed)} 完全不相交",
        )
    return EvaluationResult(
        RuleStatus.INDETERMINATE,
        QUALIFIER_INDETERMINATE,
        f"实测区间 {_fmt(measured)} 只有部分落在允许集合 {_fmt(allowed)} 内，需人工确认",
    )


def _fmt(interval: Interval) -> str:
    """区间的可读形式（审计用；不含时间戳/随机序，满足 §4.7.1 P5）。"""
    return (
        f"[{_bound(interval.low, interval.low_closed)}, "
        f"{_bound(interval.high, interval.high_closed)}]"
    )


def _bound(value: Decimal | None, closed: bool) -> str:
    if value is None:
        return "±∞"
    return str(value) if closed else f"({value}"


# --- text semantics -------------------------------------------------------------------- #


def evaluate_enum(
    raw_text: str,
    allowed: tuple[str, ...],
    *,
    standard_kind: StandardKind,
) -> EvaluationResult:
    """类型 5 `ENUM`：归一化后命中即 `PASS`，未命中即 `FAIL`（§6 第 5 行）。

    `ENUM` **没有** `INDETERMINATE` —— 文本读到了就是读到了，不在允许集合内就是不合格。
    """
    token = normalize_token(raw_text)
    options = tuple(sorted(normalize_token(text) for text in allowed))
    if token in options:
        return EvaluationResult(RuleStatus.PASS, None, f"实测文本归一化后 {token!r} 命中允许值集合")
    return EvaluationResult(
        RuleStatus.FAIL,
        violation_code(standard_kind),
        f"实测文本 {raw_text!r} 归一化后为 {token!r}，不在允许值集合 {options!r} 内",
    )


def evaluate_boolean(
    *,
    raw_text: str,
    true_tokens: tuple[str, ...],
    false_tokens: tuple[str, ...],
    expected: bool,
    standard_kind: StandardKind,
) -> EvaluationResult:
    """类型 7 `BOOLEAN`：文本落在 `true_tokens` ⇒ `True`、`false_tokens` ⇒ `False`。

    文本不属于**任何**已声明 token ⇒ `INDETERMINATE / VALUE_UNRECOGNIZED`（§4.8）。
    这是「读到的东西不在标准定义的词表里」，与「布尔值与预期相反」是两件事实，
    不能同判为 `FAIL`。`expected=False` 时「缺失声明」仍归 `SPEC_INCOMPLETE`（V5）。
    """
    token = normalize_token(raw_text)
    if token in {normalize_token(text) for text in true_tokens}:
        actual = True
    elif token in {normalize_token(text) for text in false_tokens}:
        actual = False
    else:
        return EvaluationResult(
            RuleStatus.INDETERMINATE,
            VALUE_UNRECOGNIZED,
            f"实测文本 {raw_text!r} 归一化后为 {token!r}，既不在 true_tokens "
            f"{tuple(true_tokens)!r} 也不在 false_tokens {tuple(false_tokens)!r} 上",
        )
    if actual == expected:
        return EvaluationResult(RuleStatus.PASS, None, f"实测语义为 {actual}，与标准预期一致")
    return EvaluationResult(
        RuleStatus.FAIL,
        violation_code(standard_kind),
        f"实测语义为 {actual}，与标准预期 {expected} 不一致",
    )


def evaluate_grade(
    measured: Interval,
    bands: tuple[GradeBand, ...],
    allowed: tuple[str, ...],
    *,
    standard_kind: StandardKind,
) -> EvaluationResult:
    """类型 6 `GRADE`：区间 → 命中的等级带 → 该 `grade ∈ allowed ?`

    **与 V6 的严格区分（§4.5.2 核心要求）**：`bands` 自身**重叠** = 标准结构非法
    （`SPEC_INCOMPLETE`，由 `validate_criterion` 拦）；而「实测区间**跨**多个带」或
    「实测区间只**部分**落在一个带内」= 测量不确定 ⇒
    `INDETERMINATE / GRADE_BAND_AMBIGUOUS`。两者不得同判。

    定级走 §5 的**三分**（`classify`），不是「相交即命中」（P1-6）：只要相交就算命中
    会把 `[7, 11]` 对 A 带 `[0, 10]` 判成 `PASS`（实测），可区间有一截越出带外 ——
    这一件可能根本不是 A 级，不能给确定结论。完全包含才谈得上定级，与数值判定同源。

    等级名的比较用**精确**匹配（不归一化）：`GradeBand.grade` 是业务等级代号
    （A/B/AA 之类），大小写折叠会吞掉真实差异；归一化只用于 ENUM/BOOLEAN（§9.5）。
    """
    contained: list[str] = []
    straddling: list[str] = []
    for band in bands:
        span = Interval(
            low=band.low,
            low_closed=band.low_closed,
            high=band.high,
            high_closed=band.high_closed,
        )
        verdict = classify(measured, span)
        if verdict is True and band.grade not in contained:
            contained.append(band.grade)
        elif verdict is None and band.grade not in straddling:
            straddling.append(band.grade)
    if straddling:
        return EvaluationResult(
            RuleStatus.INDETERMINATE,
            GRADE_BAND_AMBIGUOUS,
            f"实测区间 {_fmt(measured)} 跨出等级带 {tuple(straddling)!r} 的边界，跨带无法定级",
        )
    if len(contained) > 1:
        return EvaluationResult(
            RuleStatus.INDETERMINATE,
            GRADE_BAND_AMBIGUOUS,
            f"实测区间 {_fmt(measured)} 同时落在等级带 {tuple(contained)!r} 内，跨带无法定级",
        )
    if not contained:
        return EvaluationResult(
            RuleStatus.FAIL,
            violation_code(standard_kind),
            f"实测区间 {_fmt(measured)} 落在全部 {len(bands)} 个等级带之外",
        )
    grade = contained[0]
    if grade in allowed:
        return EvaluationResult(
            RuleStatus.PASS, None, f"实测区间 {_fmt(measured)} 定级 {grade}，允许"
        )
    return EvaluationResult(
        RuleStatus.FAIL,
        violation_code(standard_kind),
        f"实测区间 {_fmt(measured)} 定级 {grade}，但该等级不在允许等级 {tuple(allowed)!r} 内",
    )


# --- minor band (§6.1) ----------------------------------------------------------------- #


def point_value(interval: Interval) -> Decimal | None:
    """点区间 `[v, v]` 的取值；非点区间（或任一端无界）⇒ `None`。

    M-b 的判定口径：限定符与不确定度均为空时实测才是点区间，才谈得上「超出多少」。
    """
    if interval.low is None or interval.low != interval.high:
        return None
    return interval.low


def is_point_interval(interval: Interval) -> bool:
    """点区间（`[v, v]`）：M-b 的判定口径。"""
    return point_value(interval) is not None


def minor_band_severity(
    *,
    measured: Interval | None,
    criterion: Criterion,
    ratio: Decimal,
) -> Severity | None:
    """非 CTQ 的 `FAIL` 是否够格判 `MINOR_DEVIATION`；**不满足则返回 `None`**（⇒ `MAJOR`）。

    M-a / M-b / M-c **三条全成立**才允许 `MINOR`；任一条不成立 ⇒ `MAJOR`。
    这在 §6.1 是硬性规则：`MINOR` 是用精度换来的严重度，用不存在的精度编造严重度
    比直接 `MAJOR` 更糟。
    """
    if measured is None or not isinstance(criterion, BilateralTolerance):
        return None  # M-a 不成立（不推广到 RANGE）
    if not is_point_interval(measured):
        return None  # M-b 不成立（F7）
    nominal, upper, lower = (
        criterion.nominal,
        criterion.upper_deviation,
        criterion.lower_deviation,
    )
    value = point_value(measured)
    if value is None or nominal is None or upper is None or lower is None:
        return None  # M-b / V1-b 不成立：算不出 excursion ⇒ 不给 MINOR
    usl = nominal + upper
    lsl = nominal - lower
    if value > usl:
        over, span = value - usl, upper
    elif value < lsl:
        over, span = lsl - value, lower
    else:
        return None  # 未越界：不该走到这里
    if span is None or span <= 0:
        return None  # M-c 不成立：`span == 0` 不做除法
    # 读数恰为「公差 120%」⇒ over = 0.20 × span ⇒ excursion = 0.20 ⇒ 恰好命中阈值
    return Severity.MINOR if over / span <= ratio else None


def severity_for_fail(
    *,
    measured: Interval | None,
    criterion: Criterion,
    ratio: Decimal,
) -> Severity:
    """`FAIL` 且非 CTQ 的严重度：`MINOR` 或 `MAJOR`。"""
    return (
        minor_band_severity(measured=measured, criterion=criterion, ratio=ratio) or Severity.MAJOR
    )


# --- §6 exception / severity profile --------------------------------------------------- #

_NOT_JUDGED_EXCEPTIONS: dict[str, ExceptionType] = {
    "result_missing": ExceptionType.MISSING,
    "untrusted_value": ExceptionType.UNTRUSTED_VALUE,
    "spec_not_found": ExceptionType.SPEC_NOT_FOUND,
}


def not_judged_exception(reason_code: str | None) -> ExceptionType | None:
    """`NOT_JUDGED` 的 `reason_code` → `exception_type`（§6 归属表）；无对应分类 ⇒ `None`。

    `INDETERMINATE` 与「其余 `NOT_JUDGED`」都是「没有异常分类」，两者都用 `None`
    表示，但它们**不是**同一件事：`INDETERMINATE` 表示「不确定的结论」，
    `NOT_JUDGED` 表示「没有结论」。
    """
    return _NOT_JUDGED_EXCEPTIONS.get(reason_code or "")


def exception_profile(
    status: RuleStatus,
    reason_code: str | None = None,
    *,
    exception_type: ExceptionType | None = None,
    severity: Severity | None = None,
) -> tuple[ExceptionType | None, Severity]:
    """§6「`ExceptionType` / `Severity` 归属表」的集中实现。

    `exception_type` / `severity` 用于覆盖默认归属（`UNIT_MISMATCH` 的 `FAIL`、
    CTQ 的 `CRITICAL`，两者都在 engine 层先于本函数定好）。
    """
    if status is RuleStatus.PASS:
        return ExceptionType.OK, Severity.INFO
    if status is RuleStatus.INDETERMINATE:
        # 无超差证据：只表示需要人工确认，不构成「异常分类」
        return None, Severity.INFO
    if status is RuleStatus.NOT_JUDGED:
        return _NOT_JUDGED_EXCEPTIONS.get(reason_code or ""), Severity.INFO
    # FAIL
    if exception_type is not None:
        return exception_type, severity or Severity.MAJOR
    return ExceptionType.MAJOR_DEVIATION, severity or Severity.MAJOR


def incompatible_unit_reason(conversion_reason: str) -> bool:
    """单位换算的失败原因是否是**维度冲突**（真实缺陷）而非「不可判定」。"""
    return conversion_reason == REASON_INCOMPATIBLE_UNITS


__all__: tuple[str, ...] = (
    "EvaluationResult",
    "allowed_interval",
    "evaluate_boolean",
    "evaluate_enum",
    "evaluate_grade",
    "evaluate_numeric",
    "exception_profile",
    "incompatible_unit_reason",
    "is_point_interval",
    "point_value",
    "minor_band_severity",
    "not_judged_exception",
    "severity_for_fail",
    "violation_code",
)
