"""Catalog helpers: effective-version selection and uniqueness checks.

Existence and uniqueness are evaluated *before* any confidence threshold, so a
high fuzzy score can never bypass "this model really exists and is unambiguous".

Pure logic: no IO, no configuration, no clock.
"""

from datetime import date

from src.domain.model.normalize import normalize_canonical
from src.domain.model.types import ModelCatalog, ModelCatalogEntry

ENABLED_STATUS = "enabled"


def select_effective(
    catalog: ModelCatalog,
    model_code: str,
    detection_date: date | None = None,
) -> tuple[ModelCatalogEntry, ...]:
    """Return enabled entries for ``model_code`` effective at ``detection_date``.

    ``detection_date is None`` disables the date filter entirely; the caller then
    relies on :func:`resolve_unique` to reject multiple versions.
    """
    target = normalize_canonical(model_code)
    selected: list[ModelCatalogEntry] = []
    for entry in catalog.entries:
        if entry.status != ENABLED_STATUS:
            continue
        if normalize_canonical(entry.model_code) != target:
            continue
        if detection_date is not None:
            if entry.effective_from is not None and entry.effective_from > detection_date:
                continue
            if entry.effective_to is not None and detection_date > entry.effective_to:
                continue
        selected.append(entry)
    return tuple(selected)


def resolve_unique(entries: tuple[ModelCatalogEntry, ...]) -> ModelCatalogEntry | None:
    """Return the single entry, or ``None`` when zero or several versions match."""
    return entries[0] if len(entries) == 1 else None


def catalog_codes(catalog: ModelCatalog) -> tuple[str, ...]:
    """Distinct model codes of enabled entries, used as the L2 comparison pool."""
    codes: list[str] = []
    for entry in catalog.entries:
        if entry.status == ENABLED_STATUS and entry.model_code not in codes:
            codes.append(entry.model_code)
    return tuple(codes)
