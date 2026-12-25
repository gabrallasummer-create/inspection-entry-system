"""限定符区间代数：把 `NumericValue + Qualifier` 转成数学区间，并做集合关系判定。

**不复用** `validation.py` 的私有 `_is_plain_scalar`，**不修改** M3 代码；
只用 `Decimal` 与显式开闭标志，**全程无 float**，`None` 表示无穷
（禁用 `float("-inf")` / `Decimal("Infinity")`）。

集合关系（§5）：

    实测区间 ⊆ 允许区间      → PASS
    实测区间 ∩ 允许区间 = ∅  → FAIL
    其余                     → INDETERMINATE
"""

from __future__ import annotations

from decimal import Decimal

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment.types import (
    QUALIFIER_WITH_UNCERTAINTY,
    UNCERTAINTY_INVALID,
    Interval,
)

__all__: tuple[str, ...] = ()


def uncertainty_block_code(value: NumericValue) -> str | None:
    """限定符 / 不确定度组合的阻断码（D-1 / F8 / N-2），`None` 表示可构造区间。

    顺序即规范：`UNCERTAINTY_INVALID` 与 `QUALIFIER_WITH_UNCERTAINTY` 是**两个不同事实**，
    判定优先前者（后者里 uncertainty 本身可能完全合法，只是规则未定义组合语义）。
    """
    if value.uncertainty_invalid or (value.uncertainty is not None and value.uncertainty < 0):
        return UNCERTAINTY_INVALID
    if value.qualifier is not Qualifier.NONE and value.uncertainty is not None:
        return QUALIFIER_WITH_UNCERTAINTY
    return None


def interval_of(value: NumericValue) -> Interval | None:
    """把实测展开成区间；返回 `None` 表示「不该构造区间」（前置链会给具体 reason_code）。

    | 形态 | 区间 |
    |---|---|
    | `qualifier=NONE`、`uncertainty=None` | `[v, v]`（点区间，唯一能算超出量的形态） |
    | `qualifier=NONE`、`uncertainty=u>0` | `[v-u, v+u]` |
    | `qualifier≠NONE`、`uncertainty=None` | 半无限区间： |

    限定符四态分别对应 `<` ⇒ `(-∞,v)`、`≤` ⇒ `(-∞,v]`、`>` ⇒ `(v,+∞)`、
    `≥` ⇒ `[v,+∞)`（开闭承接限定符自身的严格性）。
    """
    if uncertainty_block_code(value) is not None:
        return None
    point = value.value
    if point is None:
        return None
    uncertainty = value.uncertainty
    if value.qualifier is Qualifier.NONE:
        if uncertainty is None or uncertainty == 0:
            return Interval(low=point, low_closed=True, high=point, high_closed=True)
        return Interval(
            low=point - uncertainty,
            low_closed=True,
            high=point + uncertainty,
            high_closed=True,
        )
    if value.qualifier is Qualifier.LT:
        return Interval(low=None, low_closed=False, high=point, high_closed=False)
    if value.qualifier is Qualifier.LE:
        return Interval(low=None, low_closed=False, high=point, high_closed=True)
    if value.qualifier is Qualifier.GT:
        return Interval(low=point, low_closed=False, high=None, high_closed=False)
    if value.qualifier is Qualifier.GE:
        return Interval(low=point, low_closed=True, high=None, high_closed=False)
    return None  # pragma: no cover - Qualifier 只有 5 值


def _lower_span(a: Interval, b: Interval) -> tuple[Decimal | None, bool]:
    """取两条区间的**更紧下界**（含开闭标志）。

    相等值处必须取 `and` 而非 `or`：交集的下界要同时落在 `a` 与 `b` 内，
    任一侧开 ⇒ 交集的该端就开。用 `or` 会得到「a、b 都不含端点却判成含」的假交集，
    使点区间 `[10,10]` 对 `(10,+∞)` 被误判为相交（数学上为空集，应 FAIL）。
    """
    if b.low is None:
        return a.low, a.low_closed
    if a.low is None:
        return b.low, b.low_closed
    if a.low > b.low:
        return a.low, a.low_closed
    if b.low > a.low:
        return b.low, b.low_closed
    return a.low, (a.low_closed and b.low_closed)


def _upper_span(a: Interval, b: Interval) -> tuple[Decimal | None, bool]:
    """取两条区间的**更紧上界**（含开闭标志），理由同 `_lower_span` 的 `and`。"""
    if b.high is None:
        return a.high, a.high_closed
    if a.high is None:
        return b.high, b.high_closed
    if a.high < b.high:
        return a.high, a.high_closed
    if b.high < a.high:
        return b.high, b.high_closed
    return a.high, (a.high_closed and b.high_closed)


def _lower_ok(
    outer_low: Decimal | None, outer_closed: bool, inner_low: Decimal, inner_closed: bool
) -> bool:
    """`outer` 的下界不高于 `inner` 的下界。

    相等处判据是 `not (inner_closed and not outer_closed)`：只有「inner 含端点
    且 outer 不含」才算越界（实例 4：`≤0.05` 对 `<0.05` ⇒ INDETERMINATE）；
    两侧同开时按自反性必须成立（实例 5：`<0.05` 对 `<0.05` ⇒ PASS），
    只回 `outer_closed` 会连自反性一起丢掉。
    """
    if outer_low is None:
        return True  # 下界 -∞
    if outer_low == inner_low:
        return not (inner_closed and not outer_closed)
    return outer_low < inner_low


def _upper_ok(
    outer_high: Decimal | None, outer_closed: bool, inner_high: Decimal, inner_closed: bool
) -> bool:
    """`outer` 的上界不低于 `inner` 的上界，判据与 `_lower_ok` 对称。"""
    if outer_high is None:
        return True  # 上界 +∞
    if outer_high == inner_high:
        return not (inner_closed and not outer_closed)
    return outer_high > inner_high


def is_subset(inner: Interval, outer: Interval) -> bool:
    """`inner ⊆ outer`。下界：outer.

    lower 必须不高于 inner lower（相等时 outer 必须闭合）；上界同理。
    """
    if inner.low is None:
        if outer.low is not None:
            return False
    elif not _lower_ok(outer.low, outer.low_closed, inner.low, inner.low_closed):
        return False
    if inner.high is None:
        if outer.high is not None:
            return False
    elif not _upper_ok(outer.high, outer.high_closed, inner.high, inner.high_closed):
        return False
    return True


def is_disjoint(a: Interval, b: Interval) -> bool:
    """`a ∩ b = ∅`。两条区间的更紧下界 / 上界若「空集」，则不相交。"""
    low, low_closed = _lower_span(a, b)
    high, high_closed = _upper_span(a, b)
    if low is None:
        return False  # 下界为 -∞：只要上界存在就必相交
    if high is None:
        return False  # 上界为 +∞：只要下界存在就必相交
    if low < high:
        return False
    if low > high:
        return True
    return not (low_closed and high_closed)  # 只剩单点，且至少一侧开 ⇒ 空集


def overlaps(a: Interval, b: Interval) -> bool:
    """相交非空（`not is_disjoint`），导出仅供测试/审计用，判定走 `is_subset` / `is_disjoint` 三分。

    判定语义（`classify`）只依赖 `is_subset` / `is_disjoint`；
    本函数仅作为审计/测试的语义自证入口保留。
    """
    return not is_disjoint(a, b)


def classify(measured: Interval, allowed: Interval) -> bool | None:
    """集合关系三分：`True` = PASS，`False` = FAIL，`None` = INDETERMINATE。"""
    if is_subset(measured, allowed):
        return True
    if is_disjoint(measured, allowed):
        return False
    return None
