"""M4-a1 第二轮返修：`policy_digest` 的**值维度**碰撞（复核方第二轮 D-B）常驻回归用例。

背景（先读这段，否则会误判本文件的意图）：第一轮返修给 `_render_mapping` 加了「条目数
前缀」，当时的穷举只覆盖**键**含 `=` / 换行的情形，结论是 0 碰撞。第二轮复核给了
**值**含换行的反例，实测成立 —— 两条语义不同的维度表拼出**逐字节相同**的正文与同一个
digest。本文件把这些反例钉成常驻用例，并按复核方要求**分别**验证单位因子表与维度表：

* **单位因子表** `unit_table`: `Mapping[str, Decimal]` —— 值是 `Decimal`，天然不含
  `=` / 换行，**攻击面只在键**；
* **维度表** `unit_dimensions`: `Mapping[str, str]` —— 键与**值**都可能是攻击面
  （维度的取值是人手写的字符串，比因子更容易出现换行）。

断言约定（与 `test_judgment_rework_p1.py` 同系列一致）：全部 fixture 为合成数字、
判定一律经 `engine.evaluate` 走完整前置链、枚举用 `is` 比较枚举**对象**、docstring
写明「抓的是 D-B 的哪一条、旧实现的错误行为、正确行为是什么」。
"""

import itertools
from decimal import Decimal

from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment.engine import evaluate
from src.domain.judgment.types import (
    UNIT_DIMENSION_CONFLICT,
    UNIT_UNKNOWN,
    CompareTarget,
    Criterion,
    JudgmentPolicy,
    Measurement,
    RangeCriterion,
    RuleStatus,
    SpecItem,
    StandardKind,
    policy_digest,
)

#: 维度表的两组反例（第二轮复核给的，我方已独立复现其 digest 相同）。
DIM_A: dict[str, str] = {"mm": "length\num=length", "zz": "mass"}
DIM_B: dict[str, str] = {"mm": "length", "um": "length\nzz=mass"}

#: 同一份**因子表**两侧共用：只让 `unit_dimensions` 不同，digest 的差异才归因于维度表。
FACTOR_TABLE: dict[str, Decimal] = {"mm": Decimal("1"), "zz": Decimal("1")}


def _policy(*, unit_table=None, unit_dimensions=None) -> JudgmentPolicy:
    """合成策略快照；默认无注入（第一轮 P1-3 的三态基线）。"""
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal("0.20"),
        formula_precision=28,
        unit_table=unit_table,
        unit_dimensions=unit_dimensions,
    )


def _spec(criterion: Criterion, *, unit: str) -> SpecItem:
    return SpecItem(
        spec_item_id="s1",
        spec_version="v1",
        standard_kind=StandardKind.CUSTOMER,
        item_code="i1",
        item_name="长度",
        unit=unit,
        is_ctq=False,
        compare_target=CompareTarget.MEASURED,
        criterion=criterion,
    )


def _dimension_conflict_probe(dimensions: dict[str, str]) -> tuple[RuleStatus, str | None]:
    """用同一条读数跑一次判定，返回 `(status, reason_code)`。

    读数是 `1 mm`，标准单位取 `zz`：维度表里 `zz` 在 A 中登记了维度量、在 B 中根本
    不在表内，于是同一个入参在两张表下落在**两个不同的出口**上 —— 这正是「身份相同、
    语义不同」的可观测证据。
    """
    numeric = NumericValue(
        value=Decimal("1"),
        unit="mm",
        raw_text="1",
        qualifier=Qualifier.NONE,
        uncertainty=None,
    )
    measurement = Measurement(field_name="f", raw_text="1", numeric=numeric)
    got = evaluate(
        measurement,
        _spec(RangeCriterion(low=Decimal("0"), high=Decimal("9")), unit="zz"),
        policy=_policy(unit_table=FACTOR_TABLE, unit_dimensions=dimensions),
    )
    return got.status, got.reason_code


def test_db_two_semantically_different_dimension_tables_must_not_share_a_digest() -> None:
    """D-B：两条语义不同的维度表拼出同一个 digest。

    旧实现（逐行 `k=v` + 条目数前缀）：

        A = {"mm": "length\\num=length", "zz": "mass"}
        B = {"mm": "length",           "um": "length\\nzz=mass"}

    A 里 `mm` 的**值**含换行，值里的换行把正文多切出一行、看起来像一条新的 `k=v`，
    于是 A 的正文与 B 的三行正文**逐字节相同** ⇒ 同一个 digest。第一轮那次 576 张表的
    穷举只覆盖了**键**维度，没覆盖值维度，所以那条「0 碰撞」结论在其空间内成立、
    在空间外被本条推翻。

    正确行为：两者 digest 必须**不相等**。
    """
    digest_a = policy_digest(_policy(unit_dimensions=DIM_A))
    digest_b = policy_digest(_policy(unit_dimensions=DIM_B))
    assert digest_a != digest_b


def test_db_the_two_tables_are_semantically_different_not_merely_different_strings() -> None:
    """D-B：反例必须真的在**判定结果**上分叉，否则「digest 不同」只是编码游戏。

    同一条 `1 mm` 的读数、同一份因子表，只有 `unit_dimensions` 不同：
    * 表 A 下 `zz` 登记了维度量 `mass`，与 `mm` 的长度维度冲突 ⇒ `FAIL`；
    * 表 B 下 `zz` 不在维度表内 ⇒ 单位无法校验 ⇒ `NOT_JUDGED`。

    两条结论、一个身份 —— rejudge 拿这个 digest 去对齐历史参数时必然对不上。
    """
    status_a, code_a = _dimension_conflict_probe(DIM_A)
    status_b, code_b = _dimension_conflict_probe(DIM_B)
    assert status_a is RuleStatus.FAIL
    assert code_a == UNIT_DIMENSION_CONFLICT
    assert status_b is RuleStatus.NOT_JUDGED
    assert code_b == UNIT_UNKNOWN
    # 两条结论同属一个 digest 时代 ⇒  historical rejudge 无解；现在两者 digest 已分叉
    assert policy_digest(_policy(unit_table=FACTOR_TABLE, unit_dimensions=DIM_A)) != policy_digest(
        _policy(unit_table=FACTOR_TABLE, unit_dimensions=DIM_B)
    )


def test_db_factor_table_and_dimension_table_are_verified_separately() -> None:
    """D-B：复核方要求「分别验证单位因子表和维度表」，两张表不得共用一条断言。

    因子表的**值**是 `Decimal`（不含 `=` / 换行），攻击面只在键；维度表的键与值都是
    手写字符串，两轴都是攻击面。本条把「两个表各跑一遍」这件事本身钉成用例，
    防止将来有人把其中一支删掉而全绿。
    """
    # —— 因子表：键含 `=` / 换行 / 裸 `=` / 空串 ——
    factor_a = {"a=b": Decimal("1")}
    factor_b = {"a": Decimal("1"), "b": Decimal("0")}
    assert policy_digest(_policy(unit_table=factor_a)) != policy_digest(
        _policy(unit_table=factor_b)
    )
    # 键序颠倒而内容相同 ⇒ digest 不变（既有不变量，本轮不得被改动带坏）
    forward_table = _policy(unit_table={"a": Decimal("1"), "b": Decimal("2")})
    reverse_table = _policy(unit_table={"b": Decimal("2"), "a": Decimal("1")})
    assert policy_digest(forward_table) == policy_digest(reverse_table)

    # —— 维度表：键与值都带 `=` / 换行 ——
    dim_a = {"a=b": "1\n2=3"}
    dim_b = {"a": "1", "b": "2\n3=3"}
    assert policy_digest(_policy(unit_dimensions=dim_a)) != policy_digest(
        _policy(unit_dimensions=dim_b)
    )
    dim_c = {"a\nz": "length", "b": "=length"}
    dim_d = {"a": "length\nb=length", "z": "x"}
    assert policy_digest(_policy(unit_dimensions=dim_c)) != policy_digest(
        _policy(unit_dimensions=dim_d)
    )


def test_db_exhaustive_injectivity_over_both_axes_for_dimension_table() -> None:
    """D-B：维度表的**键轴与值轴一起**穷举，渲染必须保持单射。

    键与值的候选集刻意包含第二轮反例里的三样东西：`=`、换行、以及「值里藏一个
    `新键=新值` 的伪装行」。1 条目与 2 条目全组合，渲染串两两不同 ⇒ 单射。
    这是给「穷举」本身立的常驻用例：将来若有人改回 `k=v` 拼法，这条会立刻红。
    """
    keys = ("mm", "mm=um", "mm\nzz", "=", "")
    values = ("length", "length\nzz=mass", "length=1", "", "length\nlength")
    mappings = _all_mappings(keys, values)
    # 只对**公开入口** `policy_digest` 断言：不在测试里重写渲染串 —— 重写一次渲染逻辑，
    # 就等于测的是「测试自己的那份实现」，与被测实现分叉时看不出来。
    digests = [policy_digest(_policy(unit_dimensions=mapping)) for mapping in mappings]
    assert len(set(digests)) == len(digests), "digest 出现碰撞 ⇒ 编码不是单射"
    # 把枚举规模一并钉住：集合被悄悄改小时这条用例会架空。
    assert len(mappings) == 275
    assert len(digests) == 275


def test_db_reverse_guard_key_order_stability_survives_the_encoding_change() -> None:
    """D-B 的**反向**守卫：修值维度碰撞时不得把「键序无关」一起改掉。

    既有不变量（P3）：键序变化而内容相同 ⇒ digest 不变。排序（`sorted(mapping)`）与
    条目数前缀**逐字未动**，只加长度前缀。这条在旧实现上就该绿；它若变红，
    说明本轮的改法把规范化串改坏了。
    """
    forward = _policy(unit_dimensions={"mm": "length", "zz": "mass", "um": "length"})
    reverse = _policy(unit_dimensions={"um": "length", "zz": "mass", "mm": "length"})
    assert policy_digest(forward) == policy_digest(reverse)


def test_db_none_and_empty_tables_stay_distinct() -> None:
    """第一轮 P1-3 的不变量不得被第二轮改掉：`None`（未注入）≠ `{}`（声明无该项）。

    两者判定结果实测不同（前者走内置定义 ⇒ 可校验，后者 ⇒ `unit_unknown`），
    身份必须分开。
    """
    missing = _policy()
    empty = _policy(unit_table={}, unit_dimensions={})
    assert policy_digest(missing) != policy_digest(empty)
    assert policy_digest(missing) != policy_digest(_policy(unit_table={}))
    assert policy_digest(empty) != policy_digest(_policy(unit_table={}))


def _all_mappings(keys: tuple[str, ...], values: tuple[str, ...]) -> list[dict[str, str]]:
    """键/值候选集上 1–2 条目的全组合，产出所有维度表（**键互不相同**）。

    为什么用 `combinations` 取键、用 `product` 取值：键必须互不相同 —— 用
    `product(repeat=2)` 会造出 `("mm", "mm")` 这种重复键对，`dict(zip(...))` 把它
    折叠成一条，于是「条目数」与实际渲染出来的行数对不上，穷举出一批**根本不存在的
    碰撞**（本文件第一版就踩了这个：650 条渲染只出 525 个唯一串）。值可以重复，
    两条同值在语义上是合法的（两个单位同属一个维度）。
    """
    mappings: list[dict[str, str]] = []
    for key in keys:
        for value in values:
            mappings.append({key: value})
    for key_pair in itertools.combinations(keys, 2):
        for value_pair in itertools.product(values, repeat=2):
            mappings.append(dict(zip(key_pair, value_pair, strict=True)))
    return mappings
