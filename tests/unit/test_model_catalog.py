"""Catalog selection: effective version, uniqueness and enabled filtering. SYNTHETIC."""

from datetime import date

from src.domain.model.catalog import catalog_codes, resolve_unique, select_effective
from src.domain.model.types import ModelCatalog, ModelCatalogEntry


def _entry(
    model_id: str,
    model_code: str,
    *,
    status: str = "enabled",
    effective_from: date | None = date(2024, 1, 1),
    effective_to: date | None = None,
) -> ModelCatalogEntry:
    return ModelCatalogEntry(
        model_id=model_id,
        model_code=model_code,
        status=status,
        effective_from=effective_from,
        effective_to=effective_to,
        aliases=(),
    )


SYNTHETIC_CATALOG = ModelCatalog(
    entries=(
        _entry(
            "syn-v1", "SYN-A100", effective_from=date(2024, 1, 1), effective_to=date(2024, 6, 30)
        ),
        _entry("syn-v2", "SYN-A100", effective_from=date(2024, 7, 1)),
        _entry("syn-old", "SYN-Z900", status="disabled", effective_from=date(2023, 1, 1)),
    ),
    patterns=(),
)


def test_select_effective_picks_the_version_covering_the_detection_date():
    assert [
        item.model_id for item in select_effective(SYNTHETIC_CATALOG, "SYN-A100", date(2024, 3, 1))
    ] == ["syn-v1"]
    assert [
        item.model_id for item in select_effective(SYNTHETIC_CATALOG, "SYN-A100", date(2024, 8, 1))
    ] == ["syn-v2"]


def test_select_effective_includes_boundaries():
    assert select_effective(SYNTHETIC_CATALOG, "SYN-A100", date(2024, 1, 1))[0].model_id == "syn-v1"
    assert (
        select_effective(SYNTHETIC_CATALOG, "SYN-A100", date(2024, 6, 30))[0].model_id == "syn-v1"
    )
    assert select_effective(SYNTHETIC_CATALOG, "SYN-A100", date(2024, 7, 1))[0].model_id == "syn-v2"


def test_no_version_covering_the_date_means_no_candidate():
    assert select_effective(SYNTHETIC_CATALOG, "SYN-A100", date(2023, 1, 1)) == ()


def test_without_detection_date_all_enabled_versions_are_returned():
    assert len(select_effective(SYNTHETIC_CATALOG, "SYN-A100", None)) == 2


def test_disabled_models_are_excluded_even_without_a_date():
    assert select_effective(SYNTHETIC_CATALOG, "SYN-Z900", None) == ()
    assert select_effective(SYNTHETIC_CATALOG, "SYN-Z900", date(2023, 6, 1)) == ()


def test_resolve_unique_only_accepts_a_single_version():
    entries = select_effective(SYNTHETIC_CATALOG, "SYN-A100", date(2024, 3, 1))
    assert resolve_unique(entries) is not None
    assert resolve_unique(SYNTHETIC_CATALOG.entries[:2]) is None
    assert resolve_unique(()) is None


def test_catalog_codes_lists_distinct_enabled_codes():
    assert catalog_codes(SYNTHETIC_CATALOG) == ("SYN-A100",)
