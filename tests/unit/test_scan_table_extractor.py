from __future__ import annotations

from src.application.evidence_query_service import FieldView
from src.application.scan_table_extractor import (
    PageExtractionInput,
    extract_batch_rows,
    match_canonical_key,
)


def _fv(
    idx: int,
    text: str,
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    confidence: float = 0.95,
    field_name: str | None = None,
    normalized_value: str | None = None,
    page_no: int = 1,
) -> FieldView:
    return FieldView(
        field_id=f"f-{idx}",
        page_no=page_no,
        field_name=field_name,
        raw_text=text,
        normalized_value=normalized_value,
        unit=None,
        value_qualifier="exact",
        value_uncertainty=None,
        uncertainty_invalid=False,
        confidence=confidence,
        source="ocr",
        provider="apple-vision-offline",
        provider_version="1.0.0",
        locatable=True,
        bbox={"x": x, "y": y, "width": w, "height": h, "clipped": False},
        bbox_space="ORIG",
        provider_bbox_raw=None,
        provider_bbox_space="ORIG",
        transform_ref=None,
        group_key=None,
        record_no=None,
        row_no=None,
        col_no=None,
        needs_review=False,
        review_reasons=(),
        anomalies=(),
        suggestions=(),
        model_bound_id=None,
        model_state=None,
        model_binding_basis=None,
        model_template_applied=False,
        model_evidence=None,
        model_guard=None,
    )


def test_match_canonical_key_handles_units_and_ocr_confusions() -> None:
    assert match_canonical_key("D0 (um)") == "d00"
    assert match_canonical_key("DO") == "d00"
    assert match_canonical_key("Dmax") == "d100"
    assert match_canonical_key("振实密度\n(g/cm3)") == "tap_density"
    assert match_canonical_key("比表面积(m²/g)") == "ssa"
    assert match_canonical_key("报告比表") == "reported_ssa"
    assert match_canonical_key("碳量") == "fixed_carbon"
    assert match_canonical_key("S") == "s"
    assert match_canonical_key("s") is None


def test_extract_upright_table_merges_multiline_headers_and_skips_spec_row() -> None:
    # Canvas 1000 x 1000
    fields = [
        # Header band 1 (y=40)
        _fv(1, "日期", 20, 40, 80, 22),
        _fv(2, "批号", 140, 40, 80, 22),
        _fv(3, "D0 (um)", 260, 40, 80, 22),
        _fv(4, "D10", 380, 40, 70, 22),
        _fv(5, "D50", 480, 40, 70, 22),
        _fv(6, "振实密", 590, 40, 80, 22),
        _fv(7, "比表面", 720, 40, 80, 22),
        # Header band 2 (y=68) completing split headers
        _fv(8, "度(g/cm3)", 590, 68, 85, 22),
        _fv(9, "积(m2/g)", 720, 68, 85, 22),
        # Spec sub-header row (y=110) — should be skipped!
        _fv(10, ">5.0", 380, 110, 70, 20),
        _fv(11, "12.5-15.5", 480, 110, 80, 20),
        _fv(12, "0.5-1.5", 720, 110, 70, 20),
        # Data row 1 (y=160)
        _fv(13, "2026/11/20", 15, 160, 95, 22),
        _fv(14, "TH261118", 135, 160, 95, 22),
        _fv(15, "4.439", 260, 160, 75, 22),
        _fv(16, "8.148", 380, 160, 75, 22),
        _fv(17, "14.162", 480, 160, 80, 22),
        _fv(18, "0.857", 595, 160, 70, 22, confidence=0.60),
        _fv(19, "1.02", 725, 160, 70, 22),
    ]
    table = extract_batch_rows("batch-1", [PageExtractionInput(1, 1000, 1000, fields)])
    assert table.detected_rotations[1] == 0
    assert len(table.rows) == 1
    row = table.rows[0]
    assert row.values == {
        "production_date": "2026-11-20",
        "batch_no": "TH261118",
        "d00": "4.439",
        "d10": "8.148",
        "d50": "14.162",
        "tap_density": "0.857",
        "ssa": "1.02",
    }
    assert row.low_confidence_fields == ("tap_density",)
    assert any("低置信度" in w for w in table.warnings)


def test_extract_rotated_page_270_clockwise_to_upright() -> None:
    # Start with upright coordinates (u_x, u_y, u_w, u_h) on a 1000x1000 canvas,
    # then rotate 90° clockwise so the extractor must infer rotation_deg=270.
    def rot90(ux: float, uy: float, uw: float, uh: float) -> tuple[float, float, float, float]:
        return (1000.0 - (uy + uh), ux, uh, uw)

    upright = [
        ("数据原始记录", 320, 40, 260, 28, 0.99),
        ("日期", 40, 120, 70, 24, 0.99),
        ("批号", 160, 120, 70, 24, 0.99),
        ("D10", 300, 120, 70, 24, 0.99),
        ("D50", 430, 120, 70, 24, 0.99),
        ("水分", 560, 120, 70, 24, 0.99),
        ("2026/11/13", 35, 190, 95, 24, 0.95),
        ("B261113", 155, 190, 90, 24, 0.92),
        ("8.41", 300, 190, 70, 24, 0.90),
        ("14.32", 430, 190, 75, 24, 0.91),
        ("0.08", 560, 190, 70, 24, 0.88),
    ]
    fields = []
    for idx, (text, ux, uy, uw, uh, conf) in enumerate(upright):
        rx, ry, rw, rh = rot90(ux, uy, uw, uh)
        fields.append(_fv(idx, text, rx, ry, rw, rh, confidence=conf))

    table = extract_batch_rows("batch-rot", [PageExtractionInput(1, 1000, 1000, fields)])
    assert table.detected_rotations[1] == 270
    assert len(table.rows) == 1
    assert table.rows[0].values == {
        "production_date": "2026-11-13",
        "batch_no": "B261113",
        "d10": "8.41",
        "d50": "14.32",
        "moisture": "0.08",
    }


def test_extract_fallback_key_value_when_no_table_header() -> None:
    fields = [
        _fv(1, "8.92", 10, 10, 40, 20, field_name="D10", normalized_value="8.92"),
        _fv(2, "水分: 0.06%", 10, 50, 80, 20),
    ]
    table = extract_batch_rows("batch-kv", [PageExtractionInput(1, 500, 500, fields)])
    assert len(table.rows) == 1
    assert table.rows[0].values == {"d10": "8.92", "moisture": "0.06"}
    assert any("键值对回退" in w for w in table.warnings)
