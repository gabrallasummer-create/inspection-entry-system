"""Static deployment contracts. No container or external service is started."""

import json
import os
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import pytest
from dotenv import dotenv_values
from pydantic import SecretStr, ValidationError
from sqlalchemy.engine import make_url

from config.settings import Settings
from src.api.main import create_app

ROOT = Path(__file__).resolve().parents[2]
PROD_ENV = ROOT / ".env.prod.example"
CLOUD_DEFAULTS = {
    "ENABLE_CLOUD_LLM": "false",
    "ENABLE_CLOUD_OCR": "false",
    "OCR_PROVIDER": "mock",
    "WPS_MODE": "mock",
}
COMPOSE_ONLY_KEYS = {
    "POSTGRES_PASSWORD",
    "REDIS_PASSWORD",
    "MINIO_ROOT_USER",
    "MINIO_ROOT_PASSWORD",
    "MINIO_IMAGE",
}


@pytest.fixture
def compose() -> dict[str, Any]:
    # Compose accepts JSON syntax in YAML files. Keep this check free of extra dependencies.
    return json.loads((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def isolate_settings_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    known_keys = {name.upper() for name in Settings.model_fields} | COMPOSE_ONLY_KEYS
    for key in tuple(os.environ):
        if key.upper() in known_keys:
            monkeypatch.delenv(key)


def test_dockerfile_builds_the_frontend_and_runs_the_api_as_non_root() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    instructions = dockerfile.replace("\\\n", " ")
    stages = re.split(r"(?=^FROM )", instructions, flags=re.MULTILINE)
    _, frontend, runtime = stages

    assert re.match(r"FROM node:24[-\w]* AS frontend\b", frontend)
    assert re.search(r"^RUN npm ci .*&& npm run build$", frontend, re.MULTILINE)
    assert re.match(r"FROM python:3\.11[-\w]* AS runtime\b", runtime)
    assert "COPY pyproject.toml uv.lock ./" in runtime
    assert re.search(r"^RUN uv sync --frozen --no-dev\b", runtime, re.MULTILINE)
    assert "COPY --from=frontend /build/web/dist/ ./web/dist/" in runtime
    assert all(f"COPY {path} " in runtime for path in ("config/", "src/", "alembic.ini"))
    assert re.findall(r"^USER (.+)$", runtime, re.MULTILINE) == ["10001:10001"]
    healthcheck = re.search(r"^HEALTHCHECK .* CMD (\[.*\])$", runtime, re.MULTILINE)
    assert healthcheck
    probe = json.loads(healthcheck[1])
    assert probe[:2] == ["python", "-c"]
    assert "127.0.0.1:8000" in probe[2]
    assert "/healthz" in probe[2]
    assert re.search(r"^CMD .*src\.api\.main:create_app", runtime, re.MULTILINE)
    assert '"--no-proxy-headers"' in runtime


def test_compose_requires_healthy_dependencies_on_an_internal_network(
    compose: dict[str, Any],
) -> None:
    services = compose["services"]
    volumes = {
        "postgres": "postgres_data:/var/lib/postgresql/data",
        "redis": "redis_data:/data",
        "minio": "minio_data:/data",
    }
    probe_terms = {
        "app": "/healthz",
        "postgres": "pg_isready",
        "redis": "PONG",
        "minio": "/minio/health/cluster",
    }
    assert set(services) == set(probe_terms)
    assert compose["networks"] == {"private": {"driver": "bridge", "internal": True}}
    assert services["app"]["build"] == {"context": ".", "dockerfile": "Dockerfile"}
    assert services["app"]["depends_on"] == {
        name: {"condition": "service_healthy"} for name in volumes
    }
    assert set(compose["volumes"]) == {volume.split(":")[0] for volume in volumes.values()}
    for name, service in services.items():
        assert service["networks"] == ["private"]
        assert {"ports", "network_mode", "env_file", "privileged"}.isdisjoint(service)
        healthcheck = service["healthcheck"]
        assert healthcheck["test"][0] in {"CMD", "CMD-SHELL"}
        assert probe_terms[name] in " ".join(healthcheck["test"][1:])
        assert healthcheck["retries"] > 0
    for name, volume in volumes.items():
        assert services[name]["volumes"] == [volume]
    assert services["minio"]["image"] == "${MINIO_IMAGE:?Set MINIO_IMAGE to a trusted MinIO image}"


def test_compose_keeps_integrations_local_and_requires_credentials(compose: dict[str, Any]) -> None:
    services = compose["services"]
    raw = dotenv_values(PROD_ENV, interpolate=False)
    assert {key: raw[key] for key in CLOUD_DEFAULTS} == CLOUD_DEFAULTS
    assert set(re.findall(r"^# ([A-Z_]+)=$", PROD_ENV.read_text(), re.MULTILINE)) == (
        COMPOSE_ONLY_KEYS
    )
    required = {
        key: f"${{{key}:?Set {key}}}"
        for key in COMPOSE_ONLY_KEYS | {"S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"}
    }
    postgres_password = required["POSTGRES_PASSWORD"]
    redis_password = required["REDIS_PASSWORD"]
    assert raw["DB_URL"] == (
        "postgresql+psycopg://inspection:${POSTGRES_PASSWORD}@postgres:5432/inspection"
    )
    assert raw["REDIS_URL"] == "redis://:${REDIS_PASSWORD}@redis:6379/0"
    assert services["app"]["environment"] == {
        **CLOUD_DEFAULTS,
        "APP_ENV": "prod",
        "LOG_LEVEL": "${LOG_LEVEL:-INFO}",
        "STORAGE_BACKEND": "s3",
        "S3_ENDPOINT_URL": "http://minio:9000",
        "S3_BUCKET": required["S3_BUCKET"],
        "S3_ACCESS_KEY_ID": required["S3_ACCESS_KEY_ID"],
        "S3_SECRET_ACCESS_KEY": required["S3_SECRET_ACCESS_KEY"],
        "DB_URL": f"postgresql+psycopg://inspection:{postgres_password}@postgres:5432/inspection",
        "REDIS_URL": f"redis://:{redis_password}@redis:6379/0",
    }
    assert set(raw) == set(services["app"]["environment"])
    assert raw["S3_ACCESS_KEY_ID"] == raw["S3_SECRET_ACCESS_KEY"] == ""
    assert services["postgres"]["environment"] == {
        "POSTGRES_DB": "inspection",
        "POSTGRES_USER": "inspection",
        "POSTGRES_PASSWORD": postgres_password,
    }
    assert services["redis"]["environment"] == {"REDISCLI_AUTH": redis_password}
    assert services["redis"]["command"] == [
        "redis-server",
        "--appendonly",
        "yes",
        "--requirepass",
        redis_password,
    ]
    assert services["minio"]["environment"] == {
        key: required[key] for key in ("MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD")
    }


def test_production_template_parses_local_service_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POSTGRES_PASSWORD", "synthetic-postgres")
    monkeypatch.setenv("REDIS_PASSWORD", "synthetic-redis")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "synthetic-access")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "synthetic-secret")
    settings = Settings(_env_file=PROD_ENV)
    database = make_url(settings.db_url.get_secret_value())
    assert (database.drivername, database.host, database.port) == (
        "postgresql+psycopg",
        "postgres",
        5432,
    )
    assert (database.username, database.password, database.database) == (
        "inspection",
        "synthetic-postgres",
        "inspection",
    )
    redis = urlsplit(settings.redis_url.get_secret_value())
    assert (redis.scheme, redis.hostname, redis.port, redis.path) == ("redis", "redis", 6379, "/0")
    assert redis.password == "synthetic-redis"
    assert settings.app_env == "prod"
    assert settings.storage_backend == "s3"
    assert settings.s3_endpoint_url == "http://minio:9000"
    assert settings.s3_bucket == "inspection"
    assert settings.s3_access_key_id.get_secret_value() == "synthetic-access"
    assert settings.s3_secret_access_key.get_secret_value() == "synthetic-secret"
    assert settings.wps_mode == "mock"
    assert settings.ocr_provider == "mock"
    assert not settings.enable_cloud_ocr
    assert not settings.enable_cloud_llm

    # ADR 0031: valid prod config with non-SQLite DB and complete S3 settings constructs cleanly.
    prod_app = create_app(settings)
    assert prod_app is not None
    with pytest.raises(ValueError, match="non-SQLite database"):
        create_app(settings.model_copy(update={"db_url": SecretStr("sqlite:///./var/test.db")}))
    with pytest.raises(ValueError, match="S3 storage requires"):
        create_app(settings.model_copy(update={"s3_secret_access_key": SecretStr("")}))


def test_production_template_loads_without_real_credentials() -> None:
    settings = Settings(_env_file=PROD_ENV)
    assert settings.app_env == "prod"
    assert settings.s3_access_key_id.get_secret_value() == ""
    assert settings.s3_secret_access_key.get_secret_value() == ""


def test_production_template_cannot_enable_cloud_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_CLOUD_LLM", "true")
    with pytest.raises(ValidationError, match="Cloud LLM is disabled"):
        Settings(_env_file=PROD_ENV)


@pytest.mark.parametrize("app_env", ["dev", "test"])
def test_sqlite_and_local_storage_remain_the_day_to_day_defaults(
    app_env: Literal["dev", "test"],
) -> None:
    settings = Settings(_env_file=None, app_env=app_env)
    assert settings.db_url.get_secret_value() == "sqlite:///./var/inspection.db"
    assert settings.redis_url.get_secret_value() == "redis://127.0.0.1:6379/0"
    assert settings.storage_backend == "local"
    assert settings.storage_local_path == Path("var/storage")
