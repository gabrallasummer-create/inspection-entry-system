"""Tests cannot contact external services, even when a developer has a real .env."""

import os
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from config.settings import Settings
from src.infrastructure.db import (
    audit_tables,  # noqa: F401 (register unified audit facts)
    manual_scan_tables,  # noqa: F401 (register manual draft tables)
)
from src.infrastructure.db.base import Base

# Head of the existing migration chain. Contract tests build a throw-away database with
# ``create_all`` and then stamp this revision, which is what ``verify_database`` expects
# to find. Real demo databases are initialised by Alembic instead (see scripts/demo_env.py).
ALEMBIC_HEAD = "08ac14e6b2d9"  # Unified audit log


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    for name in Settings.model_fields:
        for variant in (name, name.upper()):
            if variant in os.environ:
                monkeypatch.delenv(variant)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def settings():
    return Settings(app_env="test")


def _stamp_head(engine) -> None:
    create = "CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32))"
    with engine.begin() as connection:
        connection.execute(text(create))
        connection.execute(text("DELETE FROM alembic_version"))
        connection.execute(
            text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": ALEMBIC_HEAD}
        )


@pytest.fixture
def demo_db_path(tmp_path: Path) -> Path:
    """A throw-away SQLite database whose migration version equals the head."""
    path = tmp_path / "demo-contract.db"
    engine = create_engine(f"sqlite:///{path}")
    try:
        Base.metadata.create_all(engine)
        _stamp_head(engine)
    finally:
        engine.dispose()
    return path


@pytest.fixture
def demo_factory(demo_db_path: Path) -> sessionmaker[Session]:
    engine = create_engine(f"sqlite:///{demo_db_path}")
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


@pytest.fixture
def app_settings(demo_db_path: Path, tmp_path: Path) -> Settings:
    """Settings pointing at the throw-away database and a throw-away storage root."""
    return Settings(
        app_env="test",
        db_url=SecretStr(f"sqlite:///{demo_db_path}"),
        storage_local_path=tmp_path / "storage",
    )


TEST_LOGIN_ORIGIN = "https://127.0.0.1:8000"
TEST_BROWSER_ORIGIN = "http://127.0.0.1:5173"


def make_test_login_service(user_id="fixture-user", *, clock=None, browser_origin=None):
    """Offline identity provider; never an authentication source for production."""
    from src.adapters.wps.user_oauth import UserIdentity, build_authorization_url
    from src.application.wps_login import APP_ID, COMPANY_ID, LoginConfig, LoginService

    redirect = TEST_LOGIN_ORIGIN + "/auth/wps/callback"

    class Identity:
        client_id = APP_ID
        redirect_uri = redirect

        def authorization_url(self, state):
            return build_authorization_url(APP_ID, redirect, state)

        def authenticate(self, code):
            return UserIdentity(COMPANY_ID, user_id)

    kwargs = {} if clock is None else {"clock": clock}
    return LoginService(
        LoginConfig(redirect, TEST_LOGIN_ORIGIN, browser_origin=browser_origin),
        Identity(),
        **kwargs,
    )


def login_test_client(client):
    """Exercise the actual offline start/callback routes and secure cookie jar."""
    from urllib.parse import parse_qs, urlsplit

    start = client.get("/auth/wps/start", follow_redirects=False)
    assert start.status_code == 302, start.text
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    result = client.get(
        "/auth/wps/callback",
        params={"state": state, "code": "fixture-code"},
        follow_redirects=False,
    )
    assert result.status_code == 303, result.text
    me = client.get("/auth/wps/me")
    assert me.status_code == 200, me.text
    client.headers.update({"Origin": TEST_BROWSER_ORIGIN, "X-CSRF-Token": me.json()["csrf_token"]})
    return client


@contextmanager
def authenticated_client(settings, *, user_id="fixture-user"):
    from fastapi.testclient import TestClient

    from src.api.main import create_app

    with TestClient(
        create_app(settings, login_service=make_test_login_service(user_id)),
        base_url=TEST_LOGIN_ORIGIN,
        client=("127.0.0.1", 55999),
    ) as client:
        yield login_test_client(client)


@pytest.fixture
def api_client(app_settings: Settings):
    """Authenticated business fixture; anonymous clients stay explicit elsewhere."""
    with authenticated_client(app_settings) as client:
        yield client


def seed_synthetic_model(
    factory: sessionmaker[Session],
    *,
    model_id: str = "syn-model-1",
    model_code: str = "SYN-A100",
    templates: tuple[str, ...] = (),
) -> None:
    """Insert the synthetic model master used by the mock fixtures (never a real model)."""
    from src.infrastructure.db.model_tables import ModelFieldTemplate, ModelMaster

    now = date(2026, 1, 15)
    with factory() as session:
        session.add(
            ModelMaster(
                id=model_id,
                model_code=model_code,
                name=f"SYNTHETIC {model_code}",
                category="cell",
                status="enabled",
                effective_from=date(2024, 1, 1),
                effective_to=None,
                source="synthetic",
                created_by="local-demo",
                created_at=now,
                updated_at=now,
            )
        )
        for index, field_name in enumerate(templates):
            session.add(
                ModelFieldTemplate(
                    id=f"{model_id}-tpl-{index}",
                    model_id=model_id,
                    field_name=field_name,
                    field_type="numeric",
                    unit="mm",
                    required=False,
                    sort_order=index,
                    source="synthetic",
                    created_by="local-demo",
                    created_at=now,
                    updated_at=now,
                )
            )
        session.commit()
