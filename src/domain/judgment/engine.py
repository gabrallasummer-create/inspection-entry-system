"""Judgment engine (`src/domain/judgment/engine.py`).

Three jobs, all pure (no IO, no configuration, no clock):

1. **``validate_criterion``** — the single home of §4.5.2's **V1**–**V9**. A malformed
   *standard* is ``NOT_JUDGED / SPEC_INCOMPLETE``; a measurement straddling several grade
   bands is ``INDETERMINATE / GRADE_BAND_AMBIGUOUS``. Those two must never share a verdict:
   one wants the standard fixed, the other wants a human to look.
2. **``evaluate``** — the §7 pre-chain, run as a fixed short-circuit order. Steps 0–4 are
   all "cannot judge" and must finish **before** any unit conversion or number comparison;
   letting the chain run one step early yields a confident answer from incomplete input.
3. **``rollup_record`` / ``rollup_batch``** — two-column aggregation (§11).
   ``quality_status`` is the objective fact, ``workflow_status`` is the disposition. They are
   computed independently, never collapsed into one column and never derived from each other.

Not here: unit tables (injected via :class:`JudgmentPolicy`), version selection
(``versioning``), persistence, and duplicate detection (the caller passes the ``duplicate``
flag as input).
"""

import dataclasses
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext
from itertools import combinations
from typing import NamedTuple

from src.domain.extraction.types import NumericValue
from src.domain.extraction.units import convert, try_convert
from src.domain.judgment.evaluators import (
    EvaluationResult,
    allowed_interval,
    evaluate_boolean,
    evaluate_enum,
    evaluate_grade,
    evaluate_numeric,
    exception_profile,
    not_judged_exception,
    severity_for_fail,
)
from src.domain.judgment.formula import (
    FormulaFailure,
    deterministic_context,
    evaluate_expression,
)
from src.domain.judgment.qualifier import interval_of, overlaps, uncertainty_block_code
from src.domain.judgment.types import (
    DUPLICATE_RECORD,
    QUALIFIER_WITH_UNCERTAINTY,
    RESULT_MISSING,
    SPEC_INCOMPLETE,
    UNCERTAINTY_INVALID,
    UNIT_DIMENSION_CONFLICT,
    UNIT_UNKNOWN,
    UNTRUSTED_VALUE_CODE,
    BilateralTolerance,
    BooleanCriterion,
    CompareTarget,
    Criterion,
    EnumCriterion,
    ExceptionType,
    FormulaCriterion,
    GradeBand,
    GradeCriterion,
    Interval,
    Judgment,
    JudgmentPolicy,
    JudgmentType,
    Measurement,
    QualityStatus,
    RangeCriterion,
    RuleStatus,
    Severity,
    SpecItem,
    SpecNotFoundError,
    StandardKind,
    UnilateralLower,
    UnilateralUpper,
    WorkflowStatus,
    criterion_type,
    normalize_token,
    policy_digest,
)

#: 以文本而非数值作为比较对象的判定类型（不参与单位换算）。
_TEXT_TYPES: frozenset[JudgmentType] = frozenset({JudgmentType.ENUM, JudgmentType.BOOLEAN})

#: 判定算术精度的**下限**（P1-4）。`Decimal` 的上下文是**线程全局**的：不钉死它，
#: 调用方一句 `getcontext().prec = 2` 就能把 10.06 舍成 10、把公差带 `10 ± 0.05` 舍成
#: `[10, 10]`，于是一个明确超差的值被判成 `PASS`，而同一个入参在默认上下文里是 `FAIL`。
#: 纯函数的输出不能由调用方的全局状态决定 —— 这是纯函数的前提，不是性能优化。
#:
#: 它只是**下限**：真正的计算精度由 :func:`_kernel_precision` 按当次参与算术的实际
#: 操作数推导（见 D-A），这里保留 28 是为了让「没有Decimal输入的判定」（ENUM / BOOLEAN）
#: 也落在一个稳定的、与 `Decimal` 默认上下文相同的档位上。
KERNEL_PRECISION = 28

#: 进入判定算术的单个 `Decimal` 允许的最大位数（口径见 :func:`_operand_digits`）。
#:
#: 这是一条**声明式的输入边界**，不是性能阈值。它的作用是让「算不了」这件事
#: **显式发生**（fail-closed）：一个 61 位有效数字的读数在 28 位内核里只会安静地少几位，
#: 审计上看不出来，而结论方向可能反过来 —— 与 D-A 本身是同一个病（舍入改结论、
#: 且改完无人察觉）。宁可 raise 一个说清「哪个输入、多少位、上限多少」的异常，
#: 让调用方去规范化读数，也不要默默给出可能是错的判定。
INPUT_PRECISION_BOUND = 60

#: 内核愿意开的**算术精度上限**（有效数字位数）。超过 ⇒ **阻断**，不硬算。
#:
#: 这条边同样不是性能阈值，是「明确处理能力」的边界声明。`1 ± 1e-5000` 需要约 5001
#: 位的**指数对齐**精度才不丢不确定度；在默认档位下硬算，只会把不确定度静默抹平、
#: 再给出一个看起来确定的 `PASS` —— 与 D-A 是同一个病。宁可 raise 说清
#: 「需要多少位、上限多少」。
#: 取值理由：把跨度压在 10^3 量级以内，覆盖任何真实测量读数的指数跨度
#: （读数与不确定度相差 1000 个数量级，已远超任何仪器的分辨能力）。
MAX_KERNEL_PRECISION = 1000

#: 由输入位数推导精度时在 `2 × 最宽输入位数` 之上额外留的位数。
#: 留余量的理由：`point ± uncertainty` 这类二元运算的结果位数介于两操作数之间，
#: 最坏情况是取两操作数位数之和；GUARD 保证「结果位数 + 一次舍入」都不落到边界上。
PRECISION_GUARD = 4


class InputPrecisionError(Exception):
    """输入位数超过 :data:`INPUT_PRECISION_BOUND` ⇒ **阻断**，不产出 `Judgment`。

    与 :class:`~src.domain.judgment.types.SpecNotFoundError` 同一先例（F10 / §7.2）：
    缺标准必须 raise、不返回 `Judgment`，因为「没有标准可判」不是一次判定结果。
    这里同理 —— 「这个读数内核精确处理不了」也不是一次判定结果，
    「算一算大概是 PASS」正是 D-A 的病。

    异常消息刻意带上**是哪个输入**（`field`，形如 `measurement.numeric.value`）、
    **实际多少位**、`**上限多少**`：阻断如果不指名这三样，调用方只能回头逐字段猜。
    """

    def __init__(
        self,
        *,
        field: str,
        digits: int,
        value: Decimal,
        required: int | None = None,
        limit: int | None = None,
    ) -> None:
        self.field = field
        self.digits = digits
        self.value = value
        self.required = required
        self.limit = limit
        if required is not None and limit is not None:
            message = (
                f"本次判定需要的算术精度为 {required} 位（由 {field}={value} 的"
                f"指数跨度 / 系数位数推导），超过内核上限 {limit}："
                f"请调用方先把读数规范化（或改用较粗的精度口径），判定内核不静默舍入"
            )
        else:
            message = (
                f"进入判定算术的输入 {field}={value} 的位数为 {digits}，"
                f"超过上限 {INPUT_PRECISION_BOUND}："
                f"请调用方先把读数规范化（或改用较粗的精度口径），判定内核不静默舍入"
            )
        super().__init__(message)


def _operand_digits(value: Decimal) -> int:
    """一个 `Decimal` 的**系数位数**（`as_tuple().digits` 的长度）。

    用系数位数、而不是 `len(str(...))`，是刻意的：前者是 `Decimal` 的**物理属性**，
    不随 10 的幂次移动而缩水，对使用者也可解释（「你这数写了几位」）。

    **注意 `Decimal` 的系数不带前导零**（第四轮更正，旧注释此处写错过）：
    `Decimal("0.0001").as_tuple()` 是 `DecimalTuple(sign=0, digits=(1,), exponent=-4)`
    —— 系数是 `(1,)`、**1 位**，不是 4 位；前导零由 `exponent` 承载。
    也就是说本函数返回的是**有效数字位数**（去掉前导零后剩下的），
    `0.0001` 与 `1` 同为 1 位、`1.0001` 才是 5 位。
    旧注释写的「`0.0001` 的系数是 `(0, 0, 0, 1)` 共 4 位」是错的，可自行
    `python -c "from decimal import Decimal; print(Decimal('0.0001').as_tuple())"` 复核。

    **本函数只描述「这个数写了几位」，不描述「它在算术里占多少位」**（第三轮更正）。
    旧注释曾写「取上界更保守」，这句是**错的**，而且错得很危险：系数位数完全相同的
    两个数，需要的精度可以差 40 位 ——

        `1 ± 1e-40`：两个操作数系数都只有 1 位，但 `1 - 1e-40` 需要 **41 位**
        （减法的**指数对齐**跨度就是 40 位）。

    所以本函数只用于「单个数是否过宽」这条声明式边界
    （:data:`INPUT_PRECISION_BOUND`），**不能**单独用来推导计算精度 —— 那个活由
    :func:`_kernel_precision` 按实际运算来做（加减法看跨度、乘法看系数增长、
    除法再计一次除数与跨度）。
    """
    return len(value.as_tuple().digits)


def _walk_decimals(obj: object, path: str) -> Iterator[tuple[str, Decimal]]:
    """递归收集一个对象图里的每个 `Decimal`，连同它的**可读路径**。

    为什么递归、而不是在 :func:`_evaluate_impl` 里逐字段列清单：判定算术要消费的
    `Decimal` 散在三处 —— `Measurement`（读数 / 不确定度 / reported / 变量环境）、
    `SpecItem.criterion`（8 种条件各自的端点）、`JudgmentPolicy`（小严重度比 / 单位表因子），
    且将来加新条件类型时端点位置还会变。逐字段列清单既会漏、也会随类型漂移，
    而**漏掉的正是那个会被静默舍入的**。递归让「审计覆盖面 = 对象图的覆盖面」，
    新加字段自然被覆盖，不需要记得回来补。
    """
    if isinstance(obj, Decimal):
        yield path, obj
    elif dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        for member in dataclasses.fields(obj):
            yield from _walk_decimals(getattr(obj, member.name), f"{path}.{member.name}")
    elif isinstance(obj, Mapping):
        for key, value in obj.items():
            yield from _walk_decimals(value, f"{path}[{key!r}]")
    elif isinstance(obj, (list, tuple)):
        for index, item in enumerate(obj):
            yield from _walk_decimals(item, f"{path}[{index}]")


@dataclass(frozen=True)
class _PrecisionBudget:
    """一次判定需要的算术精度**画像**（D-A 第三轮：指数跨度；第四轮：可合并的两端）。

    三组字段回答三个**不同**的问题，缺一个就会漏掉一整类反例：

    * ``widest_digits`` —— 单个操作数**写了几位**（系数位数，见 :func:`_operand_digits`）。
      只回答「乘法/除法会让系数涨到多宽」。
    * ``span`` —— **加减法的指数对齐跨度**。回答「小数点要对齐多少位才能不丢」。
      `1 ± 1e-40` 的两个操作数系数都只有 1 位（`widest_digits == 1`），
      但 `1 - 1e-40` 需要 **41 位**：这就是**只看系数位数**推不出来的那一类。
    * ``max_adjusted`` / ``min_exponent`` —— 跨度的**两端**（最高位 / 最低位所在的
      数量级），是 ``span`` 的**可合并形态**。只留一个 ``span`` 数字就无法做并集，
      而并集恰恰是内核真正需要的量（第四轮 P1-2，见 :func:`_widen_budgets`）。

    ``span_field`` / ``span_value`` 是跨度**低端**的**见证**（最小指数的那个端点）：
    阻断要指名是哪个输入把跨度撑开的，否则调用方只能回头逐字段猜（与
    :class:`InputPrecisionError` 的设计同源）。
    """

    widest_digits: int = 0
    span: int = 0
    span_field: str = ""
    span_value: Decimal = Decimal(0)
    max_adjusted: int | None = None
    min_exponent: int | None = None


def _widen_budgets(*budgets: _PrecisionBudget, cross_objects: bool = True) -> _PrecisionBudget:
    """合并多个输入对象（measurement / spec / policy）的精度画像（第四轮口径）。

    ``widest_digits`` 取**全局**最大：乘除法的因子可能来自任何一个对象。

    ``span``：``cross_objects=True`` 时取**跨对象并集**的对齐跨度，
    **不是**「各对象内部跨度的最大值」。后者是第三轮口径，已被实测反例推翻
    （第四轮 P1-2）：

        measurement 读数 `1e-40`  ⇒ 该对象内部跨度 = 1 位
        spec 名义值  `1e40`       ⇒ 该对象内部跨度 = 1 位
        ⇒ 「各对象内部跨度的最大值」= 1 ⇒ `prec` 落在下限 28；
        但内核真的在算 `deviation = measured.low - nominal`（:func:`_bounds_of`），
        需要 **81 位**，实测 `deviation` 把 `-1e-40` 这个**有效差值**抹成 0。

    **两端取法**：``max_adjusted`` 取各对象的最大值、``min_exponent`` 取各对象的最小值，
    ``span = max_adjusted - min_exponent + 1``。这样算出的跨度**恰好**是
    「任一个对象里的值 减 任一个对象里的值」所需的最坏对齐位数 —— 也就是内核实际
    做的那次**跨对象减法**需要多少位。

    **为什么需要 ``cross_objects`` 开关（不只是保守、还会假阻断）**：并集跨度是
    「相减才需要的量」。对**不做**跨对象减法的路径取并集，会把两个**永不相减**的
    极端端点也算进来，把 `required` 推过 :data:`MAX_KERNEL_PRECISION` 而
    **阻断一次内核本来就处理得了的判定** —— 实测：FORMULA 路径变量取
    `1E1000000`（公式自己会溢出 ⇒ `FORMULA_NOT_FINITE`），与 policy 的
    `minor_band_width_ratio=0.20`（10^-2）并集 ⇒ `required = 1000009` ⇒
    误报 :class:`InputPrecisionError`，而这次判定根本不做减法。
    所以开关**按实际运算依赖**开合，见 :func:`_subtracts_across_objects`。

    ``cross_objects=False`` 时退化为第三轮口径（各对象内部跨度取 max），
    该档位足以覆盖「比较」与「对象内部加减」—— 比较是精确的，不需要对齐位数。
    """
    widest = max((budget.widest_digits for budget in budgets), default=0)
    if not cross_objects:
        top = max(budgets, key=lambda budget: budget.span, default=_PrecisionBudget())
        return _PrecisionBudget(
            widest_digits=widest,
            span=top.span,
            span_field=top.span_field,
            span_value=top.span_value,
        )
    max_adjusted: int | None = None
    min_exponent: int | None = None
    low_field = ""
    low_value = Decimal(0)
    for budget in budgets:
        if budget.max_adjusted is not None and (
            max_adjusted is None or budget.max_adjusted > max_adjusted
        ):
            max_adjusted = budget.max_adjusted
        if budget.min_exponent is not None and (
            min_exponent is None or budget.min_exponent < min_exponent
        ):
            min_exponent = budget.min_exponent
            low_field = budget.span_field
            low_value = budget.span_value
    if max_adjusted is None or min_exponent is None:
        return _PrecisionBudget(widest_digits=widest)
    return _PrecisionBudget(
        widest_digits=widest,
        span=max_adjusted - min_exponent + 1,
        span_field=low_field,
        span_value=low_value,
        max_adjusted=max_adjusted,
        min_exponent=min_exponent,
    )


def _subtracts_across_objects(criterion: Criterion) -> bool:
    """本次判定是否真的会做「measurement 的值 减 spec 的值」这种跨对象减法。

    **按实际运算依赖**列清单，不是按类型猜。内核里跨对象减法只有两处：

    * :func:`_bounds_of` 的 ``deviation = measured.low - nominal`` —— `measured` 来自
      `Measurement`、`nominal` 来自 `SpecItem`；只有 :class:`BilateralTolerance`
      （`nominal is not None`）才进这个分支。
    * :func:`~src.domain.judgment.evaluators.minor_band_severity` 的
      ``value - usl`` / ``lsl - value``，其中 `usl` / `lsl` 由 `nominal ± deviation`
      算出 —— 同样只对 :class:`BilateralTolerance` 成立（该函数首行即 `isinstance` 判）。

    其余类型的跨对象组合是**乘 / 除 / 比较**：`_convert_interval`（乘除）、
    `classify` 与 `evaluate_grade`（比较）。比较是**精确**的，不需要对齐位数，
    所以它们不吃并集跨度。

    **维护约定**：若上面两处减法将来推广到别的 criterion 类型，本函数必须在**同一次
    改动**里同步放开，否则精度推导会回到第四轮那个「跨对象差值被抹平」的缺陷。
    """
    return isinstance(criterion, BilateralTolerance)


def _audit_input_precision(root: object, path: str) -> _PrecisionBudget:
    """审计进入判定算术的输入；越界则阻断，否则返回**精度画像**。

    返回画像（不是布尔）是为了让下一步能**由操作数推导出**需要的精度。

    本函数只做**单个对象内部**的扫描，并把跨度的**两端**（``max_adjusted`` /
    ``min_exponent``）一并带出 —— 因为跨度是「两个数**相减**时才需要的对齐量」，
    而单次扫描无法知道这次判定里哪两个数会被相减。内核确实在做**跨对象**减法
    （第四轮 P1-2 实测，第三轮文档里「跨对象的组合只有乘/比较、不做小数点对齐」
    那句断言是**错的**，已于本轮删除）：

    * :func:`_bounds_of` 的 `deviation = measured.low - nominal`
      —— `measured` 来自 `Measurement`、`nominal` 来自 `SpecItem`；
    * :func:`~src.domain.judgment.evaluators.minor_band_severity` 的
      `value - usl` / `lsl - value`，其中 `usl = nominal + upper`、
      `lsl = nominal - lower` 来自 `SpecItem`，`value` 来自 `Measurement`。

    因此三个对象的画像必须由 :func:`_widen_budgets` 按**两端并集**合并，
    而不是各取内部跨度再取 max。保留两端（而不是只留一个 ``span`` 数字）让同一份画像
    **既能单用也能并**：:func:`validate_criterion` 是**单对象**入口（校验一条标准时根本
    没有 measurement），它直接用自己的内部跨度；:func:`evaluate` 是三对象入口，走并集。

    本函数只在 :class:`decimal.Context` **之外**跑：它做的是读 `Decimal` 的元组结构，
    不含任何算术，所以既不会被调用方的 `prec` 影响，也谈不上「审计影响精度」。
    """
    widest = 0
    max_adjusted: int | None = None
    min_exponent: int | None = None
    min_exponent_field = ""
    min_exponent_value = Decimal(0)
    for field, value in _walk_decimals(root, path):
        digits = _operand_digits(value)
        if digits > INPUT_PRECISION_BOUND:
            raise InputPrecisionError(field=field, digits=digits, value=value)
        widest = max(widest, digits)
        # `NaN` / `Infinity` 的 `exponent` 是 `'n'` / `'F'`（字符串），不能进整数跨度；
        # 它们由 V2 结构校验拦（§4.5.2），与「算不算得动」是两个问题。
        if not value.is_finite():
            continue
        exponent = value.as_tuple().exponent
        assert isinstance(exponent, int)  # 上式刚排除非有限；交给 mypy 而非运行时
        adjusted = exponent + digits - 1
        if max_adjusted is None or adjusted > max_adjusted:
            max_adjusted = adjusted
        if min_exponent is None or exponent < min_exponent:
            min_exponent = exponent
            min_exponent_field = field
            min_exponent_value = value
    if max_adjusted is None or min_exponent is None:
        return _PrecisionBudget(widest_digits=widest)
    # 对齐跨度 = 「最高位所在的数量级」到「最低位所在的数量级」之间有多少个十进制位。
    # 例：`1`（最高位 10^0）与 `1e-40`（最低位 10^-40）⇒ 0 - (-40) + 1 = 41 位。
    # 两端一并带出：`_widen_budgets` 要靠它们做**跨对象**并集（第四轮 P1-2）。
    return _PrecisionBudget(
        widest_digits=widest,
        span=max_adjusted - min_exponent + 1,
        span_field=min_exponent_field,
        span_value=min_exponent_value,
        max_adjusted=max_adjusted,
        min_exponent=min_exponent,
    )


def _kernel_precision(budget: _PrecisionBudget) -> int:
    """由当次参与算术的实际操作数推导判定内核的 `prec`（D-A，第四轮口径）。

    **推导式**：``max(KERNEL_PRECISION, span + widest_digits + PRECISION_GUARD)``

    —— `PRECISION_GUARD` 在 `max` **之内**（与第 393 行的源码逐字一致）。
    第三轮的交付物与范围文档曾把它写成 ``max(KERNEL_PRECISION, span + widest_digits)
    + PRECISION_GUARD``（`GUARD` 在 `max` **之外**），**那是错的**（第四轮更正）：
    两种写法当下界（28）占优时给出**不同**的值 ——
    `span=1, widest_digits=1, GUARD=4` ⇒ 源码给 `max(28, 6) = 28`，
    而文档那个式子给 `max(28, 2) + 4 = 32`。同一个 `budget` 两个结果，
    它们不是同一个公式，不能互相替代。**以源码为准。**

    三个运算各自需要什么，逐项对账：

    * **加减法（指数对齐）**：``a + b`` 要精确，就得把两个操作数的小数点对齐到
      同一个数量级，结果位数上界是**对齐跨度** —— `1 - 1e-40` 需要 41 位，而它的两个
      操作数系数都只有 1 位。第二轮只看 ``widest_digits`` 就是在这里漏的。
      加减法**包括跨对象的那几次**（`deviation = measured.low - nominal`、
      `value - usl`、`lsl - value`），所以这里的 ``span`` 必须是
      :func:`_widen_budgets` 给出的**跨对象并集跨度**（第四轮），
      不能是单个对象内部跨度。
    * **乘法（系数增长）**：``a * b`` 的系数位数上界是两操作数**系数位数之和**。
      这里的第二项取 ``widest_digits`` 而不是「次宽」，是因为乘法发生在**加减之后**
      （`point ± uncertainty` 展开成区间，再被 `_convert_interval` 换算过去），
      被乘的那个中间结果最宽可以是 ``span`` 位，而不是 ``widest_digits`` 位。
      取 ``span + widest_digits`` 才同时覆盖这两种顺序；只取 ``2 × widest_digits``
      （第二轮口径）在 `1 ± 1e-40` 乘一个 25 位因子时差 16 位。
    * **除法（精确性）**：商一般**不终止**（`1 / 3`），所以除法**永远不可能**像加减乘
      那样「给足位数就精确」。内核能保证的只有「**正确舍入到 `prec` 位**」。
      因此推导对除法的要求不是「精确」，而是「**这次舍入引入的误差不粗于操作数自身的
      粒度**」—— 那需要 `prec` 覆盖「被除数的完整信息 + 除数的系数位数」，
      与乘法的上界同阶，故由同一项覆盖。**超出 ⇒ 阻断**，不许假装精确。

    :data:`PRECISION_GUARD` 只负责**进位 + 一次舍入**那点余量，不是用来补推导缺口的。

    为什么**不是**「把 28 调成一个更大的常数」：固定常数无论取多大都是拍的 ——
    取 64 就漏掉 65 位的读数，取 200 只是把漏掉的门槛抬到 200 位。D-A 的要害从来不是
    「28 太小」，而是「这次判定实际要算多少位，内核就得开多少位」；
    :data:`INPUT_PRECISION_BOUND` 与 :data:`MAX_KERNEL_PRECISION` 才是钉死的那两条边。

    超过 :data:`MAX_KERNEL_PRECISION` ⇒ raise :class:`InputPrecisionError`
    （带 ``required`` / ``limit``）：「内核明确处理不了」必须显式 fail-closed，
    不能在低档位下把不确定度抹平、再给一个看起来确定的 `PASS` —— 那正是 D-A 本身。
    """
    required = max(KERNEL_PRECISION, budget.span + budget.widest_digits + PRECISION_GUARD)
    if required > MAX_KERNEL_PRECISION:
        raise InputPrecisionError(
            field=budget.span_field,
            digits=budget.widest_digits,
            value=budget.span_value,
            required=required,
            limit=MAX_KERNEL_PRECISION,
        )
    return required


# --------------------------------------------------------------------------- #
# §4.5.2  V1–V9：条件结构合法性                                                #
# --------------------------------------------------------------------------- #


def validate_criterion(criterion: Criterion) -> str | None:
    """条件结构非法 ⇒ 返回人话缺陷描述；合法 ⇒ `None`。

    刻意集中在本函数而不是散到各 evaluator：分散会漏检（例如只查了 bilateral 的
    负偏差、却漏掉 grade band 的 NaN 边界），且各类型对「非法」的判定会不一致。

    返回描述而非布尔，是为了让 ``NOT_JUDGED`` 的 ``reason`` 能直接指向要改哪一列 ——
    「标准坏了」必须让改标准的人看懂。

    本函数是**公开入口**：工作体在 :func:`_validate_criterion_impl`，跑在
    :func:`deterministic_context` 里，因此校验结论不受调用方的 `Decimal` 上下文影响（P1-4）。
    上下文的 `prec` 先按 criterion 里最宽的那个操作数推导（D-A）—— 条件端点
    （`nominal ± deviation`、`usl`、`low` / `high`、`GradeBand` 边界）同样是进入判定
    算术的输入，V 系列里的比较虽是精确比较，但 `V1-b` 之后的判定口径一律要在
    **与后续同一档精度**下做，否则「校验通过的标准」和「拿它去判定时用的算术」
    精度不同档，同一个标准会给出两种结论。
    """
    budget = _audit_input_precision(criterion, "criterion")
    with deterministic_context(_kernel_precision(budget)):
        return _validate_criterion_impl(criterion)


def _validate_criterion_impl(criterion: Criterion) -> str | None:
    """`validate_criterion` 的工作体（V1–V9 的真正实现）；上下文由公开入口钉好。"""
    if isinstance(criterion, BilateralTolerance):
        # V1-b 先于 V2：`None` 无法判有限，且「要素缺失」比「值非有限」更根本。
        # 不拦住它，`allowed_interval` 会返 `None`，下游 `evaluate_numeric` 随即
        # 抛 TypeError——纯函数逃逸异常违反 §4.5.1 / §7 的 fail-closed 契约。
        fields = (
            ("nominal", criterion.nominal),
            ("upper_deviation", criterion.upper_deviation),
            ("lower_deviation", criterion.lower_deviation),
        )
        missing = [name for name, bound in fields if bound is None]
        if missing:
            return f"V1-b：BilateralTolerance.{'/'.join(missing)} 缺失（公差带解算不出）"
        # 上式已逐项排除 None；断言把该不变量交给 mypy，免得下面重复判空。
        # 这里刻意用 `bound` 而非复用 `value`：`value` 的推断类型会被 mypy 带到
        # 后面 RangeCriterion 分支的同名循环变量上（那里必须是 `Decimal | None`）。
        nominal, upper, lower = (
            criterion.nominal,
            criterion.upper_deviation,
            criterion.lower_deviation,
        )
        assert nominal is not None and upper is not None and lower is not None
        for name, bound in (
            ("nominal", nominal),
            ("upper_deviation", upper),
            ("lower_deviation", lower),
        ):
            if not bound.is_finite():
                return f"V2：BilateralTolerance.{name}={bound} 非有限"
        if upper < 0:
            return f"V1：upper_deviation={upper} 为负（偏差是幅值，不是有符号量）"
        if lower < 0:
            return f"V1：lower_deviation={lower} 为负（偏差是幅值，不是有符号量）"
        return None

    if isinstance(criterion, UnilateralUpper):
        if criterion.usl is None:
            return "V9：UnilateralUpper.usl 缺失"
        if not criterion.usl.is_finite():
            return f"V2：UnilateralUpper.usl={criterion.usl} 非有限"
        return None

    if isinstance(criterion, UnilateralLower):
        if criterion.lsl is None:
            return "V9：UnilateralLower.lsl 缺失"
        if not criterion.lsl.is_finite():
            return f"V2：UnilateralLower.lsl={criterion.lsl} 非有限"
        return None

    if isinstance(criterion, RangeCriterion):
        for name, value in (("low", criterion.low), ("high", criterion.high)):
            if value is not None and not value.is_finite():
                return f"V2：RangeCriterion.{name}={value} 非有限"
        # `low == high` 分两种形态，必须分开判（D-D）：
        #   * 两端**都闭** ⇒ `[1, 1]`，一个**合法的点区间**（「就准 1 这一个数」），继续允许；
        #   * 至少**一侧开** ⇒ `(1, 1]` / `[1, 1)`，数学**空集**（里头一个数都没有）。
        # V3 原来只拦 `low > high`，把空集当成合法标准放过去了：空集对**任何**实测区间
        # 都不相交，于是 `classify` 必走 `is_disjoint` 那一支 ⇒
        # `FAIL / customer_limit_violated`。这是把「标准里一个数都没有」报成
        # 「这件产品实测不合格」—— 两者的处置（改标准 / 判退）完全不同，
        # 而出口长着一张「实测超差」的脸。
        if (
            criterion.low is not None
            and criterion.high is not None
            and criterion.low == criterion.high
            and not (criterion.low_closed and criterion.high_closed)
        ):
            return (
                f"V3：RangeCriterion.low/high 相等={criterion.low} 但至少一侧开"
                f"（空集区间，允许集合里一个数都没有）"
            )
        if (
            criterion.low is not None
            and criterion.high is not None
            and criterion.low > criterion.high
        ):
            return f"V3：RangeCriterion.low={criterion.low} > high={criterion.high}"
        return None

    if isinstance(criterion, EnumCriterion):
        if not criterion.allowed:
            return "V4：EnumCriterion.allowed 为空（空集合不是「什么都能过」）"
        return None

    if isinstance(criterion, BooleanCriterion):
        clashed = sorted(
            {normalize_token(t) for t in criterion.true_tokens}
            & {normalize_token(t) for t in criterion.false_tokens}
        )
        if clashed:
            return f"V5：BooleanCriterion 的 true/false token 归一化后相交：{clashed}"
        return None

    if isinstance(criterion, GradeCriterion):
        if not criterion.bands:
            return "V6：GradeCriterion.bands 为空"
        for band in criterion.bands:
            # V2 必须**先于** V6 的重叠检查：带边界里混进 NaN 时，下面 `_bands_overlap`
            # 与 `evaluate_grade` 里的 `overlaps` 同时静默恒假（NaN 参与的所有比较都是
            # `False`）⇒ 既不报 V6 也不报非有限，一路走到 `PASS`。那是「不报错但结论错」，
            # 正是 §4.5.1 要 fail-closed 的形态，所以必须在比较之前拦掉。
            # 端点为 `None` 表示该侧**无界**（§4.5.2 的用法），是合法标准，不能一并拦。
            # 变量名刻意用 `endpoint`（不是 `value` / `bound`）：mypy 会把同名循环变量的
            # 推断类型带到本函数后面 —— `bound` 在 V1-b 分支已被 `assert` 窄化成 `Decimal`，
            # 而这里的端点必须是 `Decimal | None`。
            for name, endpoint in (("low", band.low), ("high", band.high)):
                if endpoint is not None and not endpoint.is_finite():
                    return f"V2：GradeBand.{band.grade}.{name}={endpoint} 非有限"
        # V3（空集等级带）必须**先于** V6（重叠）：一条带自己就是空集时，「它和别的带重不
        # 重叠」是个没有意义的问题，先答它只会得到一个更靠后的、指向错误原因的缺陷描述。
        #
        # 与 `RangeCriterion` / `FormulaCriterion.allowed` 同一口径（D-D 的第三处、也是最后
        # 一处漏网）：前两轮只补了 RANGE 与 FORMULA，把 `GradeBand` 整段漏掉，于是
        #   * `A[10, 0]`（上下界倒置）⇒ 任何实测区间都不落在它里面 ⇒ 测值 5 被判
        #     `FAIL / customer_limit_violated`，文案是「实测区间 [5,5] 落在全部 1 个等级带之外」；
        #   * `A(1, 1]` / `A[1, 1)` / `A(1, 1)`（等端点但至少一侧开 ⇒ 数学空集）同样。
        # 两者都是**把「标准写坏了」报成「这件产品不合格」** —— 处置动作（改标准 / 判退）
        # 完全不同，而出口长着一张「实测超差」的脸。
        #
        # 保留（不许一并拦掉）的三类合法标准，各有一条常驻用例钉着：
        #   * `[1, 1]` —— 两端都闭的**点区间**（「就准 1 这一个数」）；
        #   * 任一侧 `None` —— **无界**带（§4.5.2 的用法），`low=None` 或 `high=None`；
        #   * 与相邻带**共享端点**（`A[0,10]` + `B[10,20]`）—— 那是分界不是重叠，
        #     判 `GRADE_BAND_AMBIGUOUS` 的是「测值恰好落在 10 上」，不是标准结构非法。
        for band in criterion.bands:
            if band.low is None or band.high is None:
                continue  # 无界带：合法（§4.5.2），不做空集判定
            if band.low > band.high:
                return (
                    f"V3：GradeBand {band.grade} 的 low={band.low} > high={band.high}"
                    f"（空集等级带，里头一个数都没有）"
                )
            if band.low == band.high and not (band.low_closed and band.high_closed):
                return (
                    f"V3：GradeBand {band.grade} 的端点相等={band.low} 但至少一侧开"
                    f"（空集等级带，里头一个数都没有）"
                )
        for left, right in combinations(criterion.bands, 2):
            if _bands_overlap(left, right):
                return f"V6：等级带 {left.grade} 与 {right.grade} 重叠（标准结构非法）"
        if not criterion.allowed:
            return "V7：GradeCriterion.allowed 为空"
        known = {band.grade for band in criterion.bands}
        for grade in criterion.allowed:
            if grade not in known:
                return f"V7：allowed 含等级带中不存在的 {grade!r}"
        return None

    if isinstance(criterion, FormulaCriterion):
        if not criterion.expression:
            return "V8：FormulaCriterion.expression 为空"
        if not criterion.variables:
            return "V8：FormulaCriterion.variables 为空（声明了公式却没说它要什么）"
        # `allowed` 是**允许集合**，与 `RangeCriterion` 的区间同源，必须同样做结构校验
        # （P1-5）：旧实现只查 expression / variables，把 `allowed` 整段漏掉，于是
        #   * `allowed.low = NaN` ⇒ 求值成功后再做区间比较，`Decimal` 的 NaN 比较直接
        #     抛 `InvalidOperation`，异常逃出纯函数（违反 §4.5.1 的 fail-closed）；
        #   * `allowed = [10, 1]`（空区间）⇒ 既非子集也不相交，被判
        #     `FAIL / customer_limit_violated` —— 把「标准写坏了」报成「实测不合格」。
        # 端点为 `None` 表示该侧无界，是合法标准，不能一并拦（同 GradeBand 的处理）。
        for name, endpoint in (
            ("low", criterion.allowed.low),
            ("high", criterion.allowed.high),
        ):
            if endpoint is not None and not endpoint.is_finite():
                return f"V2：FormulaCriterion.allowed.{name}={endpoint} 非有限"
        # 与 `RangeCriterion` 的 V3 同源同口径（D-D）：`allowed` 是**允许集合**，
        # `low == high` 至少一侧开就是空集，必须拦；两端都闭的 `[1, 1]` 仍是合法点区间。
        # 这条与 `RangeCriterion` 那一条必须成对存在 —— 只补一处等于留一个等价入口，
        # 换个判定类型就能复现同一条缺陷。
        if (
            criterion.allowed.low is not None
            and criterion.allowed.high is not None
            and criterion.allowed.low == criterion.allowed.high
            and not (criterion.allowed.low_closed and criterion.allowed.high_closed)
        ):
            return (
                f"V3：FormulaCriterion.allowed.low/high 相等={criterion.allowed.low} "
                f"但至少一侧开（空集区间，允许集合里一个数都没有）"
            )
        if (
            criterion.allowed.low is not None
            and criterion.allowed.high is not None
            and criterion.allowed.low > criterion.allowed.high
        ):
            return (
                f"V3：FormulaCriterion.allowed.low={criterion.allowed.low} "
                f"> high={criterion.allowed.high}"
            )
        return None

    raise TypeError(f"未登记的条件类型：{criterion!r}")  # pragma: no cover


def _bands_overlap(left: GradeBand, right: GradeBand) -> bool:
    """两个等级带是否**真**重叠（仅共享端点不算，那是分界不是重叠）。

    「A 级 [0,10] / B 级 [10,20]」是合法分界；会判 `GRADE_BAND_AMBIGUOUS` 的是
    **测值恰好落在 10 上**。「A 级 [0,20] / B 级 [10,30]」才是真重叠 ⇒ V6。
    两者必须分开，否则会把「标准坏了」误报成「测量不确定」。
    """
    left_open = Interval(low=left.low, low_closed=False, high=left.high, high_closed=False)
    right_open = Interval(low=right.low, low_closed=False, high=right.high, high_closed=False)
    return overlaps(left_open, right_open)


# --------------------------------------------------------------------------- #
# §7  判定前置链                                                              #
# --------------------------------------------------------------------------- #


def _compared_value(measurement: Measurement, spec: SpecItem) -> NumericValue | None:
    """被比较值：`compare_target` 决定用实测值还是已存在的报告值（F8 / §4.3）。"""
    if spec.compare_target is CompareTarget.REPORTED:
        return measurement.reported
    return measurement.numeric


def _missing_reason(measurement: Measurement, spec: SpecItem) -> str | None:
    """第 1 步：被比较值缺失。纸面空白 ≠ 0，且**不得**回退到另一 `compare_target`。

    `FORMULA` 是唯一例外：公式的输入是**变量环境**（§4.4 把它定为 FORMULA 变量的
    唯一入口，N-1 也明确 FORMULA 不消费 `reported`），照 §7 字面只查 `numeric` 会把
    一个只依赖变量的合法公式误判为「结果缺失」。故只查 `Measurement.variables` 非空。
    """
    kind = criterion_type(spec.criterion)
    if kind is JudgmentType.FORMULA:
        if not measurement.variables:
            return "FormulaCriterion 的公式没有变量环境（Measurement.variables 为空）"
        return None
    if kind in _TEXT_TYPES:
        if not normalize_token(measurement.raw_text):
            return "raw_text 归一化后为空"
        return None
    compared = _compared_value(measurement, spec)
    if compared is None:
        return f"compare_target={spec.compare_target.name} 对应的数值对象缺失"
    if compared.value is None:
        return f"数值对象存在但 value 为 None（原文 {compared.raw_text!r} 不可解析）"
    return None


def _convert_bound(
    value: Decimal,
    source: str | None,
    target: str | None,
    policy: JudgmentPolicy,
    *,
    toward: str,
) -> Decimal:
    """把区间**单个端点**从 `source` 换算到 `target`，按 `toward` 指定的方向舍入。

    只改当前上下文的 `rounding`、`prec` 沿用 :func:`deterministic_context` 钉好的那一档：
    换算与后续比较必须在**同一档精度**下发生，否则「换算出来的值」和「拿它去比的值」
    精度不同档，同一个读数会给出两种结论（与 D-A 同源）。

    调用前调用方已确认 `try_convert` 成功，故 `convert` 不会再抛 `UnitConversionError`。
    """
    with localcontext() as ctx:
        ctx.rounding = toward
        return convert(
            value, source, target, table=policy.unit_table, dimensions=policy.unit_dimensions
        )


def _convert_interval(
    interval: Interval,
    source: str | None,
    target: str | None,
    policy: JudgmentPolicy,
) -> Interval:
    """把实测区间换算到目标单位：**逐端点** `convert`，`low` 向下、`high` 向上。

    **为什么不是「取一个换算因子再整体乘」（第四轮 P1-1）**

    旧实现先算 `_unit_factor = convert(Decimal("1"), source, target)` 再
    `_rescale`（`low * factor` / `high * factor`）。这条路径把「换算」拆成了
    **先除后乘**：`convert(1, "a", "b")` 在 `{"a": 1, "b": 3}` 下是 `1 / 3`，
    一个**非终止小数**，任何有限 `prec` 下都只能「正确舍入到 `prec` 位」；
    再把它乘回读数：`3 × 0.3333333333333333333333333333 = 0.9999999999999999999999999999`。
    于是 `3 a`（精确等于 `1 b`）在严格边界 `< 1 b` 上被判 **`PASS`** —— 假放行。

    **把 `1/3` 的精度多开几位不能解决**：非终止小数无论开多少位都不精确，
    提高位数只是把「出错的门槛」往后挪，边界仍然可能在任意一位上翻向错误的一侧。
    要修的是**比较本身**。

    **本实现的正确性依据（三条）**

    1. **逐端点走 `convert`（先乘后除）**：`convert` 的实现是
       `value * factors[source] / factors[target]`（`src/domain/extraction/units.py`）。
       当 `factors[target]` 整除 `value * factors[source]` 时结果**精确** ——
       反例里 `3 × 1 / 3 = 1` 一位不差，严格边界因此落在正确的一侧。
    2. **除不尽时朝区间外侧舍入**：`low` 用 `ROUND_FLOOR`、`high` 用 `ROUND_CEILING`，
       于是 `floor(exact) ≤ exact ≤ ceil(exact)` —— 换算后的区间**包含**精确值，
       即**可能取值集合只会变大、绝不缩小**。结论因此只会更保守（可能退成
       `INDETERMINATE`），**不会把 `FAIL` 错成 `PASS`**。朝内舍入会缩小集合、
       正是假放行的来源。
    3. **负端点无需分支**：`ROUND_FLOOR` / `ROUND_CEILING` 是朝 `±∞` 舍入，
       与操作数符号无关，故 `-3 a → -1 b` 同样落在正确的一侧（旧实现在那里也是假放行）。

    **中间乘法是精确的**：`value * factors[source]` 需要的位数不超过
    「`value` 的位数 + 因子的位数」，而内核 `prec` 取
    ``span + widest_digits + PRECISION_GUARD``（:func:`_kernel_precision`），
    ``span`` ≥ 任一操作数的位数、``widest_digits`` ≥ 任一因子的位数 ⇒
    乘积**不会被舍**，唯一的舍入只发生在最后那次除法上，且按上面第 2 条朝外。

    **因子仍然由单位定义得出、不由读数反推**：`convert` 内部查 `policy.unit_table`，
    与「换算后读数 ÷ 原读数」那种取法无关，所以读数为 0 时不存在 `0/0` ——
    旧实现曾因用比值反推而在读数恰为 0 时**整段跳过缩放**
    （`0 cm ± 1 cm` 换算到 mm 后区间仍是 `[-1, 1]`、正确为 `[-10, 10]`），
    这个性质由本实现继续保证。

    无界端点（`low` / `high` 为 `None`）保持 `None`：限定符展开出的射线换算后仍是射线。
    """
    return Interval(
        low=(
            None
            if interval.low is None
            else _convert_bound(interval.low, source, target, policy, toward=ROUND_FLOOR)
        ),
        high=(
            None
            if interval.high is None
            else _convert_bound(interval.high, source, target, policy, toward=ROUND_CEILING)
        ),
        low_closed=interval.low_closed,
        high_closed=interval.high_closed,
    )


def _formula_environment(
    criterion: FormulaCriterion, measurement: Measurement
) -> Mapping[str, Decimal]:
    """FORMULA 的变量环境 = **声明** ∩ 供给（P1-1）。

    `FormulaCriterion.variables` 是这份标准自己登记的「本公式需要哪些变量」，它既是对
    外文档也是**作用域边界**。公式只能读它声明过的名字：调用方多塞进
    `Measurement.variables` 的键一律不可见 —— 否则「多给一个键」就能让公式悄悄改口径，
    而标准文本上根本看不出来（实测：表达式 `secret`、声明 `("x",)`、供给含
    `secret=2` ⇒ 旧实现算出 2 并判 `PASS`）。

    声明了却没供给 ⇒ 该名字不在环境里 ⇒ 求值器报 `FORMULA_UNKNOWN_VARIABLE`。这与
    「未声明」同码是刻意的：对判定而言两件事的事实相同 —— 这个变量不可用，
    于是**不产出结论**（fail-closed），而不是拿 0 或未定义值继续算。
    """
    supplied = measurement.variables
    return {name: supplied[name] for name in criterion.variables if name in supplied}


def evaluate(
    measurement: Measurement,
    spec: SpecItem,
    *,
    policy: JudgmentPolicy,
) -> Judgment:
    """§7 前置链 + §6 语义；顺序即规范，不可重排。

    缺标准**不**由本函数处理：那必须 **raise `SpecNotFoundError`** 阻断、不产出
    `Judgment`（F10 / §7.2），见 :func:`evaluate_or_raise`。

    本函数是**公开入口**：工作体在 :func:`_evaluate_impl`，跑在
    :func:`deterministic_context` 里，因此结论不受调用方的 `Decimal` 上下文影响（P1-4）。

    上下文的 `prec` **按当次参与算术的实际操作数推导**（D-A），不是取固定常数：
    输入几个有效数字、加减法要对齐多少位，内核就开到能容得下它们的档位，于是
    `1.0000000000000000000000000001` 这类读数一位都不会在算术那一刻被舍掉，
    `1 ± 1e-40` 这种「系数很窄、指数跨度很宽」的读数也不会把不确定度静默抹平。
    推导发生在**进上下文之前**（:func:`_audit_input_precision` 是纯结构遍历、不含算术），
    所以推导结果本身不受调用方 `prec` 影响；超过 :data:`INPUT_PRECISION_BOUND`
    （单个输入过宽）或 :data:`MAX_KERNEL_PRECISION`（本次运算需要的位数超出内核能力）
    时，会在产出任何结论**之前** raise :class:`InputPrecisionError`。
    """
    # 并集跨度只在**真的会做跨对象减法**的路径上开（第四轮）：`deviation` 与
    # `minor_band_severity` 的 `value - usl` / `lsl - value` 都只对 BilateralTolerance
    # 成立。其余路径（含 FORMULA —— 它的求值精度由 `policy.formula_precision` 声明）
    # 只做乘/除/比较，比较是精确的、不需要对齐位数；对它们取并集会误判成
    # 「内核处理不了」而阻断一次本来能判的判定。
    budget = _widen_budgets(
        _audit_input_precision(measurement, "measurement"),
        _audit_input_precision(spec, "spec"),
        _audit_input_precision(policy, "policy"),
        cross_objects=_subtracts_across_objects(spec.criterion),
    )
    with deterministic_context(_kernel_precision(budget)):
        return _evaluate_impl(measurement, spec, policy=policy)


def _evaluate_impl(
    measurement: Measurement,
    spec: SpecItem,
    *,
    policy: JudgmentPolicy,
) -> Judgment:
    """`evaluate` 的工作体（§7 前置链 + §6 语义的真正实现）。"""
    # --- 0：低置信未确认不得进入判定（AGENTS.md 硬规则 1 / FR-5 第 8 项门禁）
    if measurement.needs_review:
        return _not_judged(
            spec, policy, UNTRUSTED_VALUE_CODE, f"低置信未确认：{measurement.review_reasons}"
        )

    # --- 1：被比较值缺失（F8）
    missing = _missing_reason(measurement, spec)
    if missing is not None:
        return _not_judged(spec, policy, RESULT_MISSING, missing)

    compared = _compared_value(measurement, spec)

    # --- 2 / 2b：uncertainty 与限定符的组合（D-1 的 UNCERTAINTY_INVALID / N-2 的二选一）
    if compared is not None:
        block = uncertainty_block_code(compared)
        if block is not None:
            code = (
                UNCERTAINTY_INVALID if block == UNCERTAINTY_INVALID else QUALIFIER_WITH_UNCERTAINTY
            )
            return _not_judged(spec, policy, code, block)

    # --- 3：条件结构非法（V1–V9）
    defect = validate_criterion(spec.criterion)
    if defect is not None:
        return _not_judged(spec, policy, SPEC_INCOMPLETE, defect)

    kind = criterion_type(spec.criterion)
    criterion = spec.criterion

    # --- 4/5/6：只有**数值类**才构造实测区间并做单位换算。
    # 文本类（ENUM / BOOLEAN）的比较对象是归一化文本，既没有区间也没有单位。
    measured: Interval | None = None
    if kind in _TEXT_TYPES:
        measured = None
    elif kind is JudgmentType.FORMULA:
        # 公式求值早于单位换算：表达式里没有单位概念，结果视为已是标准单位
        #
        # **口径差异（两条路径故意不一样，不是疏漏）**：
        #
        # * **数值路径**（BILATERAL / UNILATERAL_* / RANGE / GRADE）—— 精度由
        #   :func:`_kernel_precision` 按实际操作数推导，并受
        #   :data:`INPUT_PRECISION_BOUND` 保护，保证「输入几个有效数字、结果就保留几个」。
        # * **FORMULA 路径** —— 求值精度由 `policy.formula_precision` 决定（a2 的契约，
        #   D-7）：它是策略显式声明的参数，调用方换来换去本来就该换结论，引擎无权替它放大。
        #   同一条 :data:`INPUT_PRECISION_BOUND` 仍然作用于**公式的入参**（变量值、
        #   表达式里的字面量由 `Decimal(源片段)` 构造、本身就是受审输入的一部分），
        #   所以「入参粗到内核保证不了」会阻断，而不是安静地少几位。
        #
        # **残余边界（说清楚它是什么）**：公式**结果**按 `policy.formula_precision`
        # 舍入是契约的一部分，不是缺陷 —— 调用方声明 28 位就只想要 28 位的口径。
        # 因此「入参完整、结果被舍到策略声明的精度」是**预期行为**；本路径在
        # `formula_precision` 偏小（小于入参位数）时**不**阻断，而是按声明的口径给出结果。
        # 想把公式算得更细，改 `policy.formula_precision`，那是一次含 digest 变更的策略变更。
        assert isinstance(criterion, FormulaCriterion)
        try:
            value = evaluate_expression(
                criterion.expression,
                _formula_environment(criterion, measurement),
                precision=policy.formula_precision,
            )
        except FormulaFailure as exc:
            return _not_judged(spec, policy, exc.code, exc.message)
        measured = Interval(low=value, low_closed=True, high=value, high_closed=True)
    else:
        interval = interval_of(compared) if compared is not None else None
        if interval is None:  # pragma: no cover - 第 2/2b 步已拦掉不可判定形态
            return _not_judged(spec, policy, RESULT_MISSING, "无法构造实测区间")
        measured = interval
        # --- 5 / 6：单位（禁止裸数值比较）
        if compared is not None and spec.unit is not None:
            read_value = compared.value
            assert read_value is not None  # 第 1 步已保证被比较值有值
            conversion = try_convert(
                read_value,
                compared.unit,
                spec.unit,
                table=policy.unit_table,
                dimensions=policy.unit_dimensions,
            )
            if conversion.not_validated:
                return _not_judged(spec, policy, UNIT_UNKNOWN, f"单位无法校验：{conversion.reason}")
            if not conversion.ok:
                # 单位已知但维度不同 = 真实缺陷 ⇒ FAIL，不是「不可判定」
                assert measured is not None
                return _fail(
                    spec,
                    policy,
                    measured,
                    UNIT_DIMENSION_CONFLICT,
                    f"维度冲突：{conversion.source} 与 {conversion.target} 不可比",
                )
            # 换算逐端点进行（`convert` = 先乘后除），因子仍取自单位定义、
            # 不由 `换算后读数 / 原读数` 反推（反推在读数 0 时是 0/0，旧实现因此
            # 整段跳过缩放，把 `0 cm ± 1 cm` 的 ±10 mm 区间当成 ±1 mm 用）。
            # 除不尽的端点朝区间外侧舍入 ⇒ 换算后区间**包含**精确值，
            # 可能取值集合只变大不缩小 ⇒ 不会把严格边界上的 FAIL 错成 PASS（第四轮 P1-1）。
            measured = _convert_interval(measured, compared.unit, spec.unit, policy)

    # --- 7：类型分派
    if kind is JudgmentType.ENUM:
        assert isinstance(criterion, EnumCriterion)
        result = evaluate_enum(
            measurement.raw_text, criterion.allowed, standard_kind=spec.standard_kind
        )
    elif kind is JudgmentType.BOOLEAN:
        assert isinstance(criterion, BooleanCriterion)
        result = evaluate_boolean(
            raw_text=measurement.raw_text,
            true_tokens=criterion.true_tokens,
            false_tokens=criterion.false_tokens,
            expected=criterion.expected,
            standard_kind=spec.standard_kind,
        )
    elif kind is JudgmentType.GRADE:
        assert isinstance(criterion, GradeCriterion)
        # 文本类的 `measured` 为 `None`；能走到这里的都是数值类
        assert measured is not None
        result = evaluate_grade(
            measured, criterion.bands, criterion.allowed, standard_kind=spec.standard_kind
        )
    else:
        assert measured is not None  # 数值类兜底（BILATERAL / UNILATERAL_* / RANGE）
        result = evaluate_numeric(measured, criterion, standard_kind=spec.standard_kind)

    return _assemble(spec, policy, measured, result)


def evaluate_or_raise(
    measurement: Measurement,
    specs: Sequence[SpecItem],
    *,
    item_code: str,
    standard_kind: StandardKind,
    policy: JudgmentPolicy,
) -> Judgment:
    """F10 的两条路径写死在一个函数里（§7.2）。

    * 0 条命中 ⇒ raise :class:`SpecNotFoundError`（`reason_code = SPEC_MISSING`），
      阻断，**不返回 `Judgment`**；
    * >1 条命中 ⇒ 同样 raise：同一 (检测项, 标准来源) 有多个 `SpecItem` 是数据损坏，
      不能「取第一条」蒙过去；
    * 唯一命中 ⇒ 交给 :func:`evaluate`。

    `model_id` / 检测日期不参与这里的过滤：`SpecItem` 结构上没有型号列，型号与日期的
    收敛由 :func:`versioning.select_spec_version` 负责 —— 先后两步，不是各管一半。
    """
    hits = tuple(
        item
        for item in specs
        if item.item_code == item_code and item.standard_kind is standard_kind
    )
    if not hits:
        raise SpecNotFoundError(
            model_id="",
            item_code=item_code,
            standard_kind=standard_kind,
            spec_version=None,
        )
    if len(hits) > 1:
        raise SpecNotFoundError(
            model_id="",
            item_code=item_code,
            standard_kind=standard_kind,
            spec_version="",
        )
    return evaluate(measurement, hits[0], policy=policy)


# --------------------------------------------------------------------------- #
# `Judgment` 组装                                                             #
# --------------------------------------------------------------------------- #


class _Bounds(NamedTuple):
    """审计列：名义值 / 偏离 / 上限 / 下限。"""

    nominal: Decimal | None
    deviation: Decimal | None
    usl: Decimal | None
    lsl: Decimal | None


def _bounds_of(spec: SpecItem, measured: Interval | None) -> _Bounds:
    """从 criterion 派生审计列；文本类判定的四列一律 `None`（不是 0）。"""
    criterion = spec.criterion
    nominal = usl = lsl = None
    if isinstance(criterion, BilateralTolerance) and criterion.nominal is not None:
        nominal = criterion.nominal
        if criterion.upper_deviation is not None:
            usl = nominal + criterion.upper_deviation
        if criterion.lower_deviation is not None:
            lsl = nominal - criterion.lower_deviation
    elif isinstance(criterion, UnilateralUpper):
        usl = criterion.usl
    elif isinstance(criterion, UnilateralLower):
        lsl = criterion.lsl
    deviation = None
    if (
        nominal is not None
        and measured is not None
        and measured.low is not None
        and measured.low == measured.high
    ):
        deviation = measured.low - nominal
    return _Bounds(nominal, deviation, usl, lsl)


def _exception_and_severity(
    result: EvaluationResult,
    *,
    is_ctq: bool,
    criterion: Criterion,
    measured: Interval | None,
    ratio: Decimal,
) -> tuple[ExceptionType | None, Severity]:
    """§6 归属表：PASS ⇒ OK/INFO；FAIL ⇒ CTQ 优先，其次 minor 带；其余按表。"""
    exception_type, severity = exception_profile(result.status, result.reason_code)
    if result.status is RuleStatus.FAIL:
        if is_ctq:
            return ExceptionType.CRITICAL_CTQ, Severity.CRITICAL
        severity = severity_for_fail(measured=measured, criterion=criterion, ratio=ratio)
        if severity is Severity.MINOR:
            return ExceptionType.MINOR_DEVIATION, severity
        return ExceptionType.MAJOR_DEVIATION, severity
    return exception_type, severity


def _assemble(
    spec: SpecItem,
    policy: JudgmentPolicy,
    measured: Interval | None,
    result: EvaluationResult,
) -> Judgment:
    bounds = _bounds_of(spec, measured)
    exception_type, severity = _exception_and_severity(
        result,
        is_ctq=spec.is_ctq,
        criterion=spec.criterion,
        measured=measured,
        ratio=policy.minor_band_width_ratio,
    )
    return Judgment(
        spec_item_id=spec.spec_item_id,
        spec_version=spec.spec_version,
        policy_version=policy_digest(policy),
        standard_kind=spec.standard_kind,
        compare_target=spec.compare_target,
        judgment_type=criterion_type(spec.criterion),
        is_ctq=spec.is_ctq,
        status=result.status,
        measured=measured.low if (measured is not None and measured.low == measured.high) else None,
        measured_interval=measured,
        allowed_interval=allowed_interval(spec.criterion),
        nominal=bounds.nominal,
        deviation=bounds.deviation,
        usl=bounds.usl,
        lsl=bounds.lsl,
        exception_type=exception_type,
        severity=severity,
        reason_code=result.reason_code,
        reason=result.reason,
    )


def _not_judged(spec: SpecItem, policy: JudgmentPolicy, code: str, reason: str) -> Judgment:
    """`NOT_JUDGED` 的统一出口：`exception_type` 按 §6 归属表从 `reason_code` 推出（可为空）。"""
    return Judgment(
        spec_item_id=spec.spec_item_id,
        spec_version=spec.spec_version,
        # 结论未产生也照实记 policy：rejudge 要能定位「当时算用的是哪套规则参数」
        policy_version=policy_digest(policy),
        standard_kind=spec.standard_kind,
        compare_target=spec.compare_target,
        judgment_type=criterion_type(spec.criterion),
        is_ctq=spec.is_ctq,
        status=RuleStatus.NOT_JUDGED,
        measured=None,
        measured_interval=None,
        allowed_interval=allowed_interval(spec.criterion),
        nominal=None,
        deviation=None,
        usl=None,
        lsl=None,
        exception_type=not_judged_exception(code),
        severity=Severity.INFO,
        reason_code=code,
        reason=reason,
    )


def _fail(
    spec: SpecItem,
    policy: JudgmentPolicy,
    measured: Interval,
    code: str,
    reason: str,
) -> Judgment:
    """`FAIL` 的统一出口（§7 第 6 步的维度冲突专用：表内 `UNIT_MISMATCH` / `MAJOR`）。"""
    if spec.is_ctq:
        exception_type = ExceptionType.CRITICAL_CTQ
        severity = Severity.CRITICAL
    else:
        exception_type = ExceptionType.UNIT_MISMATCH
        severity = Severity.MAJOR
    return Judgment(
        spec_item_id=spec.spec_item_id,
        spec_version=spec.spec_version,
        policy_version=policy_digest(policy),
        standard_kind=spec.standard_kind,
        compare_target=spec.compare_target,
        judgment_type=criterion_type(spec.criterion),
        is_ctq=spec.is_ctq,
        status=RuleStatus.FAIL,
        measured=measured.low if (measured is not None and measured.low == measured.high) else None,
        measured_interval=measured,
        allowed_interval=allowed_interval(spec.criterion),
        nominal=None,
        deviation=None,
        usl=None,
        lsl=None,
        exception_type=exception_type,
        severity=severity,
        reason_code=code,
        reason=reason,
    )


# --------------------------------------------------------------------------- #
# §11  聚合（两列）                                                           #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class RecordJudgment:
    """记录级聚合：**两列**（D-9）。`quality_status` 是事实，`workflow_status` 是处置。"""

    quality_status: QualityStatus
    workflow_status: WorkflowStatus
    judgments: tuple[Judgment, ...]
    ctq_veto: bool
    reason_code: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class BatchJudgment:
    """批次级聚合：**两列**，与 :class:`RecordJudgment` 同一套算法（D-9）。"""

    quality_status: QualityStatus
    workflow_status: WorkflowStatus
    records: tuple[RecordJudgment, ...]
    ctq_veto: bool
    reason_code: str | None
    reason: str


def rollup_record(judgments: Sequence[Judgment], *, duplicate: bool = False) -> RecordJudgment:
    """§11.1：记录级两列聚合。空输入 ⇒ 两列 `NOT_JUDGED`，**不得** `PASS`。"""
    judgments = tuple(judgments)
    ctq_veto = any(item.is_ctq and item.status is RuleStatus.FAIL for item in judgments)
    if duplicate:
        # 重复录入本身就要转复核，与其中各项的结论无关
        return RecordJudgment(
            QualityStatus.FAIL,
            WorkflowStatus.PENDING_REVIEW,
            judgments,
            ctq_veto,
            DUPLICATE_RECORD,
            "重复录入，转人工复核",
        )
    if RuleStatus.FAIL in {item.status for item in judgments}:
        failing = next(item for item in judgments if item.status is RuleStatus.FAIL)
        return RecordJudgment(
            QualityStatus.FAIL,
            WorkflowStatus.PENDING_REVIEW,
            judgments,
            ctq_veto,
            failing.reason_code,
            failing.reason,
        )
    if RuleStatus.INDETERMINATE in {item.status for item in judgments}:
        return RecordJudgment(
            QualityStatus.NOT_JUDGED,
            WorkflowStatus.PENDING_REVIEW,
            judgments,
            ctq_veto,
            None,
            "存在无法判定项，需人工确认",
        )
    if RuleStatus.NOT_JUDGED in {item.status for item in judgments}:
        return RecordJudgment(
            QualityStatus.NOT_JUDGED,
            WorkflowStatus.NOT_JUDGED,
            judgments,
            ctq_veto,
            None,
            "判定未完成",
        )
    if not judgments:
        return RecordJudgment(
            QualityStatus.NOT_JUDGED,
            WorkflowStatus.NOT_JUDGED,
            (),
            False,
            None,
            "无判定结果",
        )
    return RecordJudgment(
        QualityStatus.PASS,
        WorkflowStatus.PASS,
        judgments,
        False,
        None,
        "全部判定合格",
    )


def rollup_batch(records: Sequence[RecordJudgment]) -> BatchJudgment:
    """§11.2：批次级两列聚合。空输入 ⇒ 两列 `NOT_JUDGED`，**不得** `PASS`。"""
    records = tuple(records)
    if any(record.quality_status is QualityStatus.FAIL for record in records):
        failing = next(record for record in records if record.quality_status is QualityStatus.FAIL)
        # 原因**沿用记录层自己的两列**（P1-7），不从 `record.judgments` 里重算：
        # 重算会丢掉记录层结论。实测：`rollup_record(duplicate=True)` 给出
        # `FAIL / duplicate_record / 重复录入，转人工复核`，而重算只看各项 status ——
        # 重复记录里那一项是 PASS，于是批次层回填 `None / "全部判定合格"`，
        # 一条明确标了「重复录入、转人工复核」的记录在批次汇总里变成说不清原因的合格批。
        return BatchJudgment(
            QualityStatus.FAIL,
            WorkflowStatus.PENDING_REVIEW,
            records,
            any(record.ctq_veto for record in records),
            failing.reason_code,
            failing.reason,
        )
    if any(record.workflow_status is WorkflowStatus.PENDING_REVIEW for record in records):
        return BatchJudgment(
            QualityStatus.NOT_JUDGED,
            WorkflowStatus.PENDING_REVIEW,
            records,
            any(record.ctq_veto for record in records),
            None,
            "存在待复核记录",
        )
    if any(record.workflow_status is WorkflowStatus.NOT_JUDGED for record in records):
        return BatchJudgment(
            QualityStatus.NOT_JUDGED,
            WorkflowStatus.NOT_JUDGED,
            records,
            any(record.ctq_veto for record in records),
            None,
            "存在判定未完成的记录",
        )
    if not records:
        return BatchJudgment(
            QualityStatus.NOT_JUDGED,
            WorkflowStatus.NOT_JUDGED,
            (),
            False,
            None,
            "无判定结果",
        )
    return BatchJudgment(
        QualityStatus.PASS,
        WorkflowStatus.PASS,
        records,
        False,
        None,
        "全部记录合格",
    )


__all__: tuple[str, ...] = (
    "BatchJudgment",
    "RecordJudgment",
    "evaluate",
    "evaluate_or_raise",
    "rollup_batch",
    "rollup_record",
    "validate_criterion",
)
