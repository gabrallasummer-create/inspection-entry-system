"""M4-a1 判定引擎纯函数内核 —— 数据契约。

纯 domain：**零 IO、零配置读取、零时钟、零新依赖**；只依赖 `src.domain.extraction`
已有的值对象（`NumericValue` / `Qualifier`）。

风格照本仓既有约定：`@dataclass(frozen=True, slots=True)`；枚举用 `class X(Enum)`
且价值为字符串（**不**继承 `str`）；阈值 / 换算表一律注入。
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from hashlib import sha256
from types import MappingProxyType

from src.domain.extraction.types import NumericValue

__all__: tuple[str, ...] = ()


# --------------------------------------------------------------------------- #
# 枚举                                                                         #
# --------------------------------------------------------------------------- #


class JudgmentType(Enum):
    """判定类型（8 值，与规格书 FR-4 一一对应）。"""

    BILATERAL_TOLERANCE = "bilateral_tolerance"
    UNILATERAL_UPPER = "unilateral_upper"
    UNILATERAL_LOWER = "unilateral_lower"
    RANGE = "range"
    ENUM = "enum"
    GRADE = "grade"
    BOOLEAN = "boolean"
    FORMULA = "formula"


class StandardKind(Enum):
    """客户标准 / 内控标准（同一 `spec_version` 内区分，不拆两套版本链）。"""

    CUSTOMER = "customer"
    INTERNAL = "internal"


class CompareTarget(Enum):
    """被比较值属于哪一类（**不**描述「从哪个字段读」）。"""

    MEASURED = "measured"
    REPORTED = "reported"


class RuleStatus(Enum):
    """规则层四值：**规则事实**。"""

    PASS = "pass"
    FAIL = "fail"
    INDETERMINATE = "indeterminate"
    NOT_JUDGED = "not_judged"


class QualityStatus(Enum):
    """业务层，**客观质量**（事实层）。"""

    PASS = "pass"  # 全项明确满足
    FAIL = "fail"  # 至少一项明确 FAIL
    NOT_JUDGED = "not_judged"  # 无明确 FAIL，但存在 NOT_JUDGED / INDETERMINATE


class WorkflowStatus(Enum):
    """业务层，**工作流处置**（处置层）。与 `QualityStatus` 两列，不可互相推导。"""

    PASS = "pass"  # 可直接放行
    PENDING_REVIEW = "pending_review"
    NOT_JUDGED = "not_judged"  # 判定未完成，**不是**「待复核」


class Severity(Enum):
    INFO = "info"
    MINOR = "minor"
    MAJOR = "major"
    CRITICAL = "critical"


class ExceptionType(Enum):
    """异常分类（9 值，含 `OK`）。不变量：`RuleStatus.PASS <=> exception_type is OK`。"""

    OK = "ok"
    MINOR_DEVIATION = "minor_deviation"
    MAJOR_DEVIATION = "major_deviation"
    CRITICAL_CTQ = "critical_ctq"
    MISSING = "missing"
    UNIT_MISMATCH = "unit_mismatch"
    UNTRUSTED_VALUE = "untrusted_value"
    DUPLICATE = "duplicate"
    SPEC_NOT_FOUND = "spec_not_found"


# --------------------------------------------------------------------------- #
# reason_code（20 个：用户裁定 8 + 本单新增 12）                                 #
# --------------------------------------------------------------------------- #

RESULT_MISSING = "result_missing"
SPEC_MISSING = "spec_missing"
SPEC_INCOMPLETE = "spec_incomplete"
SPEC_VERSION_NOT_FOUND = "spec_version_not_found"
SPEC_VERSION_AMBIGUOUS = "spec_version_ambiguous"
QUALIFIER_INDETERMINATE = "qualifier_indeterminate"
CUSTOMER_LIMIT_VIOLATED = "customer_limit_violated"
INTERNAL_LIMIT_VIOLATED = "internal_limit_violated"
UNIT_UNKNOWN = "unit_unknown"
UNIT_DIMENSION_CONFLICT = "unit_dimension_conflict"
UNTRUSTED_VALUE_CODE = "untrusted_value"
VALUE_UNRECOGNIZED = "value_unrecognized"
GRADE_BAND_AMBIGUOUS = "grade_band_ambiguous"
FORMULA_INVALID_EXPRESSION = "formula_invalid_expression"
FORMULA_DISALLOWED_NODE = "formula_disallowed_node"
FORMULA_UNKNOWN_VARIABLE = "formula_unknown_variable"
FORMULA_NOT_FINITE = "formula_not_finite"
DUPLICATE_RECORD = "duplicate_record"
UNCERTAINTY_INVALID = "uncertainty_invalid"
QUALIFIER_WITH_UNCERTAINTY = "qualifier_with_uncertainty"

#: 封闭导出：供测试断言「无未登记 reason_code 泄漏」。
REASON_CODES: tuple[str, ...] = (
    # —— 用户裁定 8 个 ——
    RESULT_MISSING,
    SPEC_MISSING,
    SPEC_INCOMPLETE,
    SPEC_VERSION_NOT_FOUND,
    SPEC_VERSION_AMBIGUOUS,
    QUALIFIER_INDETERMINATE,
    CUSTOMER_LIMIT_VIOLATED,
    INTERNAL_LIMIT_VIOLATED,
    # —— 本单新增 12 个 ——
    UNIT_UNKNOWN,
    UNIT_DIMENSION_CONFLICT,
    UNTRUSTED_VALUE_CODE,
    VALUE_UNRECOGNIZED,
    GRADE_BAND_AMBIGUOUS,
    FORMULA_INVALID_EXPRESSION,
    FORMULA_DISALLOWED_NODE,
    FORMULA_UNKNOWN_VARIABLE,
    FORMULA_NOT_FINITE,
    DUPLICATE_RECORD,
    UNCERTAINTY_INVALID,
    QUALIFIER_WITH_UNCERTAINTY,
)


def normalize_token(text: str) -> str:
    """文本归一化（N1–N2，ENUM / BOOLEAN **共用同一份**，不得各写一份）。

    NFKC 完成全角→半角，`strip()` 去空白，`casefold()` 定大小写。
    用 `casefold()` 而非 `lower()`：`casefold` 是专为无大小写比较设计的更激进变换。
    """
    return unicodedata.normalize("NFKC", text).strip().casefold()


# --------------------------------------------------------------------------- #
# 区间 / 带                                                                    #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Interval:
    """数学区间。`low=None` / `high=None` 表示 ±∞（不用 `Decimal("Infinity")`，不用 float）。"""

    low: Decimal | None = None  # None ⇒ -∞
    low_closed: bool = True
    high: Decimal | None = None  # None ⇒ +∞
    high_closed: bool = True


#: 内部规范化形态（`BilateralTolerance` / `UnilateralUpper` / `UnilateralLower` /
#: `RangeCriterion` / `FormulaCriterion.allowed` 都归约到它，使比较逻辑只有一份）。
NumericBand = Interval


@dataclass(frozen=True, slots=True)
class GradeBand:
    """外观等级带。"""

    grade: str
    low: Decimal | None = None
    low_closed: bool = True
    high: Decimal | None = None
    high_closed: bool = True


# --------------------------------------------------------------------------- #
# 输入投影                                                                     #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Measurement:
    """judgment 面向的输入投影（不复用 `ExtractedField` 本体：不带 bbox/provider 证据字段）。"""

    field_name: str
    raw_text: str
    numeric: NumericValue | None = None  # 实测值（MEASURED）
    # 已存在的外部/文档报告值（REPORTED）；仅供非 FORMULA criterion 使用。
    # FORMULA 只在 domain 内计算一次、**不消费**本字段（N-1）。
    reported: NumericValue | None = None
    # FORMULA 变量环境（唯一入口）。不可变默认值须走 default_factory，
    # 不能写 `MappingProxyType({})` 字面量（frozen dataclass 会拒 mutable default）。
    variables: Mapping[str, Decimal] = field(default_factory=lambda: MappingProxyType({}))
    needs_review: bool = False
    review_reasons: tuple[str, ...] = ()


# --------------------------------------------------------------------------- #
# 判定条件：8 个类型，一类型一 dataclass（闭合联合，不是宽可空结构）             #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class BilateralTolerance:
    """双边公差：偏差均为**非负幅值**（magnitude），`usl = nominal + upper_deviation`。

    三项一律可为 `None`（= 标准未填写该要素）。`None` 不是「0」：由
    `engine.validate_criterion` 的 V1-b 归为 `SPEC_INCOMPLETE`，判定路径上**不会**出现
    拿 `None` 当 0 继续算的情况（§7「不允许任何一步用默认值继续算」）。
    """

    nominal: Decimal | None = None
    upper_deviation: Decimal | None = None
    lower_deviation: Decimal | None = None


@dataclass(frozen=True, slots=True)
class UnilateralUpper:
    """单边上限；`usl=None` = 标准未填写 ⇒ V9 ⇒ `SPEC_INCOMPLETE`，而非「无上限」。"""

    usl: Decimal | None = None
    closed: bool = True


@dataclass(frozen=True, slots=True)
class UnilateralLower:
    """单边下限；`lsl=None` = 标准未填写 ⇒ V9 ⇒ `SPEC_INCOMPLETE`，而非「无下限」。"""

    lsl: Decimal | None = None
    closed: bool = True


@dataclass(frozen=True, slots=True)
class RangeCriterion:
    """区间；`low_closed` / `high_closed` 承载「无比较符号的区间包含两端」。"""

    low: Decimal | None = None
    low_closed: bool = True
    high: Decimal | None = None
    high_closed: bool = True


@dataclass(frozen=True, slots=True)
class EnumCriterion:
    allowed: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class GradeCriterion:
    bands: tuple[GradeBand, ...] = ()
    allowed: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BooleanCriterion:
    true_tokens: tuple[str, ...] = ()
    false_tokens: tuple[str, ...] = ()
    expected: bool = False


@dataclass(frozen=True, slots=True)
class FormulaCriterion:
    expression: str = ""
    variables: tuple[str, ...] = ()  # 声明：该公式需要哪些变量
    allowed: Interval = Interval()


# 闭合联合：8 个 criterion 无兜底（`criterion_type` 遇未登记类型 raise TypeError）。
Criterion = (
    BilateralTolerance
    | UnilateralUpper
    | UnilateralLower
    | RangeCriterion
    | EnumCriterion
    | GradeCriterion
    | BooleanCriterion
    | FormulaCriterion
)

_CRITERION_TYPES: dict[type, JudgmentType] = {
    BilateralTolerance: JudgmentType.BILATERAL_TOLERANCE,
    UnilateralUpper: JudgmentType.UNILATERAL_UPPER,
    UnilateralLower: JudgmentType.UNILATERAL_LOWER,
    RangeCriterion: JudgmentType.RANGE,
    EnumCriterion: JudgmentType.ENUM,
    GradeCriterion: JudgmentType.GRADE,
    BooleanCriterion: JudgmentType.BOOLEAN,
    FormulaCriterion: JudgmentType.FORMULA,
}


def criterion_type(criterion: Criterion) -> JudgmentType:
    """闭合映射：条件类型 → 判定类型，**无兜底默认**。"""
    mapped = _CRITERION_TYPES.get(type(criterion))
    if mapped is None:  # pragma: no cover - 闭合联合，不可达
        raise TypeError(f"unknown criterion type: {type(criterion)!r}")
    return mapped


# --------------------------------------------------------------------------- #
# 标准项 / 判定结果                                                            #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class SpecItem:
    spec_item_id: str
    spec_version: str
    standard_kind: StandardKind
    item_code: str
    item_name: str
    unit: str | None
    is_ctq: bool
    compare_target: CompareTarget
    criterion: Criterion


@dataclass(frozen=True, slots=True)
class Judgment:
    """判定输出。"""

    spec_item_id: str
    spec_version: str  # 必须记录，用于历史回溯
    policy_version: str  # 内容派生（policy_digest），不是入参
    standard_kind: StandardKind
    compare_target: CompareTarget
    judgment_type: JudgmentType
    is_ctq: bool
    status: RuleStatus
    measured: Decimal | None
    measured_interval: Interval | None
    allowed_interval: Interval | None
    nominal: Decimal | None
    deviation: Decimal | None  # measured - nominal
    usl: Decimal | None
    lsl: Decimal | None
    exception_type: ExceptionType | None
    severity: Severity
    reason_code: str | None  # PASS 时为 None
    reason: str


class SpecNotFoundError(Exception):
    """**缺标准**必须阻断（F10 / PLAN 对 M4 的原文要求），不返回 `Judgment`。

    `reason_code = SPEC_MISSING` 是本**异常**的属性，不是 `Judgment.reason_code` 的取值，
    两者不再共用一列。
    """

    def __init__(
        self,
        *,
        model_id: str,
        item_code: str,
        standard_kind: StandardKind,
        spec_version: str | None,
    ) -> None:
        self.model_id = model_id
        self.item_code = item_code
        self.standard_kind = standard_kind
        self.spec_version = spec_version
        self.reason_code = SPEC_MISSING
        shown = spec_version if spec_version is not None else "<any>"
        super().__init__(
            f"no SpecItem for model_id={model_id!r} item_code={item_code!r} "
            f"standard_kind={standard_kind.value!r} spec_version={shown!r}"
        )


# --------------------------------------------------------------------------- #
# policy：会改变判定结果的四项全部必填、无默认；身份由内容派生                   #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class JudgmentPolicy:
    """判定策略快照。

    **没有** `version` / `label` 字段（v3 按裁定删除）：「标签与内容脱钩」在结构上不可能。
    """

    minor_band_width_ratio: Decimal
    formula_precision: int
    unit_table: Mapping[str, Decimal] | None
    unit_dimensions: Mapping[str, str] | None


def _render_mapping(name: str, mapping: Mapping[str, object] | None) -> str:
    """把一个「可为空」的映射渲染成规范串；`None` / 空 / 非空**三态互不相同**。

    `None` 与 `{}` 是**两种事实**，不能编成同一个串（P1-3）：`unit_table=None`
    表示调用方没有注入换算表，`unit_table={}` 表示调用方明确声明「没有任何已知单位」。
    两者判定结果实测不同（前者走内置定义 ⇒ 可校验，后者 ⇒ `unit_unknown`），
    身份却曾经相同 —— rejudge 会把两套语义不同的策略当成同一套，历史结论对不上
    当时真正生效的参数。

    非空形态带**条目数前缀**，每条再带**长度前缀**。

    **本条编码是第二轮返修改的**（复核方第二轮点出的 P1-3 残留缺陷）。先后两段事实如下，
    必须连着读：

    * *第一段*（本文件此前的一版）：逐行 `k=v`。当时的实测更正写的是「键含 `=` / 换行时
      两条不同的表**不会**拼出同一个串（穷举 576 张表、0 碰撞）」。这个结论**只在那个
      枚举空间内成立** —— 它枚举的是**键**维度。第二轮复核给了**值**维度的反例，实测成立：

          A = {"mm": "length\\num=length", "zz": "mass"}
          B = {"mm": "length",           "um": "length\\nzz=mass"}
          digest(A) == digest(B)   # 两者逐字节相同

      机制：A 里 `mm` 的**值**含换行，值里的换行把正文多切出一行、看起来像一条新的
      `k=v`，于是 A 的 `mm=length` + `um=length` + `zz=mass` 与 B 的三行正文**逐字相同**。
      两张表语义不同（同一个 `mm→zz` 判定在 A 下是 `FAIL / unit_dimension_conflict`、
      在 B 下是 `NOT_JUDGED / unit_unknown`），身份却相同 —— rejudge 会把两套策略当成
      同一套，历史结论对不上当时真正生效的参数。

    * *第二段*（现行）：每条写成 ``<键长度>:<键>=<值长度>:<值>``。
      长度前缀让「键到哪结束、值到哪结束」由**读方按长度精确切分**，不再依赖 `=` 或
      `\n` 这两个字符承担分隔符的语义；换行、`=`、空串、任意顺序的键都不再能互相伪造。
      读法：从行首读整数取键，跳过 `=`，再读整数取值。

      两个长度**都取渲染文本的字数**（`len(str(...))`），不是「有效数字位数」：
      * 一、C 加速的 `decimal.Decimal` **没有** `__len__`（只有纯 Python 的 `_pydecimal`
        才有），直接 `len(Decimal(...))` 抛 `TypeError` —— 本文件第一版就踩在这个坑上；
      * 二、取字数才能**按长度切片**把值原样读回来；取位数则读方拿着一个和文本长度
        对不上的数，切不出原文，前缀就只剩装饰作用。

    `None` ⟘ `{}` 的区分**未变**（第二轮没有改它，它仍然互斥）。

    **代价（必须与收益一起读，不能只看收益）**：
    1. 加长度前缀后，**所有非空表的 `policy_digest` 与两版之前都不同**（与 P1-3 那次
       一样），历史 `Judgment.policy_version` **无法**用现行算法重新推导 —— 这是已知的、
       有意为之的代价，不是疏漏；
    2. 「键序无关」（`sorted(mapping)`）这条既有不变量**没有**被本条改动影响，排序与
       条目数前缀逐字未动。
    """
    if mapping is None:
        return f"{name}=<none>"
    if not mapping:
        return f"{name}=<empty>"
    entries = "\n".join(
        f"{len(key)}:{key}={len(str(mapping[key]))}:{mapping[key]}" for key in sorted(mapping)
    )
    return f"{name}={len(mapping)}\n{entries}"


def _render_params_digest(policy: JudgmentPolicy) -> str:
    """规范化串：固定行序 + `key=value` + `\\n` 连接（照 M3-b1 `render_params_digest` 先例）。"""
    return "\n".join(
        (
            f"minor_band_width_ratio={policy.minor_band_width_ratio}",
            f"formula_precision={policy.formula_precision}",
            _render_mapping("unit_table", policy.unit_table),
            _render_mapping("unit_dimensions", policy.unit_dimensions),
        )
    )


def policy_digest(policy: JudgmentPolicy) -> str:
    """内容派生的身份：SHA-256 hex（P3）。键序变化而内容相同 ⇒ digest 不变。"""
    return sha256(_render_params_digest(policy).encode("utf-8")).hexdigest()
