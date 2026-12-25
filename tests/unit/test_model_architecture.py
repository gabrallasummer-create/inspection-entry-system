"""Architecture guard for the M2 model package (D3). Static, no network, no DB."""

import importlib
from pathlib import Path

from src.domain.model.exact import ExactRecognizer
from src.domain.model.fuzzy import FuzzyRecognizer
from src.domain.model.protocols import ModelExtractor, ModelRecognizer

ROOT = Path(__file__).resolve().parents[2]
DOMAIN_DIR = ROOT / "src/domain/model"

# Anything below would couple pure logic to IO, frameworks or configuration.
FORBIDDEN_SNIPPETS = (
    "config.settings",
    "sqlalchemy",
    "httpx",
    "requests",
    "datetime.now",
    "os.environ",
    "load_settings",
)


def test_model_package_sources_contain_no_io_or_configuration():
    files = sorted(DOMAIN_DIR.glob("*.py"))
    assert files, "src/domain/model must contain modules"
    for file in files:
        content = file.read_text(encoding="utf-8")
        for snippet in FORBIDDEN_SNIPPETS:
            assert snippet not in content, f"{file.name} must not reference {snippet}"


def test_model_modules_are_importable_without_configuration():
    for name in ("types", "normalize", "catalog", "protocols", "exact", "fuzzy", "routing"):
        assert importlib.import_module(f"src.domain.model.{name}") is not None


def test_recognizers_satisfy_the_domain_protocols():
    assert isinstance(ExactRecognizer(), ModelRecognizer)
    assert isinstance(FuzzyRecognizer(), ModelRecognizer)


def test_extractor_protocol_is_structural():
    class SyntheticExtractor:
        def extract(self, text: str) -> tuple:
            return ()

    assert isinstance(SyntheticExtractor(), ModelExtractor)


def test_catalog_and_policy_are_frozen_value_objects():
    from dataclasses import FrozenInstanceError

    import pytest

    from src.domain.model.types import RecognitionPolicy

    policy = RecognitionPolicy(auto_accept=0.9, review=0.6, ambiguity_margin=0.05)
    with pytest.raises(FrozenInstanceError):
        policy.auto_accept = 0.5  # type: ignore[misc]
