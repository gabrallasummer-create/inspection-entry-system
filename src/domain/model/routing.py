"""Routing from a match to a :class:`Resolution`.

The router works on **two** candidate sets:

* ``full``  — everything the recognizers produced, including candidates that cannot be
  adopted (``model_id is None`` + ``invalid_reason``). This is what the resolution
  reports, so nothing is ever lost;
* ``valid`` — only candidates that resolve to a model. This is what the decision uses,
  so an invalid candidate can neither win the top slot nor create a false ambiguity.

    #. ``full`` empty                                   -> PENDING      no_candidate
    #. L1 matched several distinct model identities     -> PENDING      multi_hit
    #. ``valid`` empty                                  -> PENDING      unresolved_model
    #. best valid candidate                              = ``top``
    #. another valid candidate ties with ``top``         -> PENDING      multi_hit
    #. ``top`` - next valid candidate < ambiguity_margin -> PENDING      ambiguous_margin
    #. ``effective = top.score``
    #. ``effective < review``                            -> PENDING      below_review
    #. L3, or an **adopted** mock candidate              -> HUMAN_REVIEW l3_no_auto
                                                              (selected=None: a mock is
                                                               never identity-confirmed)
    #. ``top.confirmed`` and ``effective >= auto_accept`` -> AUTO         auto_accept
    #. ``not top.confirmed`` (loose/pattern/fuzzy/mock)  -> PENDING      unconfirmed_candidate
                                                              (selected=None: an
                                                               unconfirmed model is never
                                                               auto-adopted or pre-selected)
    #. otherwise                                        -> HUMAN_REVIEW human_review

The effective confidence is taken from the best **valid** candidate, never from the
raw match, so an invalid candidate with an inflated score cannot lift the outcome.

The decision is reported separately from the raw recognizer output: ``Resolution.match``
keeps what the recognizer produced (possibly a rejected candidate), while
``selected_model_id`` / ``selected_model_code`` / ``effective_confidence`` /
``selected_source`` describe the candidate routing actually adopted — that is what a
consumer must use. They stay ``None`` for every PENDING outcome.

Pure function, pure logic: no IO, no configuration, no clock.
"""

from src.domain.model.normalize import normalize_canonical
from src.domain.model.types import (
    CandidateSource,
    ModelCandidate,
    ModelMatch,
    RecognitionLevel,
    RecognitionPolicy,
    Resolution,
    ResolutionState,
)

# Route reason recorded when the top valid candidate is not identity-confirmed
# (loose/separator-stripped alias, regex pattern, fuzzy, or L3 mock hit). Such a
# candidate is suspended and never auto-adopted or pre-selected.
UNCONFIRMED_CANDIDATE = "unconfirmed_candidate"


def route(
    match: ModelMatch | None,
    policy: RecognitionPolicy,
    *,
    raw_text: str = "",
    normalized: str = "",
    all_candidates: tuple[ModelCandidate, ...] | None = None,
) -> Resolution:
    """Decide AUTO / HUMAN_REVIEW / PENDING_MODEL for one recognition result.

    Nothing is adopted before step 10, so every suspension (steps 3-8) reports
    ``selected_* = None`` even though the raw ``match`` is still carried along.
    """
    if all_candidates is not None:
        full = all_candidates
    elif match is not None:
        full = match.candidates
    else:
        full = ()
    valid = tuple(
        sorted((item for item in full if item.model_id is not None), key=lambda c: -c.score)
    )

    if not full:
        return _result(
            match, full, ResolutionState.PENDING_MODEL, raw_text, normalized, "no_candidate"
        )
    if match is not None and match.level is RecognitionLevel.L1 and is_multi_hit(full):
        return _result(
            match, full, ResolutionState.PENDING_MODEL, raw_text, normalized, "multi_hit"
        )
    if not valid:
        return _result(
            match, full, ResolutionState.PENDING_MODEL, raw_text, normalized, "unresolved_model"
        )

    top = valid[0]
    tied = {item.model_id for item in valid if item.score == top.score}
    if len(tied) >= 2:
        return _result(
            match, full, ResolutionState.PENDING_MODEL, raw_text, normalized, "multi_hit"
        )
    if len(valid) >= 2 and (top.score - valid[1].score) < policy.ambiguity_margin:
        return _result(
            match, full, ResolutionState.PENDING_MODEL, raw_text, normalized, "ambiguous_margin"
        )
    if top.score < policy.review:
        return _result(
            match, full, ResolutionState.PENDING_MODEL, raw_text, normalized, "below_review"
        )
    if _adopted_mock(match, full):
        # A mock (L3) result is never identity-confirming, so it is capped at
        # HUMAN_REVIEW and must NOT write selected_* — the reviewer decides.
        return _result(
            match,
            full,
            ResolutionState.HUMAN_REVIEW,
            raw_text,
            normalized,
            "l3_no_auto",
            selected=None,
        )
    if top.confirmed and top.score >= policy.auto_accept:
        return _result(
            match,
            full,
            ResolutionState.AUTO,
            raw_text,
            normalized,
            "auto_accept",
            selected=top,
        )
    if not top.confirmed:
        # An unconfirmed candidate (loose/pattern/fuzzy/mock) is never auto-adopted
        # or pre-selected: suspending it keeps selected_* == None so a downstream
        # consumer can never mistake it for a decided model identity.
        return _result(
            match,
            full,
            ResolutionState.PENDING_MODEL,
            raw_text,
            normalized,
            UNCONFIRMED_CANDIDATE,
            selected=None,
        )
    return _result(
        match,
        full,
        ResolutionState.HUMAN_REVIEW,
        raw_text,
        normalized,
        "human_review",
        selected=top,
    )


def hit_identities(candidates: tuple[ModelCandidate, ...]) -> set[str]:
    """Distinct model identities the recognizers matched, before enablement checks."""
    return {identity for identity in (item.identity for item in candidates) if identity is not None}


def is_multi_hit(candidates: tuple[ModelCandidate, ...]) -> bool:
    """True when the text matched several **different models**.

    Two hits on the same ``model_code`` are versions of one model, not two models:
    there the detection date is the intended tie-breaker, so they are not a multi-hit.
    """
    if len(hit_identities(candidates)) < 2:
        return False
    codes = {normalize_canonical(item.model_code) for item in candidates if item.model_code}
    return len(codes) >= 2


def _adopted_mock(match: ModelMatch | None, full: tuple[ModelCandidate, ...]) -> bool:
    """Cap the result when a mock candidate actually contributed to it.

    A **rejected** mock (kept only as an invalid candidate) must not downgrade a solid
    L1/L2 hit, otherwise a discarded mock would silently block an automatic decision.
    """
    if match is not None and match.level is RecognitionLevel.L3:
        return True
    return any(item.source is CandidateSource.LLM and item.model_id is not None for item in full)


def _result(
    match: ModelMatch | None,
    candidates: tuple[ModelCandidate, ...],
    state: ResolutionState,
    raw_text: str,
    normalized: str,
    reason: str,
    selected: ModelCandidate | None = None,
) -> Resolution:
    """Build the resolution; ``selected`` is the candidate routing actually adopted.

    ``selected`` is only passed for AUTO / HUMAN_REVIEW. For every suspension it stays
    ``None``, so ``selected_model_id`` is a safe "was something adopted?" signal.
    """
    return Resolution(
        state=state,
        match=match,
        candidates=candidates,
        raw_text=raw_text,
        normalized=normalized,
        reason=reason,
        selected_model_id=selected.model_id if selected is not None else None,
        selected_model_code=selected.model_code if selected is not None else None,
        effective_confidence=selected.score if selected is not None else None,
        selected_source=selected.source if selected is not None else None,
    )
