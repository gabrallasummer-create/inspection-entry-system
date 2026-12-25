"""Recognizer protocols plus deterministic match assembly.

The protocols live in the domain so infrastructure implementations (L3 mock, later
real providers) depend inward. Pure logic: no IO, no configuration, no clock.
"""

from typing import Protocol, runtime_checkable

from src.domain.model.types import (
    ModelCandidate,
    ModelCatalog,
    ModelMatch,
    RecognitionLevel,
)

MAX_CANDIDATES = 3


@runtime_checkable
class ModelRecognizer(Protocol):
    """L1/L2 recognizers: text plus an immutable catalog snapshot, no session."""

    def recognize(self, text: str, catalog: ModelCatalog) -> tuple[ModelCandidate, ...]: ...


@runtime_checkable
class ModelExtractor(Protocol):
    """L3 extractor: text in, candidates out. No network inside the domain."""

    def extract(self, text: str) -> tuple[ModelCandidate, ...]: ...


def build_match(
    candidates: tuple[ModelCandidate, ...],
    level: RecognitionLevel,
) -> ModelMatch | None:
    """Take the top-3 candidates by score and build their match, or ``None``."""
    if not candidates:
        return None
    ordered = tuple(sorted(candidates, key=lambda item: -item.score))
    top = ordered[:MAX_CANDIDATES]
    best = top[0]
    return ModelMatch(
        model_id=best.model_id,
        model_code=best.model_code,
        confidence=best.score,
        level=level,
        candidates=top,
        evidence=" | ".join(item.evidence for item in top),
    )
