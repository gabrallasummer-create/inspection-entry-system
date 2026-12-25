"""§12 第 2 条 / §12.1 第 8 条 / §12.1.1 F11 的机器实现 —— **纯静态文本守卫**。

**本文件豁免一切内容扫描。** 它是承载上述断言的那个文件，自身必然写着 A 组
（厂商 / 型号 / 客户标识）与 B 组（业务字段名）的字面量。§12.1 记录了第 1 版
此处的缺陷：把禁词表定成单一 `FORBIDDEN_BUSINESS_TERMS` 并对 `test_judgment_*.py`
全文扫描 ⇒ 自我命中、按字面永远无法通过；现按重写后的 R1 / R2 / R3 三条实现。

三条实现口径（都不自创，照 §12.1 / §12.1.1）：

* **扫描目标由显式枚举构造**，不使用 `glob("test_judgment_*.py")` 之类的通配，
  以免将来新增测试文件时把本文件本身卷进来 —— 排除自身是**显式规则，不是巧合**。
* 本文件**不 import** 任何 `src.domain.judgment` 运行时代码，只扫源码文本；
  import 进来反而可能触发禁词守卫自己变红。
* 新增 / 删除 `test_judgment_*.py` 而未更新清单 ⇒ F11 守卫变红，从而
  「显式枚举」的安全性（不会自我命中）与「通配」的覆盖性（不会静默漏文件）兼得。

术语匹配口径：CJK 词按字面子串匹配；ASCII 词加**词边界**，避免 `GRADE-LEVEL`
里的 `EVE` 造成伪命中（`test_judgment_types.py` 的 token 归一化用例会命中）。
"""

import re
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS_UNIT = ROOT / "tests" / "unit"
SRC_JUDGMENT = ROOT / "src" / "domain" / "judgment"
VERSIONING_FILE = SRC_JUDGMENT / "versioning.py"

# A 组：厂商 / 型号 / 客户标识。源码与测试**全文**禁止出现（§12.1 R1 / R2）。
FORBIDDEN_VENDOR_TERMS = ("示例", "DEMO-A", "DEMO-B", "EVE")

# B 组：业务字段名。源码全文禁止；测试允许出现在 docstring / 注释，
# 但禁止出现在任何含 `assert` 的行（§12.1 R1 / R3）。
FORBIDDEN_FIELD_TERMS = ("水分", "灰分", "比表面积", "挥发分")

# §12.1.1 F11：显式枚举的扫描对象（**27 项**：14 个分类型 + rework_p1 + r2 的 3 个
# + r4 的 2 个 + M4-a2 接入层的 3 个 + M4-a2 接入层首轮返修的 1 个
# + M4-a3 阶段一的 2 个 + M4-a3 阶段二的 1 个）。
#
# 计数口径随清单同步（M4-a2 更正）：本注释此前写「18 项」，与当时清单里的 20 项已不符；
# M4-a2 登记 2 个接入层测试文件后实为 22 项，再登记运行期用例
# `test_judgment_access_service.py` 后为 23 项；M4-a2 首轮返修登记
# `test_judgment_access_rework_r1.py`（P1-1 / P1-2 / P1-3 / P1-4 / P2 五条缺陷的常驻
# 用例）后为 24 项；M4-a3 阶段一登记快照解析 / 三层差异与复现两个单测文件后为 **26 项**；
# M4-a3 阶段二登记显式版本选择单测文件后为 **27 项**。
# 断言以 `EXPECTED_TEST_FILES` 实际内容为
# 准，注释只是给人看的，但写错会让读的人按错的数量去核对 —— 按「声称数字 = 实际条数」
# 纪律更正。
#
# **不登记** `tests/contract/test_judgment_rejudge_cli.py`：本清单守卫的是**单测**
# 文件集合，契约测试另算一类（照 N-4 先例）。
EXPECTED_TEST_FILES = frozenset(
    {
        "test_judgment_types.py",
        "test_judgment_qualifier.py",
        "test_judgment_bilateral_tolerance.py",
        "test_judgment_unilateral.py",
        "test_judgment_range.py",
        "test_judgment_enum.py",
        "test_judgment_grade.py",
        "test_judgment_boolean.py",
        "test_judgment_formula.py",
        "test_judgment_units.py",
        "test_judgment_versioning.py",
        "test_judgment_rollup.py",
        "test_judgment_policy.py",
        "test_judgment_criterion.py",  # M4-a1 §12.2 清单第 14 项（V1–V9 + F5 对照 + §7.2）
        # M4-a1 独立返修单元：P1-1 – P1-7 的常驻回归（每条一个用例 + P1-3 反向守卫）
        "test_judgment_rework_p1.py",
        # M4-a1 第二轮独立返修：D-A（内核精度截断）/ D-C（可变 DefaultContext）
        "test_judgment_rework_r2_precision.py",
        # M4-a1 第二轮独立返修：D-D（low == high 的空集区间没被 V3 拦）
        "test_judgment_rework_r2_interval.py",
        # M4-a1 第二轮独立返修：D-B（维度表的值含换行 ⇒ 两条语义不同的表同 digest）
        "test_judgment_rework_r2_policy.py",
        # M4-a1 第四轮独立返修：单位换算因子非终止小数 ⇒ 严格边界假放行
        "test_judgment_rework_r4_unitfactor.py",
        # M4-a1 第四轮独立返修：跨对象减法的精度跨度推导（deviation / severity）
        "test_judgment_rework_r4_span.py",
        # M4-a2 判定接入层：标准项无损序列化 codec（§11 往返 / digest / fail-closed）
        "test_judgment_access_codec.py",
        # M4-a2 判定接入层：输入投影 / 记录分组 / 判重 / FORMULA 变量供给（§5 §12 §13 §14）
        "test_judgment_access_projection.py",
        # M4-a2 判定接入层：运行期路径（§7 六条阻断 / §15 写事务 / §9.3 读侧 / §10 表形态）
        "test_judgment_access_service.py",
        # M4-a2 判定接入层首轮返修：P1-1 / P1-2 / P1-3 / P1-4 / P2 的常驻回归
        "test_judgment_access_rework_r1.py",
        # M4-a3 阶段一：快照严格解析 + C1–C5 交叉校验（§4.7.7 / S 组）
        "test_judgment_snapshot_codec.py",
        # M4-a3 阶段一：三层差异（取自已保存行）+ 复现契约（§4.8.2 / §4.8.3 / A+R 组）
        "test_judgment_replay_diff.py",
        # M4-a3 阶段二：显式标准版本选择（§4.8.4 / §4.8.5 / B1–B7 + B9）
        "test_judgment_rejudge_spec_version.py",
    }
)

# 承载断言自身：豁免内容扫描（显式排除，不是巧合）。
ARCHITECTURE_FILE = "test_judgment_architecture.py"

# §12 第 2 条：常驻的时钟 / 环境 / 动态执行守卫。
FORBIDDEN_RUNTIME_TOKENS = ("datetime.now", "os.environ", "load_settings")
FORBIDDEN_CALL_TOKENS = (
    r"\beval\s*\(",  # 词边界：放过 `ast.literal_eval`
    r"\bexec\s*\(",
)
FORBIDDEN_IMPORTS = ("import os", "import datetime")


def _matcher(terms: tuple[str, ...]) -> re.Pattern[str]:
    """CJK 词字面匹配；ASCII 词加词边界，避免子串误伤（`GRADE-LEVEL` ⇒ `EVE`）。"""
    alternatives = "|".join(
        re.escape(term) if not term.isascii() else r"\b" + re.escape(term) + r"\b" for term in terms
    )
    return re.compile(alternatives)


def _rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


def _scan(
    paths: list[Path],
    keep: Callable[[str], bool] | None = None,
    **matchers: re.Pattern[str],
) -> list[tuple[str, int, str, str]]:
    """静态扫描；返回 `[(相对路径, 行号, 命中词, 该行原文)]`，给出可定位的违规证据。"""
    hits: list[tuple[str, int, str, str]] = []
    for path in paths:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if keep is not None and not keep(line):
                continue
            for _rule, matcher in matchers.items():
                match = matcher.search(line)
                if match is not None:
                    hits.append((_rel(path), lineno, match.group(), line.strip()))
    return hits


def _format_hits(label: str, hits: list[tuple[str, int, str, str]]) -> str:
    lines = [f"{label}（命中 {len(hits)} 处）：", "  (文件:行号)  [命中词]  该行原文"]
    lines += [f"  {name}:{lineno}  [{term}]  {snippet}" for name, lineno, term, snippet in hits]
    return "\n".join(lines)


def _test_targets() -> list[Path]:
    """显式枚举的测试文件清单 —— 不含 `ARCHITECTURE_FILE`，故自动排除自身。"""
    paths = []
    for name in sorted(EXPECTED_TEST_FILES):
        path = TESTS_UNIT / name
        assert path.is_file(), f"清单里的测试文件不存在：{path}（清单需同步修正）"
        paths.append(path)
    return paths


def test_r1_judgment_source_has_no_business_terms() -> None:
    """R1：`src/domain/judgment/**/*.py` 全文禁止 A 组 + B 组。"""
    paths = sorted(SRC_JUDGMENT.rglob("*.py"))
    assert paths, f"未扫到任何源码文件：{SRC_JUDGMENT} 不存在或是空目录（守卫失去作用对象）"
    matcher = _matcher(FORBIDDEN_VENDOR_TERMS + FORBIDDEN_FIELD_TERMS)
    hits = _scan(paths, business=matcher)
    assert not hits, _format_hits("R1 违例：判定源码出现业务禁词", hits)


def test_r2_judgment_tests_have_no_vendor_terms() -> None:
    """R2：`test_judgment_*.py` 全文禁止 A 组（承载断言的本文件显式豁免）。"""
    hits = _scan(_test_targets(), vendor=_matcher(FORBIDDEN_VENDOR_TERMS))
    assert not hits, _format_hits("R2 违例：判定测试出现厂商/型号禁词", hits)


def test_r3_field_terms_never_appear_on_assert_lines() -> None:
    """R3：同上测试文件，B 组**仅在含 `assert` 的行**禁止（docstring / 注释放行）。"""
    matcher = _matcher(FORBIDDEN_FIELD_TERMS)
    hits = _scan(_test_targets(), keep=lambda line: "assert" in line, field=matcher)
    assert not hits, _format_hits("R3 违例：含 assert 的行出现业务字段名", hits)


def test_the_test_file_inventory_is_complete() -> None:
    """§12.1.1 F11：新增/删除 `test_judgment_*.py` 而未更新清单 ⇒ 此处变红。"""
    expected = EXPECTED_TEST_FILES | {ARCHITECTURE_FILE}
    actual = {p.name for p in TESTS_UNIT.glob("test_judgment_*.py")}
    assert actual == expected, (
        "新增/删除了 judgment 测试文件但未更新本文件的清单；"
        "未列入清单的文件不会参与禁词扫描（§12.1.1 F11）。\n"
        f"  存在但未列入清单：{sorted(actual - expected)}\n"
        f"  列入清单却不存在：{sorted(expected - actual)}"
    )


def test_judgment_units_are_free_of_clock_and_environment_escape_hatches() -> None:
    """§12 第 2 条：`datetime.now` / `os.environ` / `load_settings` / `eval` / `exec` 常驻禁。"""
    paths = sorted(SRC_JUDGMENT.rglob("*.py")) + _test_targets()
    assert paths, "未扫到任何待检文件（守卫失去作用对象）"
    matcher = _matcher(FORBIDDEN_RUNTIME_TOKENS + FORBIDDEN_CALL_TOKENS)
    hits = _scan(paths, runtime=matcher)
    assert not hits, _format_hits("违例：判定单元出现时钟/环境/动态执行逃逸口", hits)


def test_judgment_source_never_imports_clock_or_environment() -> None:
    """§12 第 2 条：时钟与环境是硬禁 —— `import os` / `import datetime` 不出现。"""
    paths = sorted(SRC_JUDGMENT.rglob("*.py"))
    assert paths, f"未扫到任何源码文件：{SRC_JUDGMENT}"
    hits = _scan(paths, hook=_matcher(FORBIDDEN_IMPORTS))
    assert not hits, _format_hits("违例：判定源码 import 了时钟/环境模块", hits)


def test_versioning_module_never_reads_the_clock() -> None:
    """版本选择只接 `detection_date` 入参 ⇒ 该文件不得有 `datetime` 运行时调用。"""
    assert VERSIONING_FILE.is_file(), f"版本选择模块缺失：{VERSIONING_FILE}"
    hits = _scan([VERSIONING_FILE], clock=_matcher(("datetime.now",)))
    assert not hits, _format_hits("违例：versioning 出现时钟调用", hits)
    imports = _scan([VERSIONING_FILE], clock_import=_matcher(("import datetime",)))
    assert not imports, _format_hits("违例：versioning import 了 datetime", imports)
