from decimal import Decimal

import pytest

from src.adapters.wps.legacy_append_payload import build_synthetic_append_cells


def test_missing_surface_omits_measurement_and_report() -> None:
    cells = build_synthetic_append_cells(
        package_no="X20-TEST-PK-1", batch_no="X20-TEST-B_2", measured_surface=None
    )
    assert [(cell["col"], cell["formula"]) for cell in cells] == [
        (2, "X20-TEST-PK-1"),
        (3, "X20-TEST-B_2"),
    ]


@pytest.mark.parametrize(
    "package", ["=1+1", "+123", "-123", "@SUM", "\tABC", "ABC\n", "000123", "1e3", "2026-11-13"]
)
def test_rejects_unsafe_package_identifier(package: str) -> None:
    with pytest.raises(ValueError, match="identifiers"):
        build_synthetic_append_cells(
            package_no=package, batch_no="X20-TEST-B_2", measured_surface=None
        )


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "1e1000000", "1e-1000000"])
def test_rejects_unrepresentable_measurements(value: str) -> None:
    with pytest.raises(ValueError, match="measured surface"):
        build_synthetic_append_cells(
            package_no="X20-TEST-PK-1", batch_no="X20-TEST-B_2", measured_surface=Decimal(value)
        )
