"""Synthetic L3 extractor used to validate the ``ModelExtractor`` protocol.

This is a **mock**: a fixed synthetic mapping, no HTTP client, no credentials and no
network call of any kind. Its evidence is always tagged so an M2 reviewer can tell a
mock result from a real model result; routing caps mock results at ``HUMAN_REVIEW``.
"""

from dataclasses import dataclass

from src.domain.model.normalize import normalize_canonical
from src.domain.model.types import CandidateSource, ModelCandidate

MOCK_MARKER = "llm_mock"

# SYNTHETIC fixture data: canonical text -> (model_id, model_code, confidence).
# The third entry is deliberately noisy input that no exact rule can match, so the
# L2 -> L3 fallback path can be exercised without any network call.
SYNTHETIC_MAPPING: dict[str, tuple[str, str, float]] = {
    "SYNTHETIC-A100": ("model-synthetic-a100", "SYNTHETIC-A100", 0.72),
    "SYNTHETIC-B200": ("model-synthetic-b200", "SYNTHETIC-B200", 0.68),
    "SYNTHETIC-A100 REV2": ("model-synthetic-a100", "SYNTHETIC-A100", 0.95),
}


@dataclass(frozen=True, slots=True)
class MockModelExtractor:
    """Deterministic stand-in for a real LLM extractor (M2: protocol proof only)."""

    def extract(self, text: str) -> tuple[ModelCandidate, ...]:
        canonical = normalize_canonical(text)
        hit = SYNTHETIC_MAPPING.get(canonical)
        if hit is None:
            return ()
        model_id, model_code, confidence = hit
        return (
            ModelCandidate(
                model_id=model_id,
                matched_model_id=model_id,
                model_code=model_code,
                score=confidence,
                source=CandidateSource.LLM,
                # An L3 mock result is not identity-confirming; routing caps it at
                # HUMAN_REVIEW and never writes selected_* for it (ADR 0002 §3.1).
                confirmed=False,
                evidence=(
                    f"L3 {MOCK_MARKER}: SYNTHETIC fixed mapping hit={canonical!r} "
                    f"model_id={model_id!r} confidence={confidence:.2f} "
                    "(no network call, never an auto-accept source in M2)"
                ),
            ),
        )
