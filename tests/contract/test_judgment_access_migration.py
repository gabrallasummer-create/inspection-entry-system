"""M4-a2 判定接入层的持久化契约（范围文档 §10 表结构 / §16.1 迁移清单）。

只有真跑一次 alembic 才能证明「迁移本身可用且可逆」：``Base.metadata.create_all`` 照 ORM
当前声明建表，实现与迁移不一致时它照样建得出来 —— 那一类漂移它永远看不见。本文件因此
不碰 ORM，全程用**真子进程 alembic + 反射**来看库里到底有什么。

覆盖：

1. 真 alembic 往返（``upgrade head`` → ``downgrade <具名 revision>`` → ``upgrade head``）
   与 4 张表的有无；
2. 新迁移的 ``down_revision`` 指向当前 head ``052bb3106e4d``（§16.1）；
3. ``judgment_record`` / ``judgment_item`` 的列集合（§10.3 / §10.4）；
4. Decimal 不落 Float：``judgment_item.measured`` 必须是 Text 类（§9.2）；
5. ``migrations/env.py`` 登记了 ``judgment_tables``（否则 ``alembic check`` 判 drift）；
6. ``DB_URL`` 指向 ``tmp_path`` 下的库，**不是** ``var/inspection.db``；
7. **键集合一致性**：ORM 声明的 主键 / UNIQUE / 外键 / 索引 与**真迁移出来的**库
   逐项对齐，且**双向**（§10 / §16.1）。

SYNTHETIC：数据库一律建在 ``tmp_path`` 下，``var/inspection.db`` 从不被本文件读写。
"""

import ast
import os
import sqlite3
import subprocess
import sys
from collections import Counter
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any

from sqlalchemy import (
    Float,
    ForeignKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    inspect,
)

ROOT = Path(__file__).resolve().parents[2]
VERSIONS_DIR = ROOT / "src" / "infrastructure" / "db" / "migrations" / "versions"
ENV_PY = ROOT / "src" / "infrastructure" / "db" / "migrations" / "env.py"

#: §16.1：本轮新增的 4 张表。
JUDGMENT_TABLES = frozenset({"spec_version", "spec_item", "judgment_record", "judgment_item"})

#: 首轮返修新增的「判定运行 / 审计」表（P1-4 / P1-5）：阻断也要留痕，且当前结果要有
#: **明确的当前运行指向**。
RUN_TABLES = frozenset({"judgment_run"})

#: 参与**键集合比对**的表 = 上面两组的并集，即 ``judgment_tables`` 模块声明的全部 5 张表。
#: M2 / M3 的旧表（``scan_batch`` 等）不进比对范围：它们不在本轮改动面上，卷进来只会让
#: 这条用例被与 M4-a2 无关的漂移改红；外键**指向**它们仍然照比（引用目标照字符串比对）。
KEY_TABLES = JUDGMENT_TABLES | RUN_TABLES

#: 当前 alembic head（m3-b1 ingest identity）；新迁移必须修订它。
PREVIOUS_HEAD = "052bb3106e4d"

#: M4-a2 判定接入层的 head；本轮**新增**的那枚迁移必须修订它（不改动 9d3e5c7b1f80 本身）。
JUDGMENT_ACCESS_HEAD = "9d3e5c7b1f80"

#: 判定运行 / 审计 + 幂等键扩容那一枚（它修订 `9d3e5c7b1f80`）。
RUN_AUDIT_REVISION = "f3c9a1d7b84e"

#: 第二轮返修新增的「运行输入快照」那一枚（修订 `f3c9a1d7b84e`）。
#:
#: **注意**：它是``input_snapshot`` 那一枚迁移的**身份常量**，不是「当前 head」。第三轮
#: 返修在它之后又接了一枚（``CONTEXT_SNAPSHOT_REVISION``），所以指向「当前 head」的断言
#: 一律走下面那个常量，不要回头改这一个 —— 改了会让「input_snapshot 那一枚是谁」和
#: 「链头是谁」两件事混成一个。
INPUT_SNAPSHOT_REVISION = "96e4164b5838"

#: 第三轮返修新增的「运行上下文快照」那一枚（修订 `96e4164b5838`）。**它现在是链头**，
#: 所以 `ALEMBIC_HEAD` 两处常量与「单头」断言都跟着它走 —— 断言的**强度不变**
#: （仍然要求「链头恰一枚 + 两处常量等于链头」），变的只是链头是谁。
CONTEXT_SNAPSHOT_REVISION = "7a1c9e5d2b64"

#: 开发库默认 URL。本文件的迁移目标永远不能是它。
DEV_DB_URL = "sqlite:///./var/inspection.db"

#: §10.3：记录级 —— 两列在此，外加身份列与幂等/处置列。
RECORD_COLUMNS = frozenset(
    {
        "record_key",
        "run_id",
        "spec_version",
        "policy_version",
        "quality_status",
        "workflow_status",
        "duplicate",
        "ctq_veto",
    }
)

#: §10.4：项级 —— 审计四列与状态/严重度/原因码。
ITEM_COLUMNS = frozenset(
    {
        "measured",
        "deviation",
        "usl",
        "lsl",
        "status",
        "severity",
        "reason_code",
    }
)


# -- 真子进程 alembic ---------------------------------------------------------------


def _alembic_env(db_path: Path) -> dict[str, str]:
    """子进程环境：只覆盖 ``DB_URL``，其余沿用被测进程的干净环境。"""
    env = dict(os.environ)
    env["DB_URL"] = f"sqlite:///{db_path}"
    return env


def _alembic(db_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """跑一枚真 alembic 命令。``cwd=ROOT`` 是必须的：conftest 把 cwd 换到了 tmp_path。"""
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env=_alembic_env(db_path),
        capture_output=True,
        text=True,
    )


def _migrated(tmp_path: Path) -> Path:
    """``upgrade head`` 之后的库路径；失败时把 alembic 的完整输出带进断言消息。"""
    db_path = tmp_path / "syn-judgment-migration.db"
    upgraded = _alembic(db_path, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    return db_path


def _tables(db_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def _columns(db_path: Path, table: str) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {column["name"] for column in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def _column_type(db_path: Path, table: str, column: str) -> object:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        for reflected in inspect(engine).get_columns(table):
            if reflected["name"] == column:
                return reflected["type"]
    finally:
        engine.dispose()
    raise AssertionError(f"{table}.{column} 不存在：{sorted(_columns(db_path, table))}")


def _unique_columns(db_path: Path, table: str) -> set[frozenset[str]]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {
            frozenset(constraint["column_names"])
            for constraint in inspect(engine).get_unique_constraints(table)
        }
    finally:
        engine.dispose()


def _index_columns(db_path: Path, table: str) -> set[frozenset[str]]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return {
            frozenset(index["column_names"])
            for index in inspect(engine).get_indexes(table)
            if index.get("column_names")
        }
    finally:
        engine.dispose()


def _single_head_revision() -> str:
    """从**实际迁移图**导出当前链头：**仍强制单头**，但不再把『链头是谁』钉成字面量。

    钉字面量就是本轮的病灶：每加一枚迁移，即便两处常量都同步对了，指向旧字面的
    断言也必然红 —— 那不是「改漏」，而是形状为「必然红」的假缺陷。
    """
    modules = _migration_modules()
    revisions = {str(module.revision) for module in modules}
    downtos = {str(module.down_revision) for module in modules if module.down_revision is not None}
    heads = revisions - downtos
    assert len(heads) == 1, sorted(heads)
    return heads.pop()


def _declared_constant(path: Path, name: str) -> str | None:
    """按字面量取出某文件里模块级常量的值（不 import 该文件）。

    ``tests/`` 不是包（无 ``__init__.py``），``import tests.conftest`` 能否成功取决于
    sys.path；而这里要断言的是**那一行写着什么**，用 AST 取字面量更稳、也不依赖导入。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    value = node.value
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        return value.value
    return None


def _migration_modules() -> list[ModuleType]:
    """导入 ``versions/`` 下每一枚迁移模块（文件名即模块名，无需改动本文件）。"""
    modules: list[ModuleType] = []
    for path in sorted(VERSIONS_DIR.glob("*.py")):
        if path.name.startswith("__"):
            continue
        modules.append(import_module(f"src.infrastructure.db.migrations.versions.{path.stem}"))
    return modules


# -- 1. 真 alembic 往返 --------------------------------------------------------------


def test_upgrade_downgrade_upgrade_round_trip_for_the_four_tables(tmp_path: Path) -> None:
    """§19 第 4 条：upgrade 后 4 张表都在，down 回 052bb3106e4d 后 4 张表都不在，再回来。

    ``downgrade`` 的参数是**具名 revision**，不是相对步数 ``-1``：head 会因本轮新增的
    运行/审计迁移而前进，``-1`` 的含义随之漂移（上一轮正是这样把两个 M3 封存用例改红的）。
    目标是 ``PREVIOUS_HEAD`` 而不是 ``JUDGMENT_ACCESS_HEAD``：这张用例考的是**那 4 张表**
    的往返，而它们是被 ``9d3e5c7b1f80`` 建出来的，退到它上面 4 张表都还在。
    """
    db_path = tmp_path / "syn-judgment-migration.db"
    assert not db_path.exists()

    upgraded = _alembic(db_path, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    assert JUDGMENT_TABLES.issubset(_tables(db_path)), sorted(_tables(db_path))

    downgraded = _alembic(db_path, "downgrade", PREVIOUS_HEAD)
    assert downgraded.returncode == 0, downgraded.stdout + downgraded.stderr
    assert not JUDGMENT_TABLES & _tables(db_path), sorted(_tables(db_path))

    again = _alembic(db_path, "upgrade", "head")
    assert again.returncode == 0, again.stdout + again.stderr
    assert JUDGMENT_TABLES.issubset(_tables(db_path)), sorted(_tables(db_path))


# -- 2. revision 链 -------------------------------------------------------------------


def test_the_new_migration_revises_the_m3_b1_head() -> None:
    """§16.1：修订 ``052bb3106e4d`` 的迁移恰好一枚，且它自己不是那个 revision。"""
    revising = [
        module
        for module in _migration_modules()
        if getattr(module, "down_revision", None) == PREVIOUS_HEAD
    ]
    assert len(revising) == 1, (
        f"修订 {PREVIOUS_HEAD} 的迁移应当恰好一枚（§16.1），实测 {len(revising)} 枚："
        f"{[module.__name__ for module in revising]}"
    )
    module = revising[0]
    assert module.down_revision == PREVIOUS_HEAD
    assert isinstance(module.revision, str) and module.revision
    assert module.revision != PREVIOUS_HEAD


# -- 3. 列集合 -------------------------------------------------------------------------


def test_judgment_record_carries_the_two_columns_and_the_identity(tmp_path: Path) -> None:
    """§10.3：两列 + 幂等/处置列都在记录级表里。"""
    db_path = _migrated(tmp_path)
    columns = _columns(db_path, "judgment_record")
    missing = sorted(RECORD_COLUMNS - columns)
    assert not missing, f"judgment_record 缺列：{missing}（实有 {sorted(columns)}）"


def test_judgment_item_carries_the_audit_columns(tmp_path: Path) -> None:
    """§10.4：审计四列（measured / deviation / usl / lsl）与状态三列。"""
    db_path = _migrated(tmp_path)
    columns = _columns(db_path, "judgment_item")
    missing = sorted(ITEM_COLUMNS - columns)
    assert not missing, f"judgment_item 缺列：{missing}（实有 {sorted(columns)}）"


def test_the_idempotency_key_is_a_real_unique_constraint(tmp_path: Path) -> None:
    """§10.3 / §15.3：``uq_judgment_record_identity`` 必须真的在库里，且**含输入摘要**。

    首轮返修前它是四列（不含 ``input_digest``）⇒ 改了读数重跑会命中同一个幂等键 ⇒
    误判「复用既有结论」。复核方的第 4 条要求落库后能重建「当时的输入」，所以幂等键
    扩到五列。
    """
    db_path = _migrated(tmp_path)
    expected = frozenset(
        {"batch_id", "record_key", "spec_version", "policy_version", "input_digest"}
    )
    assert expected in _unique_columns(db_path, "judgment_record"), sorted(
        sorted(item) for item in _unique_columns(db_path, "judgment_record")
    )


# -- 7. 首轮返修：判定运行 / 审计 ---------------------------------------------------------
#
# 复核方判「不通过」的第一条理由：**阻断只返回 HTTP 错误、结果只存 digest ⇒ 无法从库里
# 重建当时的输入与策略**。这一节把「运行记录 / 阻断记录 / 输入快照」钉在迁移上：表与列
# 是真的在库里（反射），不是 ORM 声明里写着就算。


def test_the_run_audit_migration_revises_the_judgment_access_head() -> None:
    """本轮**新增**一枚迁移修订 ``9d3e5c7b1f80``；``9d3e5c7b1f80`` 本身不得被改写。"""
    revising = [
        module
        for module in _migration_modules()
        if getattr(module, "down_revision", None) == JUDGMENT_ACCESS_HEAD
    ]
    assert len(revising) == 1, (
        f"修订 {JUDGMENT_ACCESS_HEAD} 的迁移应当恰好一枚，实测 {len(revising)} 枚："
        f"{[module.__name__ for module in revising]}"
    )
    assert revising[0].revision == RUN_AUDIT_REVISION, revising[0].revision


def test_the_migration_chain_is_single_headed_and_contains_the_context_snapshot() -> None:
    """链序：e41da4aaa1e2 → … → 上下文快照 → 本次新增。**强度不变**：恰一枚 head。

    「链头是谁」是可变的：每加一枚迁移它就往前挪一位，所以不再钉历史常量，改由实际
    迁移图导出（``_single_head_revision``）。历史三段（存在 / 谁修订谁）照旧保留。
    """
    modules = _migration_modules()
    revisions = {str(module.revision) for module in modules}
    assert RUN_AUDIT_REVISION in revisions, sorted(revisions)
    assert INPUT_SNAPSHOT_REVISION in revisions, sorted(revisions)
    assert CONTEXT_SNAPSHOT_REVISION in revisions, sorted(revisions)
    downtos = {str(module.down_revision) for module in modules if module.down_revision is not None}
    # 单头：没有任何 revision 被两枚迁移同时修订。
    assert len(downtos) == len(modules) - 1, sorted(downtos)
    heads = revisions - downtos
    assert len(heads) == 1, sorted(heads)


def test_the_input_snapshot_migration_revises_the_run_audit_head() -> None:
    """第二轮返修：恰好一枚迁移修订 `f3c9a1d7b84e`，且它是 `96e4164b5838`。"""
    revising = [
        module
        for module in _migration_modules()
        if getattr(module, "down_revision", None) == RUN_AUDIT_REVISION
    ]
    assert len(revising) == 1, (
        f"修订 {RUN_AUDIT_REVISION} 的迁移应当恰好一枚，实测 {len(revising)} 枚："
        f"{[module.__name__ for module in revising]}"
    )
    assert revising[0].revision == INPUT_SNAPSHOT_REVISION, revising[0].revision


def test_the_context_snapshot_migration_revises_the_input_snapshot_head() -> None:
    """第三轮返修：恰好一枚迁移修订 `96e4164b5838`，且它是 `7a1c9e5d2b64`。

    这一条把「第 ② 条修复」钉在**链的哪一段**上：新迁移必须接在 ``input_snapshot``
    那一枚**之后**，不是另起一条分支、也不是插到中间。只断言「链头是 7a1c9e5d2b64」
    看不出它到底挂在哪 —— 挂错位置（比如直接修订 ``f3c9a1d7b84e``）会让链分叉，而
    「单头」断言单独看仍然说得通。所以「谁修订谁」要逐段钉。
    """
    revising = [
        module
        for module in _migration_modules()
        if getattr(module, "down_revision", None) == INPUT_SNAPSHOT_REVISION
    ]
    assert len(revising) == 1, (
        f"修订 {INPUT_SNAPSHOT_REVISION} 的迁移应当恰好一枚，实测 {len(revising)} 枚："
        f"{[module.__name__ for module in revising]}"
    )
    assert revising[0].revision == CONTEXT_SNAPSHOT_REVISION, revising[0].revision


def test_the_run_table_and_input_snapshot_survive_a_real_round_trip(tmp_path: Path) -> None:
    """真 alembic 往返：``judgment_run`` 与 ``judgment_record.input_digest`` 出现又消失。"""
    db_path = tmp_path / "syn-judgment-run-audit.db"
    assert not db_path.exists()

    upgraded = _alembic(db_path, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    assert RUN_TABLES.issubset(_tables(db_path)), sorted(_tables(db_path))
    record_columns = _columns(db_path, "judgment_record")
    assert "input_digest" in record_columns, sorted(record_columns)
    run_columns = _columns(db_path, "judgment_run")
    missing = sorted(
        {
            "id",
            "batch_id",
            "spec_version",
            "policy_version",
            "input_digest",
            "status",
            "blocked_code",
            "blocked_detail",
            "record_count",
            "is_current",
            "started_at",
            "finished_at",
        }
        - run_columns
    )
    assert not missing, f"judgment_run 缺列：{missing}（实有 {sorted(run_columns)}）"

    indexes = _index_columns(db_path, "judgment_run")
    assert frozenset({"batch_id", "is_current"}) in indexes, sorted(
        sorted(item) for item in indexes
    )

    downgraded = _alembic(db_path, "downgrade", JUDGMENT_ACCESS_HEAD)
    assert downgraded.returncode == 0, downgraded.stdout + downgraded.stderr
    assert not RUN_TABLES & _tables(db_path), sorted(_tables(db_path))
    assert "input_digest" not in _columns(db_path, "judgment_record"), sorted(
        _columns(db_path, "judgment_record")
    )
    # 回退后唯一键必须回到四列，不能留着五列的残骸。
    assert frozenset({"batch_id", "record_key", "spec_version", "policy_version"}) in (
        _unique_columns(db_path, "judgment_record")
    ), sorted(sorted(item) for item in _unique_columns(db_path, "judgment_record"))


def test_the_input_snapshot_column_survives_a_real_round_trip(tmp_path: Path) -> None:
    """第二轮返修：`judgment_run.input_snapshot` 真 alembic 往返 —— 出现、消失、再出现。

    反射库里**真实**的列（`create_all` 看不见这一类漂移）：列存在、类型是 ``Text``，
    且 ``downgrade`` 回 ``f3c9a1d7b84e`` 之后它必须**消失**（不是留个空壳）。
    """
    db_path = tmp_path / "syn-judgment-input-snapshot.db"
    assert not db_path.exists()

    upgraded = _alembic(db_path, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    upgraded_columns = _columns(db_path, "judgment_run")
    assert "input_snapshot" in upgraded_columns, sorted(upgraded_columns)
    column_type = _column_type(db_path, "judgment_run", "input_snapshot")
    assert isinstance(column_type, Text), f"input_snapshot 应为 Text 类，实测 {column_type!r}"

    downgraded = _alembic(db_path, "downgrade", RUN_AUDIT_REVISION)
    assert downgraded.returncode == 0, downgraded.stdout + downgraded.stderr
    downgraded_columns = _columns(db_path, "judgment_run")
    assert "input_snapshot" not in downgraded_columns, sorted(downgraded_columns)

    again = _alembic(db_path, "upgrade", "head")
    assert again.returncode == 0, again.stdout + again.stderr
    assert "input_snapshot" in _columns(db_path, "judgment_run")


def test_the_production_head_constant_points_at_the_single_head() -> None:
    """``ALEMBIC_HEAD`` 两处必须等于**实际迁移图的单头**，不是任何钉死的历史常量。"""
    from src.api import deps

    actual = _single_head_revision()
    assert actual == deps.ALEMBIC_HEAD, deps.ALEMBIC_HEAD
    conftest_head = _declared_constant(ROOT / "tests" / "conftest.py", "ALEMBIC_HEAD")
    assert conftest_head == actual, conftest_head


# -- 8. 键集合一致性（ORM 声明 ↔ 真迁移出来的库） ---------------------------------------------
#
# 复核方第 4 版第 ③ 条要的是「**真正的** M4 数据库键集合不一致测试」。早先索引里挂的那三处
# 断言（修订号 == RUN_AUDIT_REVISION / 迁移链单头 / ``ALEMBIC_HEAD`` 两处同步）是**迁移链
# 守卫**，比对的是 revision 字符串，与键（主键 / UNIQUE / 外键 / 索引）无关 —— 拿链断言
# 冒充键集合守卫，正是这一条被打回的原因。这一节补的就是那个空缺。
#
# **为什么必须双向**（本项目已经踩过一次）：只查「ORM 有、库里没有」时，「库里有、ORM
# 没有」的 live-only 约束会整类漏网 —— 迁移里多建一条 UNIQUE / 索引而 ORM 没声明，或者
# ``downgrade`` 留了残骸，单向比对永远看不见（它只会回答「ORM 的东西齐不齐」，回答不了
# 「库里有没有多余的东西」）。所以两个方向各一条断言，缺一条这条用例就是残的。
#
# **为什么不能靠 ``create_all``**：它照 ORM 当前声明建表，实现与迁移不一致时照样建得出来，
# 两侧永远自洽。只有真跑一次 alembic 再**反射**库，才能看见这一类漂移（本文件开头即此意）。

#: 非真空锚点：这三条键**必须**被两边都比对到。比对范围塌成空集会让这条用例恒绿 ——
#: 「两边都空」是相等的一种，光看相等看不出来。
KEY_SET_ANCHORS: dict[tuple[str, str], frozenset[Any]] = {
    # §15.3 幂等键：五列（含 input_digest）。
    ("judgment_record", "unique"): frozenset(
        {"batch_id", "record_key", "spec_version", "policy_version", "input_digest"}
    ),
    # 当前运行指针的查找索引。
    ("judgment_run", "index"): frozenset({"batch_id", "is_current"}),
    # 唯一一枚物理外键：item 挂 record。
    ("judgment_item", "foreign_key"): frozenset({("record_id", "judgment_record.id")}),
}

#: 参与比对的键的种类（顺序固定，进断言消息）。
KEY_KINDS = ("foreign_key", "index", "primary_key", "unique")


def _orm_table(name: str) -> Table:
    """ORM 声明侧的表对象（SQLAlchemy 2.x declarative 的 ``Base.metadata.tables``）。

    延迟 import（照本文件 ``test_the_production_head_constant...`` 里 ``from src.api
    import deps`` 的写法）：三个表模块与 ``env.py`` 登记的是**同一组**，少了
    ``extraction_tables`` / ``model_tables`` 就不是 autogenerate 实际比对的那份 metadata。
    这里读的键都取自字符串（``ForeignKey.target_fullname``），不依赖跨模块解析，但照
    env.py 全量导入才能两侧口径一致。
    """
    from src.infrastructure.db import (
        extraction_tables,  # noqa: F401  -- 外键的引用表（scan_batch）在这里
        judgment_tables,  # noqa: F401  -- M4-a2 的五张表
        model_tables,  # noqa: F401  -- M2 表，与 env.py 登记的同组
    )
    from src.infrastructure.db.base import Base

    return Base.metadata.tables[name]


def _orm_declared_tables() -> frozenset[str]:
    """``judgment_tables`` 模块里**声明的**全部表名（照类对象取，不依赖 metadata 注册）。

    用来钉住比对范围：范围写成空集时，上面所有断言会被整段跳过 —— 全绿但什么都没查，
    那正是「恒绿」最常见的成因。反过来，往模块里加了第 6 张表却没进 ``KEY_TABLES``，
    这条也会响。
    """
    from src.infrastructure.db import judgment_tables

    return frozenset(
        member.__tablename__
        for member in vars(judgment_tables).values()
        if isinstance(member, type) and hasattr(member, "__tablename__")
    )


def _orm_keys(table: str) -> dict[str, Counter[frozenset[Any]]]:
    """ORM 声明的键集合：主键 / UNIQUE / 外键 / 索引，全是**多重集**。

    UNIQUE 与索引按「列集合的**多重集**」而不是 ``set`` 收集：两条同名不同列、或同列不同
    名的约束在 ``set`` 里会互相折叠，那正是要抓的漂移之一。既有的 ``_unique_columns`` /
    ``_index_columns`` 返回 ``set[...]``，改它们的返回类型会带翻 :269 / :354 / :365 三处
    既有断言，所以另开这一组。
    """
    declared = _orm_table(table)
    return {
        "primary_key": Counter([frozenset(column.name for column in declared.primary_key.columns)]),
        "unique": Counter(
            frozenset(constraint.columns.keys())
            for constraint in declared.constraints
            if isinstance(constraint, UniqueConstraint)
        ),
        "foreign_key": Counter(
            frozenset(
                (element.parent.name, element.target_fullname)  # 本地列 → 引用表.引用列
                for element in constraint.elements
            )
            for constraint in declared.constraints
            if isinstance(constraint, ForeignKeyConstraint)
        ),
        "index": Counter(
            frozenset(column.name for column in index.columns) for index in declared.indexes
        ),
    }


def _live_keys(db_path: Path, table: str) -> dict[str, Counter[frozenset[Any]]]:
    """反射出来的库里的键集合：一次连接取全（四类键），与 ``_orm_keys`` 同形。"""
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        inspector = inspect(engine)
        primary = inspector.get_pk_constraint(table)
        return {
            "primary_key": Counter([frozenset(primary.get("constrained_columns") or ())]),
            "unique": Counter(
                frozenset(constraint["column_names"])
                for constraint in inspector.get_unique_constraints(table)
            ),
            "foreign_key": Counter(
                frozenset(
                    zip(
                        foreign["constrained_columns"],
                        (
                            f"{foreign['referred_table']}.{column}"
                            for column in foreign["referred_columns"]
                        ),
                        strict=True,
                    )
                )
                for foreign in inspector.get_foreign_keys(table)
            ),
            "index": Counter(
                frozenset(index["column_names"])
                for index in inspector.get_indexes(table)
                if index.get("column_names")
            ),
        }
    finally:
        engine.dispose()


def _render_keys(counter: Counter[frozenset[Any]]) -> list[str]:
    """把键集合渲染成可读且**稳定排序**的字符串（进断言消息，便于逐字留证）。"""
    rendered: list[str] = []
    for key in counter.elements():
        parts: list[str] = []
        for item in key:
            if isinstance(item, tuple):
                local, remote = item
                parts.append(f"{local} -> {remote}")
            else:
                parts.append(str(item))
        rendered.append("{" + ", ".join(sorted(parts)) + "}")
    return sorted(rendered)


def test_the_orm_and_migrated_table_shapes_agree_key_by_key_in_both_directions(
    tmp_path: Path,
) -> None:
    """**ORM↔迁移表结构一致性**（键集合逐项对齐）：ORM 声明 ↔ 真 alembic 迁移出来的库，
    **双向**。

    比四类键 —— 主键列集合 / UNIQUE 列集合多重集 / 外键（本地列 → 引用表.引用列）/ 索引
    列集合多重集；覆盖 ``KEY_TABLES`` 五张表（§16.1 四张 + 首轮返修的 ``judgment_run``）。

    两个方向各一条断言：先「ORM 有、库里没有」（迁移漏建 / ORM 多声明），再「库里有、
    ORM 没有」（迁移建多了 / ORM 漏声明 / ``downgrade`` 残骸）。单向比对在本项目已经漏过
    一次 live-only UNIQUE，所以两条都要在。

    ### 本用例**不是** M4「复用键集合」的证据（第五轮返修 ④ 的定名更正）

    它守的是**表结构**（DDL 层面的键有没有建齐），与 M4 那条缺陷完全不是一件事：
    M4 说的是**运行时**「库里既有行的 ``record_key`` 集合 == 本次要写的集合」才准复用
    （``judgment_service._existing_run``），那是**数据**比对，不是 **DDL** 比对。
    上一版索引把本用例登记成 M4 的闭合证据 —— 那是**用表结构守卫冒充复用守卫**，
    已被独立复核点名。M4 的证据见
    ``tests/unit/test_judgment_access_service.py`` 的
    ``test_a_rewritten_record_key_refuses_the_reuse`` 与
    ``test_a_renamed_record_key_among_two_records_refuses_the_reuse``。

    本用例照旧保留（它钉的是另一件真事：迁移漏建 UNIQUE / 多建索引 / ``downgrade``
    残骸，这些**只有** DDL 比对抓得到），但**单独命名、单独登记**，不再挂在 M4 名下。
    """
    db_path = _migrated(tmp_path)

    # 非真空守卫之一：比对范围必须**恰是** ``judgment_tables`` 声明的全部表。
    assert _orm_declared_tables() == KEY_TABLES, (
        f"比对范围与 ORM 声明不符：{sorted(KEY_TABLES ^ _orm_declared_tables())}"
    )

    tables = sorted(KEY_TABLES)
    orm_side = {table: _orm_keys(table) for table in tables}
    live_side = {table: _live_keys(db_path, table) for table in tables}

    # 非真空守卫：「两边都空」也相等，光看相等看不出比对范围已经塌了。
    for table in tables:
        assert orm_side[table]["primary_key"], f"{table}：ORM 主键为空，比对退化了"
        assert live_side[table]["primary_key"], f"{table}：库里没有主键，表真的在吗？"
    for (table, kind), anchor in sorted(KEY_SET_ANCHORS.items()):
        assert orm_side[table][kind][anchor] >= 1, f"锚点未命中（ORM 侧）：{table}.{kind}"
        assert live_side[table][kind][anchor] >= 1, f"锚点未命中（库里）：{table}.{kind}"

    orm_only: list[str] = []
    live_only: list[str] = []
    for table in tables:
        for kind in KEY_KINDS:
            missing_in_db = orm_side[table][kind] - live_side[table][kind]
            missing_in_orm = live_side[table][kind] - orm_side[table][kind]
            if missing_in_db:
                orm_only.append(
                    f"  {table}.{kind}：ORM 声明了、库里没有 -> "
                    f"{', '.join(_render_keys(missing_in_db))}"
                )
            if missing_in_orm:
                live_only.append(
                    f"  {table}.{kind}：库里有、ORM 没声明 -> "
                    f"{', '.join(_render_keys(missing_in_orm))}"
                )

    assert not orm_only, "键集合漂移（迁移漏建 / ORM 多声明）：\n" + "\n".join(orm_only)
    assert not live_only, "键集合漂移（迁移建多了 / ORM 漏声明 / downgrade 残骸）：\n" + "\n".join(
        live_only
    )


# -- 4. Decimal 不落 Float --------------------------------------------------------------


def test_measured_is_text_not_float(tmp_path: Path) -> None:
    """§9.2：Decimal 一律 ``Text``（十进制文本），**不得** Float —— 反射出来的类型说了算。"""
    db_path = _migrated(tmp_path)
    measured = _column_type(db_path, "judgment_item", "measured")
    assert isinstance(measured, Text), f"measured 应为 Text 类，实测 {measured!r}"
    assert not isinstance(measured, Float), f"measured 不得是 Float 类，实测 {measured!r}"
    assert "FLOAT" not in str(measured).upper(), f"measured 渲染成了浮点：{measured!r}"


# -- 5. env.py 登记守卫 -------------------------------------------------------------------


def test_migrations_env_registers_the_judgment_tables() -> None:
    """§2 第 11 条：env.py 不 import 表模块 ⇒ ``alembic check`` 会把 4 张表判成 DROP。"""
    assert ENV_PY.is_file(), f"迁移 bootstrap 缺失：{ENV_PY}"
    source = ENV_PY.read_text(encoding="utf-8")
    assert "judgment_tables" in source, "env.py 未登记 judgment_tables（alembic check 会漂移）"


# -- 6. 不许碰 dev 库 -----------------------------------------------------------------------


def test_the_migration_target_is_the_temp_database(tmp_path: Path) -> None:
    """§22：子进程拿到的 ``DB_URL`` 指向 ``tmp_path``，且不是开发库。"""
    db_path = tmp_path / "syn-judgment-migration.db"
    url = _alembic_env(db_path)["DB_URL"]
    assert url == f"sqlite:///{db_path}", url
    assert str(tmp_path) in url, url
    assert url != DEV_DB_URL, url
    assert "var/inspection.db" not in url, url


def test_the_dev_database_is_not_touched_by_this_test() -> None:
    """同族守卫：环境里没有指向开发库的 URL（照 ``test_migration_tempdb.py`` 的写法）。"""
    dev_db = ROOT / "var" / "inspection.db"
    if not dev_db.exists():
        return
    assert DEV_DB_URL not in " ".join(str(value) for value in os.environ.values())


# -- 7. 有存量行时的加列守卫（第四轮返修：两枚快照列的真实缺陷）------------------------


def _seed_run_rows(db_path: Path, count: int = 2) -> tuple[str, ...]:
    """在 ``RUN_AUDIT_REVISION`` 的库里插 ``count`` 行 ``judgment_run``。

    按那一版的**真实列形状**给全 NOT NULL 列 —— 漏给 ``finished_at`` 会先炸在
    INSERT 上，报的错与迁移无关，用例就假红了（第四轮主理人自己踩过这个坑）。
    """
    ids = tuple(f"syn-live-{index}" for index in range(1, count + 1))
    connection = sqlite3.connect(db_path)
    try:
        connection.executemany(
            "INSERT INTO judgment_run (id, batch_id, spec_version, policy_version,"
            " input_digest, status, record_count, is_current, started_at, finished_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    run_id,
                    "syn-live-batch",
                    "SYN-SPEC-LIVE",
                    "syn-policy-digest",
                    f"syn-input-digest-{index}",
                    "ok",
                    0,
                    1,
                    "2026-01-01T00:00:00",
                    "2026-01-01T00:00:01",
                )
                for index, run_id in enumerate(ids, start=1)
            ],
        )
        connection.commit()
    finally:
        connection.close()
    return ids


def _run_row_ids(db_path: Path) -> list[str]:
    """只读主键。downgrade 之后列会少掉，查列的助手在这时用不得。"""
    connection = sqlite3.connect(db_path)
    try:
        return [row[0] for row in connection.execute("SELECT id FROM judgment_run ORDER BY id")]
    finally:
        connection.close()


def _run_row_values(db_path: Path) -> list[tuple[str, str, str]]:
    """读出 ``(id, input_snapshot, context_snapshot)``，按 id 定序。

    只在两列都存在的版本上调用（head / ``INPUT_SNAPSHOT_REVISION`` 之后）；再往下降
    ``context_snapshot`` 就没了，那时用 ``_run_row_ids``。
    """
    connection = sqlite3.connect(db_path)
    try:
        return list(
            connection.execute(
                "SELECT id, input_snapshot, context_snapshot FROM judgment_run ORDER BY id"
            )
        )
    finally:
        connection.close()


def _leftover_temp_tables(db_path: Path) -> list[str]:
    connection = sqlite3.connect(db_path)
    try:
        return [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE '_alembic_tmp%'"
            )
        ]
    finally:
        connection.close()


def test_a_live_run_table_survives_adding_the_two_snapshot_columns(tmp_path: Path) -> None:
    """**有存量行**时给 ``judgment_run`` 加 NOT NULL 列不得撞 NOT NULL 违例。

    缺陷形状（第四轮实测复现，两枚迁移各犯一次）：``batch_alter_table(recreate="always")``
    的数据拷贝是 ``INSERT INTO _alembic_tmp_judgment_run (<旧列>) SELECT <旧列> FROM
    judgment_run`` —— **新列不在拷贝清单里**，只能靠建表时挂的 ``DEFAULT`` 兜底；而同一
    batch 块里紧随的 ``alter_column(server_default=None)`` 会让落库的 DDL **不带**这个
    缺省 ⇒ 只要表里有存量行，upgrade 就撞 ``NOT NULL constraint failed``，版本卡住升不上来。

    **空表不撞** —— 这正是它当初逃过验证的原因：本文件其余往返用例全部跑在全新空库上，
    所以「往返用例通过」只证明**空库**可逆，**推不出**「有行状态也安全」。这条用例补的
    就是那个覆盖缺口。

    断言口径：存量行没有历史快照可恢复，两列一律**兜成空串**；因此这里写死 ``== ""``，
    **不是**「往返后内容不变」。
    """
    db_path = tmp_path / "syn-live-rows.db"

    stopped = _alembic(db_path, "upgrade", RUN_AUDIT_REVISION)
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr
    assert "input_snapshot" not in _columns(db_path, "judgment_run")

    ids = _seed_run_rows(db_path, count=2)

    # 修前：这一步撞 NOT NULL constraint failed，alembic_version 卡在 RUN_AUDIT_REVISION。
    upgraded = _alembic(db_path, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr

    assert {"input_snapshot", "context_snapshot"} <= _columns(db_path, "judgment_run")
    assert [row[0] for row in _run_row_values(db_path)] == list(ids), "存量行一条都不能丢"
    for run_id, input_snapshot, context_snapshot in _run_row_values(db_path):
        assert input_snapshot == "", f"{run_id} 的 input_snapshot 应兜成空串：{input_snapshot!r}"
        assert context_snapshot == "", (
            f"{run_id} 的 context_snapshot 应兜成空串：{context_snapshot!r}"
        )
    assert _leftover_temp_tables(db_path) == [], "recreate 的临时表没清干净"

    checked = _alembic(db_path, "check")
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert "No new upgrade operations detected." in checked.stdout + checked.stderr


def test_a_live_run_table_survives_the_round_trip_back_and_forth(tmp_path: Path) -> None:
    """有存量行时的**往返**：降到 ``INPUT_SNAPSHOT_REVISION`` 摘掉 ``context_snapshot`` 再升回来。

    只降到 ``96e4164b5838`` 就往回 —— 再往下降会碰到 M3 那些更旧的迁移，它们不在本轮
    改动面上，让它们参与只会把这条用例绑在与本缺陷无关的历史行为上。
    """
    db_path = tmp_path / "syn-live-roundtrip.db"

    assert _alembic(db_path, "upgrade", RUN_AUDIT_REVISION).returncode == 0
    ids = _seed_run_rows(db_path, count=2)
    assert _alembic(db_path, "upgrade", "head").returncode == 0

    downgraded = _alembic(db_path, "downgrade", INPUT_SNAPSHOT_REVISION)
    assert downgraded.returncode == 0, downgraded.stdout + downgraded.stderr
    assert "context_snapshot" not in _columns(db_path, "judgment_run"), "downgrade 应摘掉该列"
    assert _run_row_ids(db_path) == list(ids), "downgrade 不得丢行"

    upgraded = _alembic(db_path, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    assert {"input_snapshot", "context_snapshot"} <= _columns(db_path, "judgment_run")
    assert _run_row_ids(db_path) == list(ids), "往返后行必须还在"
    for run_id, input_snapshot, context_snapshot in _run_row_values(db_path):
        assert input_snapshot == "", f"{run_id} 往返后 input_snapshot 应为空串：{input_snapshot!r}"
        assert context_snapshot == "", (
            f"{run_id} 往返后 context_snapshot 应为空串：{context_snapshot!r}"
        )

    checked = _alembic(db_path, "check")
    assert checked.returncode == 0, checked.stdout + checked.stderr
