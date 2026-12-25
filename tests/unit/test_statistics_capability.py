"""Synthetic numerical references for overall and within-group capability."""

import subprocess
import sys
from decimal import ROUND_DOWN, Decimal, localcontext
from pathlib import Path

import pytest

from src.domain.statistics.capability import measure_capability


def values(*texts: str) -> list[Decimal]:
    return [Decimal(text) for text in texts]


def test_uses_pooled_within_variance_and_overall_sample_variance_separately():
    result = measure_capability(
        values("2", "4", "8", "10", "12"),
        lower=Decimal("0"),
        upper=Decimal("15"),
        subgroup_sizes=(2, 3),
    )
    assert result.sample_count == 5 and result.below_reference_sample_size
    assert result.mean == Decimal("7.2")
    # Within SSE = 2 + 8, df = 3; overall SSE = 68.8, df = 4.
    assert abs(result.within_sigma**2 - Decimal(10) / 3) < Decimal("1e-26")
    assert abs(result.overall_sigma**2 - Decimal("17.2")) < Decimal("1e-26")
    assert abs(result.cp - Decimal(15) / (6 * result.within_sigma)) < Decimal("1e-26")
    assert abs(result.pp - Decimal(15) / (6 * result.overall_sigma)) < Decimal("1e-26")
    assert abs(result.cpk - Decimal("7.2") / (3 * result.within_sigma)) < Decimal("1e-26")
    assert abs(result.ppk - Decimal("7.2") / (3 * result.overall_sigma)) < Decimal("1e-26")


def test_without_subgroup_information_only_overall_indices_are_available():
    result = measure_capability(values("1", "2", "3"), lower=Decimal("-1"), upper=Decimal("5"))
    assert (result.overall_sigma, result.pp, result.ppk) == (Decimal(1), Decimal(1), Decimal(1))
    assert (result.within_sigma, result.cp, result.cpk) == (None, None, None)


def test_one_sided_and_outside_specification_result_stays_signed():
    result = measure_capability(values("8", "9", "10"), lower=None, upper=Decimal("6"))
    assert result.pp is None
    assert result.ppk == Decimal("-1")


def test_handles_no_observations_singletons_and_zero_dispersion():
    low, high = Decimal(0), Decimal(20)
    assert measure_capability([], lower=low, upper=high).mean is None
    one = measure_capability(values("1"), lower=low, upper=high, subgroup_sizes=(1,))
    assert (one.overall_sigma, one.within_sigma, one.pp, one.cp) == (None, None, None, None)
    fixed = measure_capability(values("2", "2", "2"), lower=low, upper=high, subgroup_sizes=(1, 2))
    assert (fixed.overall_sigma, fixed.within_sigma) == (0, 0)
    assert (fixed.pp, fixed.ppk, fixed.cp, fixed.cpk) == (None, None, None, None)


def test_preserves_small_variation_at_a_large_offset_and_is_context_independent():
    samples = values(
        "100000000000000000000000000000000000001", "100000000000000000000000000000000000003"
    )
    kw = {
        "lower": Decimal("100000000000000000000000000000000000000"),
        "upper": Decimal("100000000000000000000000000000000000006"),
    }
    first = measure_capability(samples, **kw)
    with localcontext() as context:
        context.prec = 3
        context.rounding = ROUND_DOWN
        assert measure_capability(samples, **kw) == first
    assert first.overall_sigma > 1
    assert first.ppk > 0


@pytest.mark.parametrize("groups", [(), (0, 2), (True, 1), (3,)])
def test_refuses_guessed_or_invalid_subgroup_partitions(groups):
    with pytest.raises(ValueError, match="partition"):
        measure_capability(
            values("1", "2"), lower=Decimal(0), upper=Decimal(5), subgroup_sizes=groups
        )


@pytest.mark.parametrize("sample", [Decimal("NaN"), Decimal("1e500"), 0.2])
def test_refuses_unusable_values(sample):
    with pytest.raises(ValueError):
        measure_capability([sample], lower=Decimal(0), upper=Decimal(5))


def test_limits_and_sample_reference_boundary():
    low, high = Decimal(0), Decimal(5)
    with pytest.raises(ValueError, match="specification limits"):
        measure_capability([], lower=None, upper=None)
    with pytest.raises(ValueError, match="specification limits"):
        measure_capability([], lower=high, upper=low)
    with pytest.raises(ValueError, match="sample count"):
        measure_capability([Decimal(1)] * 10001, lower=low, upper=high)
    assert measure_capability([Decimal(1)] * 24, lower=low, upper=high).below_reference_sample_size
    assert not measure_capability(
        [Decimal(1)] * 25, lower=low, upper=high
    ).below_reference_sample_size


def test_first_import_has_fixed_arithmetic_settings():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from decimal import Decimal, DefaultContext, Inexact, ROUND_DOWN
DefaultContext.traps[Inexact] = True
DefaultContext.rounding = ROUND_DOWN
DefaultContext.Emin = 0
from src.domain.statistics.capability import measure_capability
answer = measure_capability((Decimal(1), Decimal(2)), lower=Decimal(0), upper=Decimal(5))
assert answer.mean == Decimal("1.5")
assert answer.overall_sigma == Decimal("0.70710678118654752440084436210484903928")
""",
        ],
        check=True,
        capture_output=True,
        cwd=Path(__file__).resolve().parents[2],
    )


def test_rejects_oversized_sequences_without_expanding_them():
    with pytest.raises(ValueError, match="partition"):
        measure_capability(
            values("1", "2"),
            lower=Decimal(0),
            upper=Decimal(5),
            subgroup_sizes=range(1, 10**20),
        )
    with pytest.raises(ValueError, match="sample count"):
        measure_capability(range(10**20), lower=Decimal(0), upper=Decimal(5))
