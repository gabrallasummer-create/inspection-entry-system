"""Application service behaviour (M2 rework regression tests). SYNTHETIC fixtures only."""

from datetime import date, datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from config.settings import Settings
from src.application.model_recognition_service import (
    ModelRecognitionService,
    build_policy,
    load_catalog,
)
from src.domain.model.routing import UNCONFIRMED_CANDIDATE
from src.domain.model.types import (
    INVALID_AMBIGUOUS_VERSIONS,
    INVALID_BELOW_REVIEW,
    INVALID_DISABLED,
    INVALID_NOT_BETTER_THAN_L2,
    INVALID_NOT_EFFECTIVE_FOR_DATE,
    INVALID_UNRESOLVED_MODEL,
    CandidateSource,
    ModelCandidate,
    RecognitionLevel,
    RecognitionPolicy,
    ResolutionState,
)
from src.infrastructure.db.base import Base
from src.infrastructure.db.model_tables import ModelAlias, ModelMaster, ModelPattern
from src.infrastructure.llm.mock_model_extractor import MOCK_MARKER, MockModelExtractor

NOW = datetime(2024, 1, 1, 0, 0, 0)
POLICY = RecognitionPolicy(auto_accept=0.90, review=0.60, ambiguity_margin=0.05)


def _master(
    model_id: str,
    model_code: str,
    *,
    status: str = "enabled",
    effective_from: date = date(2024, 1, 1),
    effective_to: date | None = None,
) -> ModelMaster:
    return ModelMaster(
        id=model_id,
        model_code=model_code,
        name=f"SYNTHETIC {model_code}",
        category="cell",
        status=status,
        effective_from=effective_from,
        effective_to=effective_to,
        source="synthetic-test",
        created_by="synthetic-tester",
        created_at=NOW,
        updated_at=NOW,
    )


class SyntheticExtractor:
    """Counts calls so tests can prove L3 is (not) reached."""

    def __init__(self, candidates: tuple[ModelCandidate, ...] = ()) -> None:
        self.candidates = candidates
        self.calls = 0

    def extract(self, text: str) -> tuple[ModelCandidate, ...]:
        self.calls += 1
        return self.candidates


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as opened:
        yield opened
    engine.dispose()


def _service(session: Session, extractor: object | None = None) -> ModelRecognitionService:
    return ModelRecognitionService(
        policy=POLICY,
        catalog=load_catalog(session),
        extractor=extractor,  # type: ignore[arg-type]
    )


def test_policy_is_built_from_settings_only():
    policy = build_policy(Settings(model_ambiguity_margin=0.07))
    assert (policy.auto_accept, policy.review, policy.ambiguity_margin) == (0.90, 0.60, 0.07)


def test_load_catalog_builds_an_immutable_snapshot(session: Session):
    session.add(_master("syn-m-1", "SYN-A100"))
    session.add(
        ModelAlias(
            id="syn-a-1",
            alias="A100-CUSTOMER",
            model_id="syn-m-1",
            source="synthetic-test",
            created_by="synthetic-tester",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    session.add(
        ModelPattern(
            id="syn-p-1",
            model_id="syn-m-1",
            pattern=r"SYN-A\d{3}",
            priority=10,
            kind="regex",
            source="synthetic-test",
            created_by="synthetic-tester",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    session.commit()
    catalog = load_catalog(session)
    assert [entry.model_id for entry in catalog.entries] == ["syn-m-1"]
    assert catalog.entries[0].aliases == ("A100-CUSTOMER",)
    assert catalog.patterns[0].pattern == r"SYN-A\d{3}"


def test_from_settings_wires_policy_and_catalog(session: Session):
    session.add(_master("syn-m-1", "SYN-A100"))
    session.commit()
    service = ModelRecognitionService.from_settings(
        Settings(app_env="test", model_ambiguity_margin=0.03),
        load_catalog(session),
        MockModelExtractor(),
    )
    assert service.policy.ambiguity_margin == 0.03
    assert service.policy.auto_accept == 0.90
    assert service.resolve("SYN-A100", date(2024, 6, 1)).state is ResolutionState.AUTO


def test_mock_below_the_review_threshold_is_rejected(session: Session):
    session.add(_master("model-synthetic-a100", "SYNTHETIC-A100"))
    session.commit()
    weak = SyntheticExtractor(
        (
            ModelCandidate(
                model_id="model-synthetic-a100",
                model_code="SYNTHETIC-A100",
                score=0.45,
                source=CandidateSource.LLM,
                evidence="SYNTHETIC mock candidate below review",
            ),
        )
    )
    resolution = _service(session, weak).resolve("SYNTHETIC-A100 REV2", date(2024, 6, 1))
    rejected = [item for item in resolution.candidates if item.invalid_reason]
    assert [item.invalid_reason for item in rejected] == [INVALID_BELOW_REVIEW]
    assert weak.calls == 1


def test_mock_code_absent_from_the_catalog_is_unresolved(session: Session):
    session.add(_master("syn-m-1", "SYNTHETIC-ZZZ9"))
    session.commit()
    resolution = _service(session, MockModelExtractor()).resolve("SYNTHETIC-A100", date(2024, 6, 1))
    reasons = [item.invalid_reason for item in resolution.candidates if item.invalid_reason]
    assert INVALID_UNRESOLVED_MODEL in reasons
    assert resolution.state is not ResolutionState.AUTO


def test_orphan_pattern_rule_is_reported_as_unresolved(session: Session):
    session.add(_master("syn-m-1", "SYN-A100"))
    session.add(
        ModelPattern(
            id="syn-p-orphan",
            model_id="syn-missing",
            pattern=r"SYN-A\d{3}",
            priority=10,
            kind="regex",
            source="synthetic-test",
            created_by="synthetic-tester",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    session.commit()
    resolution = _service(session).resolve("SYN-A123", date(2024, 6, 1))
    invalid = [item for item in resolution.candidates if item.invalid_reason]
    assert [item.invalid_reason for item in invalid] == [INVALID_UNRESOLVED_MODEL]


def test_no_version_covering_the_detection_date_is_rejected(session: Session):
    session.add(_master("syn-v1", "SYN-A100", effective_from=date(2025, 1, 1)))
    session.add(_master("syn-v2", "SYN-A100", effective_from=date(2026, 1, 1)))
    session.commit()
    resolution = _service(session).resolve("SYN-A100", date(2024, 6, 1))
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "unresolved_model"
    assert resolution.candidates
    assert all(
        item.invalid_reason == INVALID_NOT_EFFECTIVE_FOR_DATE for item in resolution.candidates
    )


def test_r1_two_models_hit_one_disabled_suspends_without_auto_adopting_the_live_one(
    session: Session,
):
    """SYNTHETIC (R1): one rule hits a live model, another hits a disabled one."""
    session.add(_master("syn-live", "SYN-LIVE-100"))
    session.add(_master("syn-dead", "SYN-DEAD-200", status="disabled"))
    for model_id in ("syn-live", "syn-dead"):
        session.add(
            ModelPattern(
                id=f"syn-p-{model_id}",
                model_id=model_id,
                pattern=r"SYN-[A-Z]100",
                priority=10,
                kind="regex",
                source="synthetic-test",
                created_by="synthetic-tester",
                created_at=NOW,
                updated_at=NOW,
            )
        )
    session.commit()
    extractor = SyntheticExtractor()
    resolution = _service(session, extractor).resolve("SYN-A100", date(2024, 6, 1))
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "multi_hit"
    # The live model is a candidate, but must NOT be auto-adopted.
    assert resolution.match is None or resolution.match.model_id != "syn-live"
    assert extractor.calls == 0
    reasons = sorted(item.invalid_reason for item in resolution.candidates if item.invalid_reason)
    assert reasons == [INVALID_DISABLED]
    # The disabled hit keeps its matched identity, which is why this is a multi-hit.
    assert sorted(item.identity for item in resolution.candidates) == ["syn-dead", "syn-live"]


def test_r2_two_models_hit_one_not_effective_yet_suspends(session: Session):
    """SYNTHETIC (R2): the second model exists but is not effective on that date."""
    session.add(_master("syn-live", "SYN-LIVE-100", effective_from=date(2024, 1, 1)))
    session.add(_master("syn-future", "SYN-FUTURE-300", effective_from=date(2026, 1, 1)))
    for model_id in ("syn-live", "syn-future"):
        session.add(
            ModelPattern(
                id=f"syn-p-{model_id}",
                model_id=model_id,
                pattern=r"SYN-[A-Z]100",
                priority=10,
                kind="regex",
                source="synthetic-test",
                created_by="synthetic-tester",
                created_at=NOW,
                updated_at=NOW,
            )
        )
    session.commit()
    resolution = _service(session).resolve("SYN-A100", date(2024, 6, 1))
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "multi_hit"
    assert resolution.match is None or resolution.match.model_id != "syn-live"
    reasons = sorted(item.invalid_reason for item in resolution.candidates if item.invalid_reason)
    assert reasons == [INVALID_NOT_EFFECTIVE_FOR_DATE]


def test_r7_overlapping_effective_versions_are_never_auto_selected(session: Session):
    """SYNTHETIC (R7): one code, two enabled versions overlapping on the date.

    Both versions are enabled and the detection date falls inside both ranges, so
    nothing may be auto-selected: no priority and no "first/last wins" guess.
    """
    session.add(
        _master(
            "syn-v1",
            "SYN-A100",
            effective_from=date(2024, 1, 1),
            effective_to=date(2025, 12, 31),
        )
    )
    session.add(
        _master(
            "syn-v2",
            "SYN-A100",
            effective_from=date(2025, 1, 1),
            effective_to=date(2026, 12, 31),
        )
    )
    session.commit()
    resolution = _service(session).resolve("SYN-A100", date(2025, 6, 1))

    assert resolution.state is ResolutionState.PENDING_MODEL
    # Per the 13-step order: no valid candidate survives -> unresolved_model (recorded
    # as-is; the version ambiguity itself is visible on the candidates below).
    assert resolution.reason == "unresolved_model"
    assert resolution.selected_model_id is None
    assert resolution.selected_model_code is None
    assert resolution.effective_confidence is None
    assert resolution.selected_source is None

    # Both versions stay visible for the reviewer: one invalid candidate per version,
    # each keeping its own matched identity, score, evidence and reason.
    ambiguous = tuple(
        item for item in resolution.candidates if item.invalid_reason == INVALID_AMBIGUOUS_VERSIONS
    )
    assert len(ambiguous) >= 2
    assert {"syn-v1", "syn-v2"}.issubset({item.matched_model_id for item in ambiguous})
    by_version = tuple(item for item in ambiguous if item.matched_model_id in {"syn-v1", "syn-v2"})
    assert {item.matched_model_id for item in by_version} == {"syn-v1", "syn-v2"}
    assert {item.model_code for item in by_version} == {"SYN-A100"}
    assert all(item.model_id is None for item in by_version)
    assert all(item.score == pytest.approx(1.0) for item in by_version)
    assert all(item.evidence for item in by_version)


def test_l1_exact_hit_is_auto_and_keeps_raw_text(session: Session):
    session.add(_master("syn-m-1", "SYN-A100"))
    session.commit()
    resolution = _service(session).resolve(" syn-a100 ", date(2024, 6, 1))
    assert resolution.state is ResolutionState.AUTO
    assert resolution.reason == "auto_accept"
    assert resolution.match is not None and resolution.match.model_id == "syn-m-1"
    assert resolution.raw_text == " syn-a100 "
    assert resolution.match.level is RecognitionLevel.L1


def test_unknown_text_is_suspended_and_never_guessed(session: Session):
    session.add(_master("syn-m-1", "SYN-A100"))
    session.commit()
    resolution = _service(session).resolve("TOTALLY-UNKNOWN-CODE", date(2024, 6, 1))
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "below_review"
    assert resolution.raw_text == "TOTALLY-UNKNOWN-CODE"


def test_l1_multi_hit_suspends_without_calling_l2_or_l3(session: Session):
    session.add(_master("syn-m-1", "SYN-A100"))
    session.add(_master("syn-m-2", "SYN-B200"))
    session.add(
        ModelPattern(
            id="syn-p-1",
            model_id="syn-m-1",
            pattern=r"SYN-[A-Z]\d{3}",
            priority=10,
            kind="regex",
            source="synthetic-test",
            created_by="synthetic-tester",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    session.add(
        ModelPattern(
            id="syn-p-2",
            model_id="syn-m-2",
            pattern=r"SYN-A\d{3}",
            priority=99,
            kind="regex",
            source="synthetic-test",
            created_by="synthetic-tester",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    session.commit()
    extractor = SyntheticExtractor()
    resolution = _service(session, extractor).resolve("SYN-A123", date(2024, 6, 1))
    # Both rules match: suspending immediately, L2/L3 are not allowed to override it.
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "multi_hit"
    assert extractor.calls == 0
    assert len(resolution.candidates) == 2


def test_l3_is_not_called_when_l2_is_strong_but_unconfirmed_is_suspended(session: Session):
    """D4 fix (was: ``test_l3_is_not_called_when_l2_is_strong_enough_to_auto_accept``).

    Old expectation: ``SYNTHETIC-A10O`` -> AUTO. New expectation: a strong *fuzzy*
    hit is **not** identity-confirmed, so it must suspend (PENDING) with no
    ``selected_*`` written; L3 is still never reached because L2 was strong.

    old -> AUTO (+ selected_model_id)
    new -> PENDING_MODEL (reason ``unconfirmed_candidate``), selected_* all None
    reason: fuzzy/difflib hits are unconfirmed; an unconfirmed candidate may never be
    auto-adopted or pre-selected (authorization #6).
    """
    session.add(_master("syn-m-1", "SYNTHETIC-A100"))
    session.commit()
    extractor = SyntheticExtractor()
    resolution = _service(session, extractor).resolve("SYNTHETIC-A10O", date(2024, 6, 1))
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == UNCONFIRMED_CANDIDATE
    assert resolution.selected_model_id is None
    assert resolution.selected_model_code is None
    assert resolution.effective_confidence is None
    assert resolution.selected_source is None
    assert extractor.calls == 0


def test_l3_is_called_when_l2_is_too_weak(session: Session):
    """L2 is too weak to confirm identity, so L3 is still consulted; but an
    unconfirmed fuzzy/prefix match must never be adopted — it suspends (PENDING)."""
    session.add(_master("syn-m-1", "SYNTHETIC-A100"))
    session.commit()
    extractor = SyntheticExtractor()
    resolution = _service(session, extractor).resolve("SYNTHETIC", date(2024, 6, 1))
    assert extractor.calls == 1
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.selected_model_id is None


def test_d4_unconfirmed_candidates_never_auto_adopted_or_preselected(session: Session):
    """D4 regression (Codex counterexamples). With only ``SYNTHETIC-ABC100`` in the
    catalog, inputs that merely resemble it must suspend (PENDING) and never write
    ``selected_*``: they are not identity-confirmed.

    * ``SYNTHETIC-ABC101`` — fuzzy (difflib 0.9375) of ``SYNTHETIC-ABC100``;
    * ``SYNTHETICABC100`` — separator-stripped loose form of the same code;
    * ``SYNTHETIC-XYZ999`` — fuzzy of an unrelated-looking code.
    """
    session.add(_master("syn-1", "SYNTHETIC-ABC100"))
    session.commit()
    service = _service(session)
    for text in ("SYNTHETIC-ABC101", "SYNTHETICABC100", "SYNTHETIC-XYZ999"):
        resolution = service.resolve(text, date(2024, 6, 1))
        assert resolution.state is ResolutionState.PENDING_MODEL, text
        assert resolution.reason == UNCONFIRMED_CANDIDATE, text
        assert resolution.selected_model_id is None, text
        assert resolution.selected_model_code is None, text
        assert resolution.effective_confidence is None, text
        assert resolution.selected_source is None, text
        # Candidate evidence must survive intact for the human reviewer.
        assert resolution.candidates


def test_d4_canonical_exact_input_still_auto_adopts(session: Session):
    """D4 baseline: a canonical exact hit IS identity-confirmed and still AUTO,
    so the correct auto-adoption path is preserved while the bug is fixed."""
    session.add(_master("syn-1", "SYNTHETIC-ABC100"))
    session.commit()
    resolution = _service(session).resolve("SYNTHETIC-ABC100", date(2024, 6, 1))
    assert resolution.state is ResolutionState.AUTO
    assert resolution.reason == "auto_accept"
    assert resolution.selected_model_id == "syn-1"
    assert resolution.selected_model_code == "SYNTHETIC-ABC100"
    assert resolution.selected_source is CandidateSource.ALIAS
    # The canonical manual-alias exact hit is also identity-confirming.
    session.add(
        ModelAlias(
            id="syn-a-1",
            alias="ABC-100-CUST",
            model_id="syn-1",
            source="synthetic-test",
            created_by="synthetic-tester",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    session.commit()
    alias_resolution = _service(session).resolve("ABC-100-CUST", date(2024, 6, 1))
    assert alias_resolution.state is ResolutionState.AUTO
    assert alias_resolution.selected_model_id == "syn-1"
    assert alias_resolution.selected_source is CandidateSource.ALIAS
    # The separator-stripped form of that alias is NOT confirmed -> PENDING.
    loose_alias = _service(session).resolve("ABC100CUST", date(2024, 6, 1))
    assert loose_alias.state is ResolutionState.PENDING_MODEL
    assert loose_alias.selected_model_id is None


def test_mock_result_is_adopted_but_never_auto_accepted(session: Session):
    # The mock resolves SYNTHETIC-A100 REV2 with 0.95 (above auto_accept), yet the L3
    # cap must keep it at HUMAN_REVIEW.
    session.add(_master("model-synthetic-a100", "SYNTHETIC-A100"))
    session.commit()
    extractor = MockModelExtractor()
    resolution = _service(session, extractor).resolve("SYNTHETIC-A100 REV2", date(2024, 6, 1))
    assert resolution.state is ResolutionState.HUMAN_REVIEW
    assert resolution.reason == "l3_no_auto"
    assert resolution.match is not None
    assert resolution.match.level is RecognitionLevel.L3
    assert resolution.match.confidence == pytest.approx(0.95)
    assert MOCK_MARKER in resolution.match.evidence


def test_weaker_mock_result_is_kept_as_an_invalid_candidate(session: Session):
    session.add(_master("model-synthetic-a100", "SYNTHETIC-A100"))
    session.commit()
    weaker = SyntheticExtractor(
        (
            ModelCandidate(
                model_id="model-synthetic-a100",
                model_code="SYNTHETIC-A100",
                score=0.70,
                source=CandidateSource.LLM,
                evidence="SYNTHETIC weaker mock candidate",
            ),
        )
    )
    resolution = _service(session, weaker).resolve("SYNTHETIC-A100 REV2", date(2024, 6, 1))
    assert weaker.calls == 1
    rejected = [item for item in resolution.candidates if item.invalid_reason]
    assert rejected and rejected[0].invalid_reason == INVALID_NOT_BETTER_THAN_L2
    assert rejected[0].model_id is None
    assert rejected[0].score == pytest.approx(0.70)


def test_version_not_effective_on_the_date_is_marked_not_dropped(session: Session):
    session.add(
        _master(
            "syn-v1", "SYN-A100", effective_from=date(2024, 1, 1), effective_to=date(2024, 6, 30)
        )
    )
    session.add(_master("syn-v2", "SYN-A100", effective_from=date(2024, 7, 1)))
    session.commit()
    resolution = _service(session).resolve("SYN-A100", date(2024, 3, 1))
    assert resolution.state is ResolutionState.AUTO
    assert resolution.match is not None and resolution.match.model_id == "syn-v1"
    invalid = [item for item in resolution.candidates if item.invalid_reason]
    assert len(invalid) == 1
    assert invalid[0].invalid_reason == INVALID_NOT_EFFECTIVE_FOR_DATE
    assert invalid[0].model_id is None
    assert invalid[0].score == 1.0
    assert invalid[0].evidence


def test_v3_enabled_version_wins_over_a_disabled_one(session: Session):
    session.add(_master("syn-old", "SYN-A100", status="disabled", effective_from=date(2023, 1, 1)))
    session.add(_master("syn-new", "SYN-A100", effective_from=date(2025, 1, 1)))
    session.commit()
    service = _service(session)
    resolution = service.resolve("SYN-A100", date(2025, 6, 1))
    assert resolution.state is ResolutionState.AUTO
    assert resolution.match is not None and resolution.match.model_id == "syn-new"
    # Without a detection date the disabled version still must not be selected.
    assert service.resolve("SYN-A100", None).match is not None
    assert service.resolve("SYN-A100", None).match.model_id == "syn-new"  # type: ignore[union-attr]


def test_v3_all_versions_disabled_suspends(session: Session):
    session.add(_master("syn-old", "SYN-A100", status="disabled", effective_from=date(2023, 1, 1)))
    session.commit()
    resolution = _service(session).resolve("SYN-A100", date(2025, 6, 1))
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "no_candidate"


def test_v4_without_a_date_several_enabled_versions_are_ambiguous(session: Session):
    session.add(_master("syn-v1", "SYN-A100", effective_from=date(2024, 1, 1)))
    session.add(_master("syn-v2", "SYN-A100", effective_from=date(2025, 1, 1)))
    session.commit()
    resolution = _service(session).resolve("SYN-A100", None)
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "unresolved_model"
    assert resolution.candidates
    assert all(item.invalid_reason == INVALID_AMBIGUOUS_VERSIONS for item in resolution.candidates)
    assert all(item.model_id is None for item in resolution.candidates)


def test_v4_without_a_date_a_single_enabled_version_is_allowed(session: Session):
    session.add(_master("syn-only", "SYN-A100", effective_from=date(2024, 1, 1)))
    session.commit()
    resolution = _service(session).resolve("SYN-A100", None)
    assert resolution.state is ResolutionState.AUTO
    assert resolution.match is not None and resolution.match.model_id == "syn-only"


def test_disabled_model_hit_by_a_rule_is_marked_disabled_not_guessed(session: Session):
    session.add(_master("syn-off", "SYN-A100", status="disabled"))
    session.add(
        ModelPattern(
            id="syn-p-1",
            model_id="syn-off",
            pattern=r"SYN-A\d{3}",
            priority=10,
            kind="regex",
            source="synthetic-test",
            created_by="synthetic-tester",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    session.commit()
    resolution = _service(session).resolve("SYN-A123", date(2024, 6, 1))
    assert resolution.state is ResolutionState.PENDING_MODEL
    assert resolution.reason == "unresolved_model"
    invalid = [item for item in resolution.candidates if item.invalid_reason]
    assert [item.invalid_reason for item in invalid] == [INVALID_DISABLED]
    # Score and evidence of the rejected candidate survive.
    assert invalid[0].score == 1.0
    assert "SYN-A123" in invalid[0].evidence


def test_resolution_never_writes_master_data(session: Session):
    session.add(_master("syn-m-1", "SYN-A100"))
    session.commit()
    service = _service(session, MockModelExtractor())
    service.resolve("SYN-A100", date(2024, 6, 1))
    service.resolve("UNKNOWN-1", date(2024, 6, 1))
    service.resolve("SYN-A100 REV2", date(2024, 6, 1))
    rows = list(session.scalars(select(ModelMaster)).all())
    assert len(rows) == 1
    assert rows[0].model_code == "SYN-A100"
