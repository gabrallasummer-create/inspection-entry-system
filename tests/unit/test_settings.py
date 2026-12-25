from pathlib import Path

import pytest
from pydantic import ValidationError

from config.settings import Settings
from src.api.main import create_app


def test_default_is_credential_free_and_secrets_are_masked():
    settings = Settings(wps_app_secret="do-not-print", db_url="sqlite:///private.db")
    assert settings.ocr_provider == settings.wps_mode == "mock"
    assert not settings.enable_cloud_llm
    assert "do-not-print" not in repr(settings)
    assert "private.db" not in repr(settings)


def test_example_is_valid_and_environment_overrides_it(monkeypatch):
    example = Path(__file__).resolve().parents[2] / ".env.example"
    assert Settings(_env_file=example).wps_mode == "mock"
    monkeypatch.setenv("MODEL_CONFIDENCE_REVIEW", "0.65")
    assert Settings(_env_file=example).model_confidence_review == 0.65


@pytest.mark.parametrize(
    "values",
    [
        {"model_confidence_review": 0.95},
        {"ocr_confidence_threshold": 1.1},
        {"wps_qps_limit": 0},
        {"wps_sheet_backend": "guessed"},
        {"enable_cloud_llm": True},
        {"ocr_provider": "tencent"},
        {"wps_mode": "live"},
    ],
)
def test_bad_configuration_fails_closed(values):
    with pytest.raises(ValidationError):
        Settings(**values)


@pytest.mark.parametrize(
    "values",
    [
        {"app_env": "prod"},
        {"app_env": "staging"},
        {"ocr_provider": "paddle"},
        {"storage_backend": "s3"},
        {
            "wps_mode": "live",
            "wps_app_id": "test-id",
            "wps_app_secret": "test-secret",
            "wps_redirect_uri": "https://example.invalid/callback",
        },
    ],
)
def test_m1_does_not_pretend_real_integrations_exist(values):
    with pytest.raises(ValueError):
        create_app(Settings(**values))
