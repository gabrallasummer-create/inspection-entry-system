"""M6 explicit physical-unit policy; no business limits and no alternative evaluator."""

from decimal import Decimal

from src.domain.judgment.types import JudgmentPolicy


def review_judgment_policy() -> JudgmentPolicy:
    factors = {
        "mm": "1",
        "cm": "10",
        "m": "1000",
        "um": "0.001",
        "inch": "25.4",
        "%": "0.01",
        "ppm": "0.000001",
        "ppb": "0.000000001",
        "mah/g": "1",
        "m2/g": "1",
        "m²/g": "1",
        "g/cm3": "1",
        "g/cm³": "1",
        "g/ml": "1",
        "kg/m3": "0.001",
    }
    dimensions = {
        **{u: "length" for u in ("mm", "cm", "m", "um", "inch")},
        **{u: "ratio" for u in ("%", "ppm", "ppb")},
        "mah/g": "specific_charge",
        **{u: "specific_surface_area" for u in ("m2/g", "m²/g")},
        **{u: "density" for u in ("g/cm3", "g/cm³", "g/ml", "kg/m3")},
    }
    return JudgmentPolicy(
        minor_band_width_ratio=Decimal("0.20"),
        formula_precision=28,
        unit_table={unit: Decimal(factor) for unit, factor in factors.items()},
        unit_dimensions=dimensions,
    )
