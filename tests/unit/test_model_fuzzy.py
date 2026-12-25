"""L2 fuzzy recognition with difflib. All fixtures are SYNTHETIC."""

from datetime import date
from time import perf_counter

from src.domain.model.fuzzy import FuzzyRecognizer, similarity
from src.domain.model.types import CandidateSource, ModelCatalog, ModelCatalogEntry

SYNTHETIC_DATE = date(2024, 1, 1)


def _entry(model_id: str, model_code: str, *, status: str = "enabled") -> ModelCatalogEntry:
    return ModelCatalogEntry(
        model_id=model_id,
        model_code=model_code,
        status=status,
        effective_from=SYNTHETIC_DATE,
        effective_to=None,
        aliases=(),
    )


SYNTHETIC_CATALOG = ModelCatalog(
    entries=(
        _entry("syn-001", "SYNTHETIC-A100"),
        _entry("syn-002", "SYNTHETIC-B200"),
        _entry("syn-003", "SYNTHETIC-C300"),
        _entry("syn-004", "SYNTHETIC-D400"),
        _entry("syn-005", "SYNTHETIC-E500"),
        _entry("syn-900", "SYNTHETIC-OFF", status="disabled"),
    ),
    patterns=(),
)


def test_similarity_uses_sequence_matcher_ratio():
    assert similarity("ABC", "ABC") == 1.0
    assert similarity("ABC", "ABD") < 1.0
    assert similarity("", "ABC") == 0.0
    assert similarity("ABC", "") == 0.0


def test_exact_text_scores_one_and_resolves_model_id():
    candidates = FuzzyRecognizer().recognize("SYNTHETIC-A100", SYNTHETIC_CATALOG)
    top = candidates[0]
    assert top.model_code == "SYNTHETIC-A100"
    assert top.model_id == "syn-001"
    assert top.score == 1.0
    assert top.source is CandidateSource.FUZZY


def test_near_miss_ranks_the_right_code_first():
    candidates = FuzzyRecognizer().recognize("SYNTHETIC-A10", SYNTHETIC_CATALOG)
    assert candidates[0].model_code == "SYNTHETIC-A100"
    assert candidates[0].model_id == "syn-001"


def test_top_three_only_and_scores_are_descending():
    candidates = FuzzyRecognizer().recognize("SYNTHETIC-X999", SYNTHETIC_CATALOG)
    assert len(candidates) == 3
    scores = [item.score for item in candidates]
    assert scores == sorted(scores, reverse=True)
    assert {item.model_id for item in candidates} <= {
        "syn-001",
        "syn-002",
        "syn-003",
        "syn-004",
        "syn-005",
    }


def test_limit_is_configurable():
    candidates = FuzzyRecognizer(limit=2).recognize("SYNTHETIC-X999", SYNTHETIC_CATALOG)
    assert len(candidates) == 2


def test_disabled_models_are_not_comparable():
    codes = {
        item.model_code for item in FuzzyRecognizer().recognize("SYNTHETIC-OFF", SYNTHETIC_CATALOG)
    }
    assert "SYNTHETIC-OFF" not in codes


def test_ambiguous_version_leaves_model_id_unresolved():
    # Two enabled versions of the same code: the fuzzy layer must not pick one.
    ambiguous = ModelCatalog(
        entries=(
            _entry("syn-v1", "SYNTHETIC-A100"),
            ModelCatalogEntry(
                model_id="syn-v2",
                model_code="SYNTHETIC-A100",
                status="enabled",
                effective_from=date(2025, 1, 1),
                effective_to=None,
                aliases=(),
            ),
        ),
        patterns=(),
    )
    candidates = FuzzyRecognizer().recognize("SYNTHETIC-A100", ambiguous)
    assert len(candidates) == 1
    assert candidates[0].model_id is None
    assert candidates[0].model_code == "SYNTHETIC-A100"


def test_two_codes_of_one_model_collapse_into_a_single_candidate():
    # Same model_id registered under two codes: keep the best scoring one only.
    shared = ModelCatalog(
        entries=(_entry("syn-001", "SYNTHETIC-A100"), _entry("syn-001", "SYNTHETIC-A100-ALT")),
        patterns=(),
    )
    candidates = FuzzyRecognizer().recognize("SYNTHETIC-A100", shared)
    assert len(candidates) == 1
    assert candidates[0].model_id == "syn-001"


def test_l2_scales_to_two_thousand_similar_models():
    """SYNTHETIC performance guard (V6).

    Measured on this machine: 2000 enabled models -> about 0.08 s for one lookup
    (4 SequenceMatcher ratios per model). The 2.0 s budget is ~25x headroom so the
    assertion stays a regression guard on slow machines, not a micro-benchmark.
    """
    catalog = ModelCatalog(
        entries=tuple(
            _entry(f"syn-perf-{index:04d}", f"SYNTHETIC-P{index:04d}-Q{index:03d}")
            for index in range(2000)
        ),
        patterns=(),
    )
    recognizer = FuzzyRecognizer()
    recognizer.recognize("SYNTHETIC-P0000-Q000", catalog)  # warm-up
    started = perf_counter()
    candidates = recognizer.recognize("SYNTHETIC-P1234-Q234", catalog)
    elapsed = perf_counter() - started
    assert len(candidates) == 3
    assert candidates[0].model_id == "syn-perf-1234"
    assert elapsed < 2.0, f"L2 lookup too slow: {elapsed:.3f}s"


def test_empty_text_yields_zero_scores_but_still_reports_candidates():
    candidates = FuzzyRecognizer().recognize("", SYNTHETIC_CATALOG)
    assert candidates
    assert all(item.score == 0.0 for item in candidates)
