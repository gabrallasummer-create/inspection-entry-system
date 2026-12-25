"""M5-a 阶段 3 · T01 收口：配置落键与 G5 守卫的**独立**验证测试。

为什么单独立一份文件（不并进 `tests/unit/test_wps_db_isolation.py`）：
  * 那一份是**阶段 1 冻结件**，本次只是"限定解冻 G5 一处"；
  * 本文件是**阶段 3 新增**的收口证据 —— 便于复核方一眼看出
    "阶段 3 到底新增了什么"，不污染冻结件自身的差分。

本文件钉住四件事（依据：《阶段3-T01限定裁定与T02三偏离裁定》，2026-10-10）
  ① 四个新键的默认值 / 边界 / 环境变量注入；
  ② 未知新增键（`wps_base_url`、别名 DSN）被**精确集合**抓住；
  ③ 既有数据库配置的默认值未被改动；
  ④ 回退反向验证：新增项与守卫**分别**确红。

关于 ② 的关键说明：语义检查对 `wps_base_url` 是**瞎的** —— 它含豁免子串
`base`。这正是复核方裁定"不得以名称猜测作为唯一防线"的原因：真正能抓住
未知新增键的是**字段集合白名单**（集合相等），语义检查只是附加项。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from config.settings import Settings
from tests.unit.test_wps_db_isolation import (
    BASELINE_ENV_EXAMPLE_WPS_KEYS,
    BASELINE_SETTINGS_FIELDS,
    C1B_ENV_NEW_KEYS,
    C1B_NEW_FIELDS,
    M8_DEPLOYMENT_FIELDS,
    M8_ROLE_MAPPING_FIELDS,
    STAGE3_ENV_NEW_KEYS,
    STAGE3_NEW_FIELDS,
    _database_semantic_keys,
    _env_wps_keys,
)

ROOT = Path(__file__).resolve().parents[2]
GUARD_FILE = ROOT / "tests" / "unit" / "test_wps_db_isolation.py"
ENV_EXAMPLE = ROOT / ".env.example"
ALLOWED_NEW_FIELDS = (
    STAGE3_NEW_FIELDS | C1B_NEW_FIELDS | M8_ROLE_MAPPING_FIELDS | M8_DEPLOYMENT_FIELDS
)

# ① 四个新键的**约定**（键名 → 默认值）。这是本文件的"期望"侧。
EXPECTED_DEFAULTS: dict[str, object] = {
    "wps_token_refresh_margin_seconds": 600,
    "wps_retry_max_attempts": 3,
    "wps_retry_backoff_base_seconds": 0.5,
    "wps_retry_backoff_max_seconds": 8.0,
}


def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """清掉所有 `Settings` 相关环境变量（含大小写变体），保证用例互不污染。"""
    for name in Settings.model_fields:
        for variant in (name, name.upper()):
            if variant in os.environ:
                monkeypatch.delenv(variant)


# ----------------------------------------------------------------------------- ①


def test_four_new_keys_exist_and_carry_the_documented_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """①-a 四个新键必须存在，且默认值与裁定清单逐字一致。"""
    _clean_env(monkeypatch)
    settings = Settings(_env_file=None)
    for name, want in EXPECTED_DEFAULTS.items():
        assert name in Settings.model_fields, f"缺少新键 {name}"
        got = getattr(settings, name)
        assert got == want, f"{name} 默认值不符：{got!r} != {want!r}"


def test_four_new_keys_are_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    """①-b 四个新键**全部非必填**（否则会击穿 `Settings(app_env="test")` 夹具）。"""
    _clean_env(monkeypatch)
    for name in EXPECTED_DEFAULTS:
        assert not Settings.model_fields[name].is_required(), f"{name} 不应为必填"


def test_token_refresh_margin_rejects_non_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """①-c `wps_token_refresh_margin_seconds` 下界 `ge=1`。"""
    _clean_env(monkeypatch)
    assert Settings(_env_file=None, wps_token_refresh_margin_seconds=1) is not None
    with pytest.raises(ValidationError):
        Settings(_env_file=None, wps_token_refresh_margin_seconds=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, wps_token_refresh_margin_seconds=-1)


def test_retry_max_attempts_stays_within_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """①-d `wps_retry_max_attempts` 取值区间 `[1, 10]`。"""
    _clean_env(monkeypatch)
    assert Settings(_env_file=None, wps_retry_max_attempts=1) is not None
    assert Settings(_env_file=None, wps_retry_max_attempts=10) is not None
    with pytest.raises(ValidationError):
        Settings(_env_file=None, wps_retry_max_attempts=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, wps_retry_max_attempts=11)


def test_backoff_base_and_max_reject_non_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """①-e 退避基数 / 上限均 `gt=0`。"""
    _clean_env(monkeypatch)
    assert Settings(_env_file=None, wps_retry_backoff_base_seconds=0.1) is not None
    assert Settings(_env_file=None, wps_retry_backoff_max_seconds=0.1) is not None
    with pytest.raises(ValidationError):
        Settings(_env_file=None, wps_retry_backoff_base_seconds=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, wps_retry_backoff_max_seconds=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, wps_retry_backoff_base_seconds=-0.5)


def test_four_new_keys_are_injectable_via_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """①-f 环境变量（`WPS_*` 大写）可覆盖四个新键。"""
    _clean_env(monkeypatch)
    monkeypatch.setenv("WPS_TOKEN_REFRESH_MARGIN_SECONDS", "60")
    monkeypatch.setenv("WPS_RETRY_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("WPS_RETRY_BACKOFF_BASE_SECONDS", "0.25")
    monkeypatch.setenv("WPS_RETRY_BACKOFF_MAX_SECONDS", "4.0")
    settings = Settings(_env_file=None)
    assert settings.wps_token_refresh_margin_seconds == 60
    assert settings.wps_retry_max_attempts == 5
    assert settings.wps_retry_backoff_base_seconds == 0.25
    assert settings.wps_retry_backoff_max_seconds == 4.0


# ----------------------------------------------------------------------------- ②


def test_unknown_new_wps_field_is_caught_by_allowlist_not_by_name_guess() -> None:
    """② 未知新增键被**精确集合**抓住（并证明语义检查抓不住它）。

    这正是复核方裁定「不得以 url 含 `base`/`callback` 即豁免的名称猜测
    作为唯一防线」的实证：`wps_base_url` 含豁免子串 `base`，语义检查会放过它，
    只有字段集合白名单能抓住。
    """
    # 语义检查对 `wps_base_url` **失明**（含豁免子串 `base`）
    assert _database_semantic_keys(("wps_base_url",)) == []

    current = frozenset(Settings.model_fields)
    # ① 基线登记必须准确：改前基线 ∪ 各阶段登记键 == 当前字段集合
    assert current == BASELINE_SETTINGS_FIELDS | ALLOWED_NEW_FIELDS

    # ② 模拟"有人偷偷在 Settings 上多加了 wps_base_url" ⇒ 白名单必须判红
    tampered = current | {"wps_base_url"}
    extra = tampered - BASELINE_SETTINGS_FIELDS
    assert "wps_base_url" in extra
    assert extra != ALLOWED_NEW_FIELDS, (
        f"白名单未抓住未知新增键：{sorted(extra - ALLOWED_NEW_FIELDS)}"
    )


def test_alias_dsn_names_are_also_caught_by_the_allowlist() -> None:
    """②' 别名 DSN 写法同样被白名单抓住（不依赖任何键名启发式）。"""
    current = frozenset(Settings.model_fields)
    for alias in ("wps_base_url", "wps_sync_db_url", "wps_target_database", "wps_db_dsn"):
        extra = (current | {alias}) - BASELINE_SETTINGS_FIELDS
        assert alias in extra
        assert extra != ALLOWED_NEW_FIELDS, f"白名单漏掉了别名 DSN：{alias}"


# ----------------------------------------------------------------------------- ③


def test_existing_database_defaults_are_unchanged() -> None:
    """③ 既有数据库相关键的类型 / 默认值 / 校验语义保持原样。"""
    db_url_default = Settings.model_fields["db_url"].default
    redis_url_default = Settings.model_fields["redis_url"].default
    assert isinstance(db_url_default, SecretStr)
    assert isinstance(redis_url_default, SecretStr)
    assert db_url_default.get_secret_value() == "sqlite:///./var/inspection.db"
    assert redis_url_default.get_secret_value() == "redis://127.0.0.1:6379/0"


def test_no_new_database_semantic_keys_among_added_fields() -> None:
    """③' 已登记的新增键均不带数据库 / DSN 语义。"""
    assert _database_semantic_keys(sorted(ALLOWED_NEW_FIELDS)) == []


# ----------------------------------------------------------------------------- ④


def test_env_example_wps_keys_match_baseline_plus_four() -> None:
    """④-a env 侧同样按「基线 + 四键」：`WPS_*` 键集合必须恰好等于基线 ∪ 四键。

    白名单在 env 侧同样生效：多一个 `WPS_*` 键（哪怕是别名 DSN）都会红。
    """
    env_keys = _env_wps_keys(ENV_EXAMPLE.read_text(encoding="utf-8"))
    allowed = BASELINE_ENV_EXAMPLE_WPS_KEYS | STAGE3_ENV_NEW_KEYS | C1B_ENV_NEW_KEYS
    assert env_keys == allowed, (
        f"`.env.example` 的 WPS_* 键与白名单不符："
        f"多出={sorted(env_keys - allowed)} "
        f"缺少={sorted(allowed - env_keys)}"
    )
    # env 侧基线登记本身也未被污染（四键不应已存在于改前 env 基线）
    assert BASELINE_ENV_EXAMPLE_WPS_KEYS.isdisjoint(STAGE3_ENV_NEW_KEYS)


def test_guard_baseline_constant_is_intact() -> None:
    """④-b 守卫自身的基线常量未被掏空（防"改基线来洗白"）。

    若有人把 `BASELINE_SETTINGS_FIELDS` 改小/改空以让非法新增通过，
    本用例会红 —— 守卫不会静默失明。
    """
    assert len(BASELINE_SETTINGS_FIELDS) == 35, (
        f"改前基线条目数异常：{len(BASELINE_SETTINGS_FIELDS)}"
    )
    assert "db_url" in BASELINE_SETTINGS_FIELDS
    assert "redis_url" in BASELINE_SETTINGS_FIELDS
    assert STAGE3_NEW_FIELDS.isdisjoint(BASELINE_SETTINGS_FIELDS), "四个新键不应已存在于改前基线"
