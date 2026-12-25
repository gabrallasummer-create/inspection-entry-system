"""L1 exact recognition. Catalogs are SYNTHETIC fixtures, not real master data."""

from datetime import date

from src.domain.model.exact import ExactRecognizer
from src.domain.model.types import (
    CandidateSource,
    ModelCatalog,
    ModelCatalogEntry,
    ModelPatternRule,
)

SYNTHETIC_DATE = date(2024, 1, 1)


def _entry(
    model_id: str,
    model_code: str,
    *,
    status: str = "enabled",
    aliases: tuple[str, ...] = (),
) -> ModelCatalogEntry:
    return ModelCatalogEntry(
        model_id=model_id,
        model_code=model_code,
        status=status,
        effective_from=SYNTHETIC_DATE,
        effective_to=None,
        aliases=aliases,
    )


SYNTHETIC_CATALOG = ModelCatalog(
    entries=(
        _entry("syn-001", "SYN-A100", aliases=("客户件号-A100", "A100-OLD")),
        _entry("syn-002", "SYN-B200"),
        _entry("syn-003", "SYN-C300", status="disabled", aliases=("OFF-C300",)),
    ),
    patterns=(ModelPatternRule("syn-001", r"SYN-A\d{3}", 10, "regex"),),
)


def test_exact_code_hit_scores_one_and_keeps_evidence():
    candidates = ExactRecognizer().recognize(" syn-a100 ", SYNTHETIC_CATALOG)
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.model_id == "syn-001"
    assert candidate.model_code == "SYN-A100"
    assert candidate.score == 1.0
    assert candidate.source is CandidateSource.ALIAS
    assert "syn-a100" in candidate.evidence


def test_alias_channel_hits_and_normalises_case_and_width():
    candidates = ExactRecognizer().recognize("客户件号-a100", SYNTHETIC_CATALOG)
    assert [item.model_id for item in candidates] == ["syn-001"]


def test_loose_channel_matches_when_separators_are_missing():
    # "SYN A100" has no alias, but the loose variant "SYNA100" equals the code.
    candidates = ExactRecognizer().recognize("SYN A100", SYNTHETIC_CATALOG)
    assert [item.model_code for item in candidates] == ["SYN-A100"]


def test_disabled_model_never_matches():
    assert ExactRecognizer().recognize("OFF-C300", SYNTHETIC_CATALOG) == ()
    assert ExactRecognizer().recognize("SYN-C300", SYNTHETIC_CATALOG) == ()


def test_pattern_hit_uses_fullmatch_and_records_rule():
    candidates = ExactRecognizer().recognize("SYN-A123", SYNTHETIC_CATALOG)
    assert [item.source for item in candidates] == [CandidateSource.PATTERN]
    assert candidates[0].model_id == "syn-001"
    assert "priority=10" in candidates[0].evidence


def test_invalid_pattern_is_ignored_without_raising():
    broken = ModelCatalog(
        entries=(_entry("syn-001", "SYN-A100"),),
        patterns=(ModelPatternRule("syn-001", "SYN-[A", 10, "regex"),),
    )
    assert ExactRecognizer().recognize("SYN-A100", broken) != ()
    assert len(ExactRecognizer().recognize("SYN-A999", broken)) == 0


def test_multiple_model_ids_are_all_returned_never_narrowed():
    # Two patterns from different models match the same text: both must be returned.
    ambiguous = ModelCatalog(
        entries=(_entry("syn-001", "SYN-A100"), _entry("syn-002", "SYN-B200")),
        patterns=(
            ModelPatternRule("syn-001", r"SYN-[A-Z]\d{3}", 10, "regex"),
            ModelPatternRule("syn-002", r"SYN-A\d{3}", 99, "regex"),
        ),
    )
    candidates = ExactRecognizer().recognize("SYN-A100", ambiguous)
    model_ids = {item.model_id for item in candidates}
    assert model_ids == {"syn-001", "syn-002"}
    assert len(candidates) == 2


def test_several_sources_of_the_same_model_collapse_into_one_candidate():
    # The code and its own regex both hit syn-001: still a single candidate, so the
    # duplicate source cannot be mistaken for an ambiguous margin by the router.
    candidates = ExactRecognizer().recognize(" syn-a100 ", SYNTHETIC_CATALOG)
    assert len(candidates) == 1
    assert candidates[0].model_id == "syn-001"
    assert candidates[0].source is CandidateSource.ALIAS


def test_same_model_id_from_multiple_exact_rows_is_returned_once():
    catalog = ModelCatalog(
        entries=(
            _entry("syn-001", "SYN-A100", aliases=("FORM-A100",)),
            _entry("syn-001", "SYN-A100", aliases=("ARCHIVE-A100",)),
        ),
        patterns=(),
    )
    candidates = ExactRecognizer().recognize("SYN-A100", catalog)
    assert len(candidates) == 1
    assert candidates[0].model_id == "syn-001"
    assert candidates[0].confirmed
