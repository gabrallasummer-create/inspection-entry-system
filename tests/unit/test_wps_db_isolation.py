"""M5-a §11.6 五守卫：独立 MetaData 与真实库隔离（G1–G5）。

对应 `docs/reports/M5-a-WorkBuddy实施范围.md` §11.6 的守卫表：

    G1  wps_sync_operation 不在 Base.metadata.tables
    G2  测试只连 tmp_path 下的 SQLite；开发库 (size, mtime) 前后未变
    G3  create_all 只建本表
    G4  不继承开发库 DSN（本段为静态形态：适配层不得自行取环境或建 engine）
    G5  生产路径无默认 DSN：仓储必须显式注入；config/settings.py 不新增数据库相关键
        （2026-10-10 起按**语义 + 字段白名单**判定，不再钉整文件 sha256 ——
        阶段 3 已获授权改这两个文件的非数据库键，整文件 sha 作为代理指标已失效）

    G6  ⚠️ **M5-b-1 追加**（UF-1 / §1B）：生产路径已注册第二元数据，且**本次会话真实
        碰过的**每一个 SQLite 目标都落在受控根内 —— 连接目标靠 **CPython 审计事件层**
        观测，理由见下方 `G6_NOTE`。

**阶段 1 边界**：G4 的「子进程显式传 DSN、不依赖父进程 env」这一半依赖跨进程恢复，
属阶段 2（`C3-26` / `tests/contract/test_wps_restart_recovery.py`），本段**不做**，
在证据里列为待执行。
"""

from __future__ import annotations

import ast
import hashlib
import sys
from collections.abc import Iterable
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, inspect

from src.adapters.wps.sync_log import (
    WpsSyncBase,
    WpsSyncOperation,
    WpsSyncOperationRepository,
    create_wps_sync_tables,
)
from src.infrastructure.db.base import Base

ROOT = Path(__file__).resolve().parents[2]
WPS_DIR = ROOT / "src" / "adapters" / "wps"
DEV_DB = ROOT / "var" / "inspection.db"

# 2026-10-10 **失效说明**（下列判定方式已取代原「两文件指纹必须保持原值」）
# ---------------------------------------------------------------------------
# 阶段 3 被授权在 `config/settings.py` / `.env.example` 新增**非数据库**配置键
# （《M5-a 阶段 3 限定执行裁定》）。原先用整文件 sha256 钉这两个文件，
# 是拿它当「没新增数据库键」的**代理指标** —— 现已失效：
#   * **误报**：加任意一个合法新键都会让它变红；
#   * **漏报**：真新增了数据库键时它同样只红一次，无法区分意图。
# 故改为**直接断言意图**（两道，① 主防线、② 附加项）：
#   ① 字段集合**恰好**等于「改前基线 ∪ 且仅这四新键」—— 枚举白名单，
#      **不依赖任何键名子串猜测**；
#   ② 新增键不得带数据库 / DSN 语义。
#
# 保留：`BASELINE_DB_BASE_SHA`（`src/infrastructure/db/base.py` 仍在禁改清单）。
BASELINE_DB_BASE_SHA = "ba71d05c75273015b43d5a128daae04583f4f4605c2e835191bfcd6b7d222b8b"

# 改前（2026-10-10 实算）`Settings.model_fields` 的**完整**字段集合（35 个）。
BASELINE_SETTINGS_FIELDS: frozenset[str] = frozenset(
    {
        "app_env",
        "log_level",
        "db_url",
        "redis_url",
        "ocr_provider",
        "ocr_confidence_threshold",
        "enable_cloud_ocr",
        "wps_mode",
        "wps_app_id",
        "wps_app_secret",
        "wps_redirect_uri",
        "wps_sheet_backend",
        "wps_qps_limit",
        "wps_default_file_id",
        "model_confidence_auto_accept",
        "model_confidence_review",
        "model_ambiguity_margin",
        "enable_cloud_llm",
        "llm_base_url",
        "llm_api_key",
        "llm_model",
        "storage_backend",
        "storage_local_path",
        "ingestion_max_batch_attempts",
        "ingestion_max_stage_attempts",
        "ingestion_allowed_extensions",
        "ingestion_max_file_bytes",
        "ingestion_max_pages",
        "pdf_ingest_enabled",
        "pdf_render_dpi",
        "pdf_render_max_dpi",
        "pdf_max_page_pixels",
        "pdf_max_document_bitmap_bytes",
        "pdf_page_render_timeout_seconds",
        "pdf_document_render_timeout_seconds",
    }
)

# 阶段 3 **唯一**获准新增的四个键（§11.3 #24 / 本裁定）。
STAGE3_NEW_FIELDS: frozenset[str] = frozenset(
    {
        "wps_token_refresh_margin_seconds",
        "wps_retry_max_attempts",
        "wps_retry_backoff_base_seconds",
        "wps_retry_backoff_max_seconds",
    }
)

# C1b 五键及 step-12a 补登的 Vision 两键（方案 A，仅登记已存在配置）。
C1B_NEW_FIELDS: frozenset[str] = frozenset(
    {
        "wps_api_base_url",
        "wps_timeout_connect",
        "wps_timeout_read",
        "wps_timeout_write",
        "wps_timeout_pool",
        "vision_probe_binary",
        "vision_probe_binary_sha256",
    }
)

# M8-2 使用可选的私有通讯录角色快照路径。
M8_ROLE_MAPPING_FIELDS = frozenset({"wps_role_mapping_path"})
M8_DEPLOYMENT_FIELDS = frozenset(
    {"s3_endpoint_url", "s3_bucket", "s3_access_key_id", "s3_secret_access_key"}
)

# 既有数据库相关键的**默认值**基线（2026-10-10 实算）—— 本次改动后必须逐字一致。
BASELINE_DB_DEFAULTS: dict[str, SecretStr] = {
    "db_url": SecretStr("sqlite:///./var/inspection.db"),
    "redis_url": SecretStr("redis://127.0.0.1:6379/0"),
}

# `.env.example` 里**改前**（2026-10-10 实算）的 `WPS_*` 键集合（7 个）。
BASELINE_ENV_EXAMPLE_WPS_KEYS: frozenset[str] = frozenset(
    {
        "WPS_MODE",
        "WPS_APP_ID",
        "WPS_APP_SECRET",
        "WPS_REDIRECT_URI",
        "WPS_SHEET_BACKEND",
        "WPS_QPS_LIMIT",
        "WPS_DEFAULT_FILE_ID",
    }
)

# 阶段 3 在 `.env.example` 侧**唯一**获准新增的四个键（= 上述四键的大写形式）。
STAGE3_ENV_NEW_KEYS: frozenset[str] = frozenset(
    {
        "WPS_TOKEN_REFRESH_MARGIN_SECONDS",
        "WPS_RETRY_MAX_ATTEMPTS",
        "WPS_RETRY_BACKOFF_BASE_SECONDS",
        "WPS_RETRY_BACKOFF_MAX_SECONDS",
    }
)

# C1b 在 `.env.example` 侧获准新增的五个键。
C1B_ENV_NEW_KEYS: frozenset[str] = frozenset(
    {
        "WPS_API_BASE_URL",
        "WPS_TIMEOUT_CONNECT",
        "WPS_TIMEOUT_READ",
        "WPS_TIMEOUT_WRITE",
        "WPS_TIMEOUT_POOL",
    }
)

# 适配层不得自行取环境、建 engine 或引用配置里的 DSN。
FORBIDDEN_SOURCE_TOKENS = (
    "os.environ",
    "getenv",
    "create_engine(",
    "db_url",
    "from config.settings import",
)


def _sha(rel: str) -> str:
    return hashlib.sha256((ROOT / rel).read_bytes()).hexdigest()


# ----------------------------------------------------------------------------- G1


def test_g1_sync_table_is_absent_from_shared_metadata() -> None:
    # 先导入本表模型，确保它已在自己的 MetaData 上注册。
    assert "wps_sync_operation" in WpsSyncBase.metadata.tables
    # 共享迁移元数据里仍不得出现它（元数据隔离）。
    assert "wps_sync_operation" not in Base.metadata.tables
    assert WpsSyncOperation.__table__.metadata is not Base.metadata


def test_g1_model_does_not_subclass_the_shared_base() -> None:
    assert not issubclass(WpsSyncOperation.__mro__[1], Base)  # type: ignore[misc]
    assert WpsSyncBase is not Base


# ----------------------------------------------------------------------------- G2


@pytest.mark.parametrize("db_state", ["checkout", "absent", "present"])
def test_g2_tests_only_touch_tmp_path_and_leave_dev_db_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db_state: str
) -> None:
    """目标落在 `tmp_path` 内，且 `(size, mtime)` 前后一致 —— **二级旁证，不是主证据**。

    ⚠️ **措辞纠正（M5-b-1 §4.2）**：本断言**只能**证明「在这两个采样时刻之间，该文件被
    登记的字节数与元信息没有变化」。它**证明不了**「期间没有被打开过连接」「期间没有被
    只读访问」「期间没有被打开但未写回」—— SQLite 以只读方式打开既不改 size 也不改
    mtime，`SELECT` 也一样不留痕。「没连过开发库」的主证据是**连接目标的拦截与留证**
    （见 G6 与本形式入选的 guard），不是这里的哈希比对。

    断言本身保留不删：它成本为零，仍能抓住「真的写了」这一类最严重的情况。
    """
    if db_state != "checkout":
        sentinel = tmp_path / "development-db-sentinel"
        if db_state == "present":
            sentinel.write_bytes(b"synthetic metadata sentinel")
        monkeypatch.setattr(sys.modules[__name__], "DEV_DB", sentinel)

    def dev_db_metadata() -> tuple[int, int] | None:
        try:
            metadata = DEV_DB.stat()
        except FileNotFoundError:
            return None  # A clean checkout must keep the development DB absent.
        return metadata.st_size, metadata.st_mtime_ns

    before = dev_db_metadata()
    db_file = tmp_path / "wps-sync.sqlite"
    engine = create_engine(f"sqlite:///{db_file}")
    try:
        assert str(engine.url).startswith(f"sqlite:///{tmp_path}")
        create_wps_sync_tables(engine)
        with engine.begin() as connection:  # 真连一次，确保不是纸面断言
            assert inspect(connection).get_table_names() == ["wps_sync_operation"]
    finally:
        engine.dispose()
    after = dev_db_metadata()
    assert before == after, f"开发库被改动：{before} → {after}"


# ----------------------------------------------------------------------------- G3


def test_g3_create_all_builds_only_this_table(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'g3.sqlite'}")
    try:
        create_wps_sync_tables(engine)
        with engine.begin() as connection:
            assert set(inspect(connection).get_table_names()) == {"wps_sync_operation"}
    finally:
        engine.dispose()


# ----------------------------------------------------------------------------- G4


def test_g4_adapter_layer_never_picks_up_a_dsn_by_itself() -> None:
    offenders: list[str] = []
    for path in sorted(WPS_DIR.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for token in FORBIDDEN_SOURCE_TOKENS:
            if token in text:
                offenders.append(f"{path.name}:{token}")
    assert offenders == [], offenders


# ----------------------------------------------------------------------------- G5


def _database_semantic_keys(field_names: Iterable[str]) -> list[str]:
    """从字段名里挑出"带数据库 / DSN 语义"的键（G5 的**附加项**，非唯一防线）。

    为什么分强弱两档
    ----------------
    * **强判** `db` / `dsn` / `database`：命中即判红。
    * **弱判** `url`：命中**且**不含豁免子串
      （`webhook` / `callback` / `notify` / `base`）才判红
      —— 回调地址不是 DSN，不能因为含 `url` 就被拦。
    * 只扫 `wps_*`：既有 `db_url` / `redis_url` 是 M1 就存在的数据库键，
      **不在本守卫射程内**（本守卫只管"新增"）。
    """
    strong = ("db", "dsn", "database")
    weak = "url"
    exempt = ("webhook", "callback", "notify", "base")
    offenders: list[str] = []
    for name in field_names:
        if not name.startswith("wps_"):
            continue
        lowered = name.lower()
        is_strong = any(token in lowered for token in strong)
        is_weak = weak in lowered and not any(token in lowered for token in exempt)
        if is_strong or is_weak:
            offenders.append(name)
    return offenders


def _env_wps_keys(text: str) -> frozenset[str]:
    """从 `.env.example` 文本里抽出所有 `WPS_*` 键名（跳过注释行与空行）。"""
    keys: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, sep, _ = stripped.partition("=")
        if sep and name.startswith("WPS_"):
            keys.add(name)
    return frozenset(keys)


def test_g5_no_new_database_settings() -> None:
    """G5：生产路径无默认 DSN ⇒ `config/settings.py` 不新增数据库相关键。

    **主防线 = ① 字段白名单（集合相等）**：当前 `Settings.model_fields` 的键集合
    必须**恰好**等于「改前基线集合 ∪ 各阶段明确登记的新增键」。多一个、少一个都红，
    且**不依赖任何键名子串猜测**。
    **附加项 = ② 新增键无 DB/DSN 语义、③ 既有 DB 默认值未改**。
    **保留**：`src/infrastructure/db/base.py` 的 sha 断言（仍在禁改清单）。
    """
    from config.settings import Settings

    field_names = frozenset(Settings.model_fields)
    env_text = (ROOT / ".env.example").read_text(encoding="utf-8")

    allowed_new = STAGE3_NEW_FIELDS | C1B_NEW_FIELDS | M8_ROLE_MAPPING_FIELDS | M8_DEPLOYMENT_FIELDS

    # ---- 反向自检（**先自检再断言**：证明这条守卫不是恒绿的） ----------------
    # ① 语义检查能抓住真带 DB 语义的键
    assert _database_semantic_keys(("wps_mode", "wps_db_dsn")) == ["wps_db_dsn"]
    assert _database_semantic_keys(("wps_sheet_backend", "wps_target_database")) == [
        "wps_target_database"
    ]
    assert _database_semantic_keys(("wps_mode", "wps_sync_db_url")) == ["wps_sync_db_url"]
    # ② 语义检查不得误伤回调地址类 `url` 键（false positive 防线）
    assert _database_semantic_keys(("wps_webhook_url",)) == []
    assert _database_semantic_keys(("wps_callback_url",)) == []
    # ③ 既有的非 `wps_*` 数据库键不在射程内（不得误报）
    assert _database_semantic_keys(("db_url", "redis_url")) == []
    # ④ 白名单机制本身能抓住"多一个键"与"少一个键"（证明 ① 不是恒绿）
    assert (field_names | {"wps_base_url"}) - BASELINE_SETTINGS_FIELDS != allowed_new
    assert BASELINE_SETTINGS_FIELDS - (field_names - {"wps_mode"}) == frozenset({"wps_mode"})
    # ⑤ 确认拿到的是本工程的 Settings（不是空集合 / 不是别的类）
    assert "db_url" in field_names
    assert len([n for n in field_names if n.startswith("wps_")]) >= 7

    # ---- 正式断言 ----------------------------------------------------------
    # ① 主防线：`Settings` 字段集合 == 改前基线 ∪ 各阶段明确登记的新增键
    added = field_names - BASELINE_SETTINGS_FIELDS
    assert added == allowed_new, f"出现未获批准的新增配置键：{sorted(added)}"
    removed = BASELINE_SETTINGS_FIELDS - field_names
    assert removed == frozenset(), f"既有配置键被删除：{sorted(removed)}"

    # ①' 主防线（env 侧同样按"基线 + 四键"）：
    env_keys = _env_wps_keys(env_text)
    env_added = env_keys - BASELINE_ENV_EXAMPLE_WPS_KEYS
    assert env_added == STAGE3_ENV_NEW_KEYS | C1B_ENV_NEW_KEYS, (
        f"`.env.example` 出现未获批准的新增 WPS_* 键：{sorted(env_added)}"
    )
    env_removed = BASELINE_ENV_EXAMPLE_WPS_KEYS - env_keys
    assert env_removed == frozenset(), f"`.env.example` 既有 WPS_* 键被删除：{sorted(env_removed)}"
    # ①'' 可选角色快照以注释示例登记，复制模板时保留本机兼容模式。
    assert "# WPS_ROLE_MAPPING_PATH=" in env_text
    assert env_keys == frozenset(
        name.upper() for name in field_names - M8_ROLE_MAPPING_FIELDS if name.startswith("wps_")
    )

    # ② 附加项：新增键不得带数据库 / DSN 语义
    offenders = _database_semantic_keys(sorted(allowed_new))
    assert offenders == [], offenders

    # ③ 附加项：既有数据库配置的默认值保持原样
    for name, want in BASELINE_DB_DEFAULTS.items():
        got = Settings.model_fields[name].default
        assert got == want, f"既有数据库配置 {name} 默认值被改动：{got!r} != {want!r}"

    # ④ 保留：`base.py` 的 sha 断言
    assert _sha("src/infrastructure/db/base.py") == BASELINE_DB_BASE_SHA


def test_g5_repository_requires_an_explicit_session() -> None:
    with pytest.raises(TypeError):
        WpsSyncOperationRepository()  # type: ignore[call-arg]


# ----------------------------------------------------------------------------- G6
#
# G6_NOTE —— 为什么这批断言挂在**审计事件层**上，而不是去猴补 `sqlite3.connect`
# --------------------------------------------------------------------------
# 猴补只改写**一个命名空间**里的那个名字。实测（`outputs/m5b-verify/` 的别名探针）：
# `_sqlite3.connect` 这个 C 函数同时挂在 `sqlite3` / `sqlite3.dbapi2` / `_sqlite3`
# 三个**可写**命名空间里，只改其中一个，另外两个仍是原函数；而 SQLAlchemy 的 pysqlite
# 方言恰好取的是 `sqlite3.dbapi2`（`dialects/sqlite/pysqlite.py` 的 `import_dbapi`），
# 正好是被漏掉的那一支；`from sqlite3.dbapi2 import connect` 这类**早绑定**快照更是
# 补哪一处都追不回来。
#
# `sqlite3.connect` **审计事件**由 sqlite3 的 C 扩展内部抛出 ⇒ 与调用方走的是哪个别名
# 无关，且发生在**打开文件之前**。所以这里用它做"观测"，前置门的 guard 用它做"拦截"。
#
# ⚠️ 口径收紧：这一节只证明「**本次会话经由标准 DBAPI 真实碰过的**目标都在受控根内」。
# 它**不**宣称覆盖 SQLAlchemy 的全部连接路径 —— 那需要全量枚举所有方言与入口，没做。

G6_NOTE = "see comment block above: audit hook, not monkeypatch"

_RECORDING = False
_OBSERVED: list[str] = []
_HOOK_INSTALLED = False


def _install_target_recorder() -> None:
    """装一个**只记录、不拦截**的审计钩子；整个进程只装一次。

    CPython 的审计钩子**无法卸载**，所以这里不能"用完就摘"。折中是装一次、用一个布尔开关
    控制是否记入 —— 开关关着的时候钩子立刻返回，不会给后续上千个用例带来可观开销。
    """

    def _recorder(event: str, args: tuple[object, ...]) -> None:
        if event != "sqlite3.connect" or not _RECORDING:
            return
        _OBSERVED.append(str(args[0]))

    global _HOOK_INSTALLED
    if not _HOOK_INSTALLED:
        sys.addaudithook(_recorder)
        _HOOK_INSTALLED = True


def _escapees(targets: Iterable[str], root: Path) -> list[str]:
    """挑出**不在**受控根里的目标；先 `resolve()` 再判定（符号链接 / `..` 都会被展开）。"""
    resolved_root = root.resolve()
    outside: list[str] = []
    for raw in targets:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = Path.cwd() / candidate
        if not candidate.resolve().is_relative_to(resolved_root):
            outside.append(raw)
    return outside


def _escapes_via_symlink(candidate: Path, root: Path) -> bool:
    """`candidate` 是否在受控根**之内**、却经符号链接指到了根**之外**。

    这正是 §4.3 C-3 要压的那条：判定必须在 `resolve()` **之后**做，
    只看字面路径会把"根内的链接、根外的实体"判成安全。
    """
    return candidate.is_symlink() and not candidate.resolve().is_relative_to(root.resolve())


def test_g6_the_escape_helpers_are_not_vacuous(tmp_path: Path) -> None:
    """反向自检：两个助手必须**会红**，否则下一条用例的绿没有意义。"""
    # ① 受控根外的目标必须被挑出来（只是字符串比对，**不会对它发起连接**）。
    assert _escapees([str(DEV_DB)], tmp_path) == [str(DEV_DB)]
    assert _escapees([str(tmp_path / "inside.sqlite")], tmp_path) == []
    # ② 指向根外的符号链接必须判成"越界"；指向根内的不得误判。
    outside = tmp_path.parent / "g6-outside.sqlite"
    link = tmp_path / "escape.sqlite"
    link.symlink_to(outside)
    inside = tmp_path / "real.sqlite"
    inside.write_text("", encoding="utf-8")
    internal_link = tmp_path / "internal.sqlite"
    internal_link.symlink_to(inside)
    assert _escapes_via_symlink(link, tmp_path) is True
    assert _escapes_via_symlink(internal_link, tmp_path) is False


def test_g6_targets_touched_in_this_session_stay_inside_the_controlled_root(
    tmp_path: Path,
) -> None:
    """§1B P4-a：真实碰过的 SQLite 目标必须全部落在受控根内，且一个都没走到开发库。"""
    global _RECORDING
    _install_target_recorder()
    _OBSERVED.clear()
    _RECORDING = True
    try:
        engine = create_engine(f"sqlite:///{tmp_path / 'g6.sqlite'}")
        try:
            create_wps_sync_tables(engine)
            with engine.begin() as connection:  # 真连一次：`sqlite3.connect` 事件由此触发
                assert inspect(connection).get_table_names() == ["wps_sync_operation"]
        finally:
            engine.dispose()
    finally:
        _RECORDING = False

    # 非空锚点：一条都没观测到等于"比对零次"，那种绿没有意义。
    assert _OBSERVED, "审计钩子没有观测到任何 sqlite3.connect ⇒ 这条用例是空守卫"
    offenders = _escapees(_OBSERVED, tmp_path)
    assert offenders == [], f"本次会话碰到了受控根之外的目标：{offenders}"
    assert str(DEV_DB) not in {str(Path(item)) for item in _OBSERVED}


def test_g6_the_production_path_registers_the_sync_metadata() -> None:
    """§1B P4-a（前半）：`wps_sync_operation` 必须进 autogenerate 的比对范围。

    漏注册的后果不是"少建一张表"，而是 `alembic check` 会把它判成"库里有、模型没有"
    ⇒ 提议 `remove_table` ⇒ 一次 destructive drift。这里（像 `test_migrations_autogen…`
    那样）用 **AST** 而不是子串匹配：自动格式化把 import 折行重组之后仍然成立。
    """
    source = (ROOT / "src" / "infrastructure" / "db" / "migrations" / "env.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "src.infrastructure.db":
            imported.update(alias.name for alias in node.names)
    assert "wps_sync_registration" in imported, sorted(imported)

    targets = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "target_metadata" for t in node.targets)
    ]
    assert len(targets) == 1, "target_metadata 应当只被赋值一次"
    rendered = ast.unparse(targets[0].value)
    assert "Base.metadata" in rendered, rendered
    assert "WpsSyncBase.metadata" in rendered, rendered

    # 运行时复核：注册模块确实导出的是**那个独立** MetaData（不是 Shared Base）。
    from src.infrastructure.db import wps_sync_registration

    assert wps_sync_registration.WpsSyncBase is WpsSyncBase
    assert wps_sync_registration.WpsSyncBase.metadata is not Base.metadata
    assert "wps_sync_operation" in wps_sync_registration.WpsSyncBase.metadata.tables
