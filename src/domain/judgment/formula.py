"""FORMULA 安全求值器（自研 AST 白名单，`AGENTS.md:56` 禁新增依赖、`:44` 禁 `eval`/`exec`）。

白名单是**真实 `ast` 类名**（12 个），遍历时遇不在名单内的节点即拒绝——新增节点类型
默认被拒，而不是默认放行。

    Expression / BinOp / UnaryOp                    根 / 运算
    Name（ctx 必须恰为 Load）/ Constant             操作数
    Add / Sub / Mult / Div                          二元算子
    UAdd / USub                                     一元算子
    Load                                            上下文

`Constant` 的类型契约（v3 补全）：

    C1 仅接受 int / float；**先显式排除 bool**（bool 是 int 子类）
    C2 取源文本后必须能被 `Decimal(片段)` 解析，否则 fail-closed
    C3 str / None / bytes / complex / Ellipsis 一律拒绝
    C4 一律用**源片段**构造 `Decimal`，**不得**用 `node.value`（float 已过二进制）

源片段必须用 `ast.get_source_segment()`：`col_offset` 是 **UTF-8 字节偏移**，
对含中文变量名的表达式朴素切片会得到空串。
"""

from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from decimal import (
    ROUND_HALF_EVEN,
    Decimal,
    DecimalException,
    InvalidOperation,
    getcontext,
    localcontext,
)
from decimal import Clamped as DecimalClamped
from decimal import DivisionByZero as DecimalDivisionByZero
from decimal import Inexact as DecimalInexact
from decimal import Overflow as DecimalOverflow
from decimal import Rounded as DecimalRounded
from decimal import Subnormal as DecimalSubnormal
from decimal import Underflow as DecimalUnderflow

from src.domain.judgment.types import (
    FORMULA_DISALLOWED_NODE,
    FORMULA_INVALID_EXPRESSION,
    FORMULA_NOT_FINITE,
    FORMULA_UNKNOWN_VARIABLE,
)

__all__: tuple[str, ...] = ()

#: AST 白名单（12 个真实类名）。`UnaryPlus` / `UnaryMinus` **不存在**于 `ast`。
ALLOWED_NODES: frozenset[str] = frozenset(
    {
        "Expression",
        "BinOp",
        "UnaryOp",
        "Name",
        "Constant",
        "Add",
        "Sub",
        "Mult",
        "Div",
        "UAdd",
        "USub",
        "Load",
    }
)

_BINARY_OPS: dict[type, str] = {
    ast.Add: "+",
    ast.Sub: "-",
    ast.Mult: "*",
    ast.Div: "/",
}


#: `Decimal` 的全部信号类。内核上下文把它们**一律关掉**（见 `deterministic_context`）。
_DECIMAL_SIGNALS: tuple[type[DecimalException], ...] = (
    DecimalClamped,
    DecimalDivisionByZero,
    DecimalInexact,
    InvalidOperation,
    DecimalOverflow,
    DecimalRounded,
    DecimalSubnormal,
    DecimalUnderflow,
)


#: `deterministic_context` 钉死的算术边界（D-C）。**字面常量**，写死不是随手抄 ——
#: 理由见 :func:`deterministic_context` 的 docstring。两者必须与一个全新解释器里的
#: `DefaultContext` 默认值**逐字一致**：不一致（哪怕更大）就等于判定内核与一个刚
#: 启动的进程对「什么算溢出」有两种理解。
PINNED_EMIN = -999999
PINNED_EMAX = 999999


@contextmanager
def deterministic_context(precision: int) -> Iterator[None]:
    """进入一个**完全钉死**的 `Decimal` 上下文（P1-4）。

    `localcontext()` 不带参数是**拷贝调用方的上下文**：调用方一句
    `getcontext().prec = 2` 就能让内核的算术跟着变（实测：10.06 被舍成 10、
    公差带 `10 ± 0.05` 被舍成 `[10, 10]`，一个明确超差的值判成 `PASS`）。
    纯函数的输出不能由调用方的线程全局状态决定 —— 那等于「同一个入参、两种结论」。
    所以这里把会改变**结果字节**的字段全部显式赋值，只把 `prec` 留给调用方
    （FORMULA 用它传 `policy.formula_precision`）。

    其中 `Emin` / `Emax` 是**写死的常量**，不是从 `DefaultContext` 现读（D-C）。
    `DefaultContext` 是模块级**可变**对象：调用方一句
    `decimal.DefaultContext.Emax = 2`（多见于「为了让别处的计算不溢出而临时收紧全局」）
    就能把纯函数的算术边界搬走 —— 实测 `evaluate_expression("1e20+1")` 的输出由
    `100000000000000000001` 变成 `FormulaFailure(formula_not_finite: …)`。
    纯函数的输出被调用方全局状态决定，等同于「同一个入参、两种结论」，
    比单纯的性能问题严重得多。取 :data:`PINNED_EMIN` / :data:`PINNED_EMAX`
    即「与一个**全新解释器里的默认上下文**一致」，这不是「尽量的宽」：把 `Emax`
    设成 `MAX_EMAX` 会让「溢出」永远不可达，`FORMULA_NOT_FINITE` 的溢出分支随之失效。

    traps 一律关：内核不该把 `Decimal` 信号当控制流抛出去（fail-closed 要求返回
    `Judgment`，而不是让 `InvalidOperation` 逃出纯函数）。FORMULA 求值在本函数之上
    再套一层，按需重新打开 `InvalidOperation` / `DivisionByZero` / `Overflow`，
    并在那里转成 `FormulaFailure`。
    """
    with localcontext() as ctx:
        ctx.prec = precision
        ctx.rounding = ROUND_HALF_EVEN
        # 就这两个字段：写死字面常量，不在运行时读 `DefaultContext`，也不取
        # `MIN_EMIN` / `MAX_EMAX`（后者会让「溢出」永远不可达，`FORMULA_NOT_FINITE`
        # 的溢出分支变成死码）。钉成字面值的含义是「与一个全新解释器的默认上下文一致」，
        # 而不是「尽量的宽」。同理，这里也**不**回读调用方挂在 `getcontext()` 上的
        # 任何字段：`localcontext()` 不带参数是**拷贝调用方的上下文**，
        # 拷来的东西里只要有一个没被显式覆盖（例如 `Etraps` / `flags` 里的细项），
        # 纯函数就会漏出一条调用方能控制的后门。
        ctx.Emin = PINNED_EMIN
        ctx.Emax = PINNED_EMAX
        ctx.clamp = False
        ctx.capitals = 1
        for signal in _DECIMAL_SIGNALS:
            ctx.traps[signal] = False
        yield


class FormulaFailure(Exception):
    """求值失败，携带 `reason_code`（不逃逸为未捕获异常，由 `engine` 转成 `Judgment`）。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def source_segment(source: str, node: ast.AST) -> str | None:
    """取节点源片段；`get_source_segment` 失败则回退 UTF-8 字节切片（不使用 str 的 col_offset）。"""
    segment = ast.get_source_segment(source, node)
    if segment is not None:
        return segment
    start = getattr(node, "col_offset", 0)
    end = getattr(node, "end_col_offset", start)
    if start is None or end is None:
        return None
    try:
        encoded = source.encode("utf-8")
        return encoded[start:end].decode("utf-8")
    except (IndexError, UnicodeDecodeError):  # pragma: no cover - 防御性
        return None


def _constant_value(node: ast.Constant, source: str) -> Decimal:
    value = node.value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FormulaFailure(
            FORMULA_DISALLOWED_NODE,
            f"disallowed constant type {type(value).__name__!r} in {source!r}",
        )
    segment = source_segment(source, node)
    if segment is None:
        raise FormulaFailure(FORMULA_INVALID_EXPRESSION, f"cannot locate literal in {source!r}")
    try:
        return Decimal(segment)
    except (InvalidOperation, ValueError):
        raise FormulaFailure(
            FORMULA_INVALID_EXPRESSION, f"literal {segment!r} is not decimal-representable"
        ) from None


def _evaluate(node: ast.AST, source: str, variables: Mapping[str, Decimal]) -> Decimal:
    if type(node).__name__ not in ALLOWED_NODES:
        raise FormulaFailure(
            FORMULA_DISALLOWED_NODE, f"node {type(node).__name__!r} is not whitelisted"
        )
    if isinstance(node, ast.Expression):
        return _evaluate(node.body, source, variables)
    if isinstance(node, ast.BinOp):
        symbol = _BINARY_OPS.get(type(node.op))
        if symbol is None:  # pragma: no cover - 白名单已限定 4 种
            raise FormulaFailure(FORMULA_DISALLOWED_NODE, f"operator {type(node.op).__name__!r}")
        left = _evaluate(node.left, source, variables)
        right = _evaluate(node.right, source, variables)
        if symbol == "+":
            return left + right
        if symbol == "-":
            return left - right
        if symbol == "*":
            return left * right
        return left / right
    if isinstance(node, ast.UnaryOp):
        operand = _evaluate(node.operand, source, variables)
        if isinstance(node.op, ast.UAdd):
            return +operand
        if isinstance(node.op, ast.USub):
            return -operand
        raise FormulaFailure(FORMULA_DISALLOWED_NODE, f"unary {type(node.op).__name__!r}")
    if isinstance(node, ast.Name):
        if type(node.ctx).__name__ != "Load":
            raise FormulaFailure(
                FORMULA_DISALLOWED_NODE, f"name {node.id!r} has context {type(node.ctx).__name__!r}"
            )
        provided = variables.get(node.id)
        if provided is None:
            raise FormulaFailure(FORMULA_UNKNOWN_VARIABLE, f"variable {node.id!r} has no value")
        if not isinstance(provided, Decimal):
            raise FormulaFailure(FORMULA_UNKNOWN_VARIABLE, f"variable {node.id!r} is not Decimal")
        if not provided.is_finite():
            raise FormulaFailure(FORMULA_NOT_FINITE, f"variable {node.id!r} is not finite")
        return provided
    if isinstance(node, ast.Constant):
        return _constant_value(node, source)
    raise FormulaFailure(FORMULA_DISALLOWED_NODE, f"unhandled node {type(node).__name__!r}")


def evaluate_expression(
    expression: str,
    variables: Mapping[str, Decimal],
    *,
    precision: int,
) -> Decimal:
    """纯函数求值。除零 / 溢出 / NaN  ⇒ `FORMULA_NOT_FINITE`（由 ctx traps 转成同一码）。"""
    try:
        tree = ast.parse(expression, mode="eval")
    except (SyntaxError, ValueError):
        raise FormulaFailure(
            FORMULA_INVALID_EXPRESSION, f"cannot parse expression {expression!r}"
        ) from None
    # 整棵树（``ast.Expression``）直接交给 ``_evaluate``：白名单里的 "Expression" 是根
    # 节点项，若在这里先剥成 ``tree.body``，``_evaluate`` 的 Expression 分支就成了永不
    # 命中的死代码。语义等价（该分支内部就是递归到 ``tree.body``），只是让根检查真正生效。
    node = tree
    try:
        with deterministic_context(precision):
            # 在已钉死的上下文上**只**重新打开这三个 trap：它们是 FORMULA 求值的控制流
            # （除零 / 溢出 / 非法运算），必须由本函数就地转成 `FormulaFailure`，
            # 不能让 `Decimal` 信号逃出纯函数。其余 trap 一律保持关闭，否则调用方
            # 挂上的 `Inexact` / `Rounded` 之类会把正常求值打断（P1-4）。
            ctx = getcontext()
            ctx.traps[InvalidOperation] = True
            ctx.traps[DecimalDivisionByZero] = True
            ctx.traps[DecimalOverflow] = True
            result = _evaluate(node, expression, variables)
    except FormulaFailure:
        raise
    except (InvalidOperation, DecimalOverflow, DecimalDivisionByZero):
        raise FormulaFailure(FORMULA_NOT_FINITE, f"non-finite result for {expression!r}") from None
    # 为什么不可达：`_evaluate` 是唯一产出 `Decimal` 的出口，它三条出口各自已拦非有限值——
    # Name 查 `provided.is_finite()`（↑147）；Constant 走 `Decimal(片段)` 而 `Decimal`
    # 只把 NaN/Infinity 的字面拼写（nan / inf / …）当合法输入，这些拼写都是 Python
    # 标识符 ⇒ 必然 parse 成 `Name` 而非 `Constant`；BinOp / UnaryOp 的非有限结果会被
    # ctx 的 Overflow / InvalidOperation trap 转成 ↑178 的 `FORMULA_NOT_FINITE`。
    if not result.is_finite():  # pragma: no cover - 不可达，兜底留哨
        raise FormulaFailure(FORMULA_NOT_FINITE, f"non-finite result for {expression!r}")
    return result
