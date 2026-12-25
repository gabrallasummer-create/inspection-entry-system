"""Normalisation rules. All fixtures here are SYNTHETIC (no real scan text)."""

from src.domain.model.normalize import (
    fold_ambiguous,
    normalize_canonical,
    normalize_loose,
    normalize_report,
)


def test_canonical_trims_uppercases_and_collapses_whitespace():
    assert normalize_canonical("  demo-a d 500  ") == "DEMO-A D 500"
    assert normalize_canonical("DEMO-A\tD\n500") == "DEMO-A D 500"


def test_canonical_keeps_structural_separators():
    # SYNTHETIC: the hyphen carries model meaning, it must survive normalisation.
    assert normalize_canonical(" demo-a-500 ") == "DEMO-A-500"
    assert normalize_canonical("syn_a100") == "SYN_A100"


def test_canonical_unifies_fullwidth_forms():
    assert normalize_canonical("ｄｅｍｏ-ａ-５００") == "DEMO-A-500"


def test_loose_removes_separators_and_spaces():
    assert normalize_loose("DEMO-A-500") == "DEMOA500"
    assert normalize_loose("syn a100") == "SYNA100"


def test_fold_is_disabled_by_default():
    assert fold_ambiguous("A1O") == "A1O"
    assert normalize_report("A1O").folded is False
    assert normalize_report("A1O").canonical == "A1O"


def test_fold_only_applies_next_to_a_digit():
    assert fold_ambiguous("A1O", enabled=True) == "A10"
    assert fold_ambiguous("I2", enabled=True) == "12"
    assert fold_ambiguous("S5", enabled=True) == "55"
    assert fold_ambiguous("B8", enabled=True) == "88"
    assert fold_ambiguous("Z2", enabled=True) == "22"
    # No digit neighbour -> untouched, we never guess on letters alone.
    assert fold_ambiguous("MODEL-OX", enabled=True) == "MODEL-OX"


def test_report_evidence_shows_source_and_canonical():
    plain = normalize_report(" demo-a-500 ")
    assert plain.canonical == "DEMO-A-500"
    assert plain.loose == "DEMOA500"
    assert "原文" in plain.evidence and "DEMO-A-500" in plain.evidence
    assert "folded" not in plain.evidence

    folded = normalize_report("A1O", fold=True)
    assert folded.canonical == "A10"
    assert folded.folded is True
    assert "folded" in folded.evidence
