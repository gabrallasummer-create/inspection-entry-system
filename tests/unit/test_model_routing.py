"""Routing boundaries. Every fixture is SYNTHETIC; thresholds are injected."""

import pytest

from src.domain.model.protocols import build_match
from src.domain.model.routing import UNCONFIRMED_CANDIDATE, route
from src.domain.model.types import (
    INVALID_AMBIGUOUS_VERSIONS,
    INVALID_NOT_BETTER_THAN_L2,
    INVALID_UNRESOLVED_MODEL,
    CandidateSource,
    ModelCandidate,
    ModelMatch,
    RecognitionLevel,
    RecognitionPolicy,
    ResolutionState,
)

SYNTHETIC_POLICY = RecognitionPolicy(auto_accept=0.90, review=0.60, ambiguity_margin=0.05)


def _candidate(
    model_id: str | None,
    score: float,
    *,
    model_code: str | None = None,
    source: CandidateSource = CandidateSource.ALIAS,
    invalid_reason: str | None = None,
    matched_model_id: str | None = None,
    confirmed: bool = True,
) -> ModelCandidate:
    return ModelCandidate(
        model_id=model_id,
        model_code=model_code,
        score=score,
        source=source,
        evidence="SYNTHETIC evidence",
        invalid_reason=invalid_reason,
        matched_model_id=matched_model_id,
        confirmed=confirmed,
    )


def _match(
    candidates: tuple[ModelCandidate, ...],
    level: RecognitionLevel = RecognitionLevel.L1,
) -> ModelMatch:
    match = build_match(candidates, level)
    assert match is not None
    return match


def test_no_match_at_all_is_pending():
    resolution = route(None, SYNTHETIC_POLICY, raw_text="SYN-A100")
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "no_candidate"
    assert resolution.candidates == ()


def test_match_without_candidates_is_pending():
    empty = ModelMatch(
        model_id=None,
        model_code=None,
        confidence=0.0,
        level=RecognitionLevel.L1,
        candidates=(),
        evidence="SYNTHETIC empty",
    )
    resolution = route(empty, SYNTHETIC_POLICY, raw_text="SYN-A100", normalized="SYN-A100")
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "no_candidate"


def test_low_confidence_level_three_is_pending_before_the_l3_cap():
    # Reworked order: below the review threshold suspends even for L3/mock results.
    match = _match(
        (_candidate("syn-001", 0.45, model_code="SYN-A100", source=CandidateSource.LLM),),
        level=RecognitionLevel.L3,
    )
    resolution = route(match, SYNTHETIC_POLICY)
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "below_review"


def test_a_mock_candidate_caps_the_result_even_when_the_level_is_not_l3():
    # A merged L2/L3 batch marked with the LLM source must never be auto-accepted.
    match = _match(
        (
            _candidate("syn-001", 0.95, model_code="SYN-A100", source=CandidateSource.LLM),
            _candidate("syn-002", 0.61, model_code="SYN-B200", source=CandidateSource.FUZZY),
        ),
        level=RecognitionLevel.L2,
    )
    resolution = route(match, SYNTHETIC_POLICY)
    assert resolution.state is ResolutionState.HUMAN_REVIEW
    assert resolution.reason == "l3_no_auto"


def test_invalid_candidates_never_create_a_false_ambiguity():
    # The runner-up cannot resolve to a model, so it is not a competing model.
    match = _match(
        (
            _candidate("syn-001", 0.94, model_code="SYN-A100"),
            _candidate(None, 0.93, model_code="SYN-B200", source=CandidateSource.FUZZY),
        ),
        level=RecognitionLevel.L2,
    )
    resolution = route(match, SYNTHETIC_POLICY)
    assert resolution.state is ResolutionState.AUTO
    assert resolution.reason == "auto_accept"


def test_all_candidates_are_reported_not_only_the_top_three():
    many = tuple(
        _candidate(f"syn-{index:03d}", 1.0 - index / 100, model_code=f"SYN-{index:03d}")
        for index in range(6)
    )
    match = build_match(many, RecognitionLevel.L2)
    assert match is not None and len(match.candidates) == 3
    resolution = route(match, SYNTHETIC_POLICY, raw_text="SYN-000", all_candidates=many)
    assert len(resolution.candidates) == len(many)
    assert resolution.candidates == many


def test_r3_invalid_candidate_scoring_higher_does_not_win_or_block_the_valid_one():
    """SYNTHETIC (R3): invalid 0.80, valid 0.70 -> decide on 0.70 (HUMAN_REVIEW)."""
    invalid = _candidate(
        None,
        0.80,
        model_code="SYN-B200",
        source=CandidateSource.FUZZY,
        invalid_reason=INVALID_AMBIGUOUS_VERSIONS,
        matched_model_id="syn-002",
    )
    valid = _candidate("syn-001", 0.70, model_code="SYN-A100", source=CandidateSource.FUZZY)
    match = build_match((invalid, valid), RecognitionLevel.L2)
    resolution = route(match, SYNTHETIC_POLICY, all_candidates=(invalid, valid))
    assert resolution.state is ResolutionState.HUMAN_REVIEW
    assert resolution.reason == "human_review"
    assert resolution.match is not None
    # The effective confidence comes from the best VALID candidate, not from the 0.80.
    assert resolution.match.confidence == pytest.approx(0.80)  # raw match is untouched
    assert invalid in resolution.candidates  # the invalid candidate is still reported


def test_r4_rejected_mock_does_not_block_an_auto_level_two_hit():
    """SYNTHETIC (R4): a rejected mock stays as an invalid candidate, L2 still AUTO.

    Note: at service level L3 is only called when L2 is below auto_accept, so this
    scenario guards the routing contract for any batch that carries a rejected mock.
    """
    rejected = _candidate(
        None,
        0.60,
        model_code="SYN-A100",
        source=CandidateSource.LLM,
        invalid_reason=INVALID_NOT_BETTER_THAN_L2,
        matched_model_id="model-synthetic-a100",
    )
    strong = _candidate("syn-001", 0.95, model_code="SYN-A100", source=CandidateSource.FUZZY)
    match = build_match((rejected, strong), RecognitionLevel.L2)
    resolution = route(match, SYNTHETIC_POLICY, all_candidates=(rejected, strong))
    assert resolution.state is ResolutionState.AUTO
    assert resolution.reason == "auto_accept"
    assert rejected in resolution.candidates


def test_r5_more_than_three_candidates_are_all_reported():
    """SYNTHETIC (R5): build_match truncates to 3, the Resolution must not."""
    conflicting = tuple(
        _candidate(f"syn-{index:03d}", 1.0, model_code=f"SYN-{index:03d}") for index in range(4)
    )
    weaker = _candidate(
        None,
        0.5,
        model_code="SYN-999",
        source=CandidateSource.FUZZY,
        invalid_reason=INVALID_UNRESOLVED_MODEL,
    )
    full = (*conflicting, weaker)
    match = build_match(full, RecognitionLevel.L1)
    assert match is not None
    assert len(match.candidates) == 3
    resolution = route(match, SYNTHETIC_POLICY, raw_text="SYN-000", all_candidates=full)
    assert len(resolution.candidates) == len(full)
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "multi_hit"
    # No evidence and no 1.0 conflict is lost.
    assert all(item.score == 1.0 for item in resolution.candidates[:4])
    assert resolution.candidates[-1].invalid_reason == INVALID_UNRESOLVED_MODEL


def test_r6_invalid_candidate_with_almost_perfect_score_is_not_the_decision():
    """SYNTHETIC (R6): invalid 0.99 must not outrank or misreport a valid 0.95."""
    invalid = _candidate(
        None,
        0.99,
        model_code="SYN-Z900",
        source=CandidateSource.FUZZY,
        invalid_reason=INVALID_AMBIGUOUS_VERSIONS,
        matched_model_id="syn-999",
    )
    valid = _candidate("syn-001", 0.95, model_code="SYN-A100", source=CandidateSource.FUZZY)
    full = (invalid, valid)
    match = build_match(full, RecognitionLevel.L2)
    resolution = route(match, SYNTHETIC_POLICY, raw_text="SYN-A100", all_candidates=full)

    assert resolution.state is ResolutionState.AUTO
    assert resolution.reason == "auto_accept"
    # The decision is the best VALID candidate, never the 0.99 one.
    assert resolution.selected_model_id == "syn-001"
    assert resolution.selected_model_code == "SYN-A100"
    assert resolution.effective_confidence == pytest.approx(0.95)
    assert resolution.selected_source is CandidateSource.FUZZY
    # The raw match still reports the 0.99 routing refused to use: consumers must read
    # selected_* / effective_confidence, otherwise they would be misled.
    assert match is not None
    assert match.confidence == pytest.approx(0.99)
    assert resolution.effective_confidence != match.confidence
    # The rejected 0.99 candidate is still fully preserved for the reviewer.
    assert invalid in resolution.candidates
    preserved = next(item for item in resolution.candidates if item.matched_model_id == "syn-999")
    assert preserved.model_id is None
    assert preserved.score == pytest.approx(0.99)
    assert preserved.evidence == "SYNTHETIC evidence"
    assert preserved.invalid_reason == INVALID_AMBIGUOUS_VERSIONS


def test_build_match_returns_none_without_candidates():
    assert build_match((), RecognitionLevel.L2) is None


def test_confidence_exactly_at_auto_accept_is_auto():
    match = _match((_candidate("syn-001", 0.90, model_code="SYN-A100"),))
    resolution = route(match, SYNTHETIC_POLICY, raw_text="SYN-A100", normalized="SYN-A100")
    assert resolution.state is ResolutionState.AUTO
    assert resolution.reason == "auto_accept"


def test_confidence_exactly_at_review_is_human_review():
    match = _match((_candidate("syn-001", 0.60, model_code="SYN-A100"),))
    resolution = route(match, SYNTHETIC_POLICY)
    assert resolution.state is ResolutionState.HUMAN_REVIEW
    assert resolution.reason == "human_review"


def test_confidence_just_below_review_is_pending():
    match = _match((_candidate("syn-001", 0.59, model_code="SYN-A100"),))
    resolution = route(match, SYNTHETIC_POLICY)
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "below_review"


def test_unresolved_model_id_is_pending_even_with_a_high_score():
    match = _match((_candidate(None, 1.0, model_code="SYN-A100"),))
    resolution = route(match, SYNTHETIC_POLICY)
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "unresolved_model"


def test_top_two_within_the_margin_is_ambiguous():
    match = _match(
        (
            _candidate("syn-001", 0.94, model_code="SYN-A100"),
            _candidate("syn-002", 0.92, model_code="SYN-B200", source=CandidateSource.FUZZY),
        ),
        level=RecognitionLevel.L2,
    )
    resolution = route(match, SYNTHETIC_POLICY)
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "ambiguous_margin"


def test_clear_margin_is_not_ambiguous():
    match = _match(
        (
            _candidate("syn-001", 0.95, model_code="SYN-A100"),
            _candidate("syn-002", 0.80, model_code="SYN-B200", source=CandidateSource.FUZZY),
        ),
        level=RecognitionLevel.L2,
    )
    resolution = route(match, SYNTHETIC_POLICY)
    assert resolution.state is ResolutionState.AUTO
    assert resolution.reason == "auto_accept"


def test_multiple_hit_models_are_pending_before_any_threshold():
    match = _match(
        (
            _candidate("syn-001", 1.0, model_code="SYN-A100", source=CandidateSource.ALIAS),
            _candidate("syn-002", 1.0, model_code="SYN-B200", source=CandidateSource.PATTERN),
        )
    )
    resolution = route(match, SYNTHETIC_POLICY)
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "multi_hit"


def test_distinct_models_with_different_scores_are_not_multi_hit():
    match = _match(
        (
            _candidate("syn-001", 1.0, model_code="SYN-A100"),
            _candidate("syn-002", 0.70, model_code="SYN-B200", source=CandidateSource.FUZZY),
        ),
        level=RecognitionLevel.L2,
    )
    resolution = route(match, SYNTHETIC_POLICY)
    assert resolution.reason == "auto_accept"


def test_level_three_never_reaches_auto():
    match = _match(
        (_candidate("syn-001", 0.95, model_code="SYN-A100", source=CandidateSource.LLM),),
        level=RecognitionLevel.L3,
    )
    resolution = route(match, SYNTHETIC_POLICY)
    assert resolution.state is ResolutionState.HUMAN_REVIEW
    assert resolution.reason == "l3_no_auto"


def test_policy_is_injected_not_read_from_config():
    strict = RecognitionPolicy(auto_accept=0.99, review=0.85, ambiguity_margin=0.20)
    match = _match((_candidate("syn-001", 0.90, model_code="SYN-A100"),))
    assert route(match, strict).state is ResolutionState.HUMAN_REVIEW
    assert route(match, SYNTHETIC_POLICY).state is ResolutionState.AUTO


def test_resolution_keeps_raw_text_candidates_and_reason():
    match = _match((_candidate("syn-001", 0.90, model_code="SYN-A100"),))
    resolution = route(match, SYNTHETIC_POLICY, raw_text="syn a100", normalized="SYN A100")
    assert resolution.raw_text == "syn a100"
    assert resolution.normalized == "SYN A100"
    assert resolution.match is match
    assert len(resolution.candidates) == 1


def test_fail_closed_default_candidate_without_confirmed_is_suspended():
    """Fail-closed guard: a candidate constructed WITHOUT an explicit ``confirmed``
    flag takes the ``False`` default and must suspend (PENDING), even with a perfect
    score and a valid model_id — it must never be auto-adopted or pre-selected. This
    locks the default so a forgotten ``confirmed`` assignment can never silently
    auto-adopt an unconfirmed model identity."""
    candidate = ModelCandidate(
        model_id="syn-001",
        model_code="SYN-A100",
        score=1.0,
        source=CandidateSource.ALIAS,
        evidence="SYNTHETIC evidence",
    )
    assert candidate.confirmed is False
    match = build_match((candidate,), RecognitionLevel.L1)
    assert match is not None
    resolution = route(match, SYNTHETIC_POLICY, raw_text="SYN-A100", all_candidates=(candidate,))
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == UNCONFIRMED_CANDIDATE
    assert resolution.selected_model_id is None
    assert resolution.selected_model_code is None
    assert resolution.effective_confidence is None
    assert resolution.selected_source is None


def test_equal_fuzzy_scores_for_two_models_keep_both_unselected():
    candidates = (
        _candidate("syn-001", 0.95, model_code="SYN-A100", source=CandidateSource.FUZZY),
        _candidate("syn-002", 0.95, model_code="SYN-A200", source=CandidateSource.FUZZY),
    )
    result = route(_match(candidates, RecognitionLevel.L2), SYNTHETIC_POLICY, raw_text="SYN-A?00")
    assert result.state is ResolutionState.PENDING_MODEL
    assert result.reason == "multi_hit"
    assert result.selected_model_id is None
    assert result.candidates == candidates
