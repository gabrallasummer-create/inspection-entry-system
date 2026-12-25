"""L2 fuzzy recognition on top of the standard library ``difflib``.

No new production dependency is introduced (see ADR 0002). A fuzzy score never
creates a model: a candidate that cannot be resolved to an existing, enabled and
unique ``model_id`` keeps ``model_id = None`` and is suspended by routing.

Pure logic: no IO, no configuration, no clock.
"""

from dataclasses import dataclass
from difflib import SequenceMatcher

from src.domain.model.catalog import catalog_codes, resolve_unique, select_effective
from src.domain.model.normalize import normalize_canonical, normalize_loose, normalize_report
from src.domain.model.types import CandidateSource, ModelCandidate, ModelCatalog

MAX_CANDIDATES = 3


def similarity(left: str, right: str) -> float:
    """``SequenceMatcher`` ratio; an empty side scores 0.0 instead of 1.0."""
    if not left or not right:
        return 0.0
    return SequenceMatcher(None, left, right).ratio()


@dataclass(frozen=True, slots=True)
class FuzzyRecognizer:
    """Level-2 recognizer returning at most ``limit`` candidates, deduplicated."""

    fold_ambiguous_chars: bool = False
    limit: int = MAX_CANDIDATES

    def recognize(self, text: str, catalog: ModelCatalog) -> tuple[ModelCandidate, ...]:
        normalized = normalize_report(text, fold=self.fold_ambiguous_chars)
        ranked: list[tuple[float, str]] = []
        for code in catalog_codes(catalog):
            targets = (normalize_canonical(code), normalize_loose(code))
            score = max(
                similarity(source, target)
                for source in (normalized.canonical, normalized.loose)
                for target in targets
            )
            ranked.append((score, code))
        ranked.sort(key=lambda item: -item[0])

        candidates: list[ModelCandidate] = []
        seen: set[str] = set()
        for score, code in ranked:
            model_id = _resolve_model_id(catalog, code)
            key = model_id if model_id is not None else f"code:{code}"
            if key in seen:
                continue
            seen.add(key)
            candidates.append(
                ModelCandidate(
                    model_id=model_id,
                    matched_model_id=model_id,
                    model_code=code,
                    score=score,
                    source=CandidateSource.FUZZY,
                    # A fuzzy (difflib) hit is never identity-confirming: it can match
                    # an out-of-catalog string to a similar catalog entry, so it must
                    # never be auto-adopted or pre-selected (routing suspends it).
                    confirmed=False,
                    evidence=(
                        f"L2 fuzzy difflib ratio={score:.4f} vs model_code={code!r} "
                        f"model_id={model_id!r}"
                    ),
                )
            )
            if len(candidates) >= self.limit:
                break
        return tuple(candidates)


def _resolve_model_id(catalog: ModelCatalog, model_code: str) -> str | None:
    """Resolve a code to a single enabled entry id; ``None`` when ambiguous/absent."""
    entry = resolve_unique(select_effective(catalog, model_code, None))
    return entry.model_id if entry is not None else None
