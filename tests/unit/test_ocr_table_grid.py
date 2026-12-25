"""Unit tests for OCR upright orientation inference and deterministic table grid detection."""

from __future__ import annotations

import pytest

from scripts.scan_review import _calibration_cells
from src.domain.extraction.types import BBox
from src.infrastructure.ocr.cell_assignment import assign_cells
from src.infrastructure.ocr.page_preprocess import (
    decode_gray8_png,
    map_proc_bbox_to_orig,
    preprocess_page,
)
from src.infrastructure.ocr.table_grid import (
    build_calibration_payload,
    crop_col_bands,
    crop_grid_cells,
    crop_row_bands,
    detect_table_grid,
    infer_upright_rotation,
    map_grid_to_orig,
    merge_band_observations,
    remap_band_payload_to_orig,
)
from src.infrastructure.pdf.canonical_png import encode_gray8_png


def _rotate_box_cw(box: tuple[float, float, float, float], deg: int) -> list[float]:
    x, y, w, h = box
    if deg == 0:
        return [x, y, w, h]
    if deg == 90:
        return [1.0 - (y + h), x, h, w]
    if deg == 180:
        return [1.0 - (x + w), 1.0 - (y + h), w, h]
    if deg == 270:
        return [y, 1.0 - (x + w), h, w]
    raise ValueError(deg)


def _draw_synthetic_grid_png(
    width: int,
    height: int,
    rows: tuple[int, ...],
    cols: tuple[int, ...],
    *,
    marker_box: tuple[int, int, int, int] | None = None,
) -> bytes:
    buf = bytearray([250]) * (width * height)
    x_min, x_max = cols[0], cols[-1]
    y_min, y_max = rows[0], rows[-1]
    for ry in rows:
        for dy in (0, 1):
            yy = min(height - 1, ry + dy)
            for xx in range(x_min, x_max + 1):
                buf[yy * width + xx] = 20
    for cx in cols:
        for dx in (0, 1):
            xx = min(width - 1, cx + dx)
            for yy in range(y_min, y_max + 1):
                buf[yy * width + xx] = 20
    if marker_box is not None:
        mx, my, mw, mh = marker_box
        for yy in range(my, my + mh):
            for xx in range(mx, mx + mw):
                buf[yy * width + xx] = 15
    return encode_gray8_png(bytes(buf), width, height)


@pytest.mark.parametrize("needed_cw", [0, 90, 180, 270])
def test_infer_upright_rotation_recovers_all_quadrants(needed_cw: int) -> None:
    upright_obs = [
        ("示例工厂新能源材料有限公司", (0.28, 0.04, 0.40, 0.04)),
        ("数据原始记录", (0.38, 0.09, 0.20, 0.03)),
        ("批号", (0.12, 0.14, 0.08, 0.03)),
        ("2026-11-13", (0.24, 0.30, 0.14, 0.03)),
        ("1.24", (0.45, 0.55, 0.08, 0.03)),
    ]
    pre_rot = (360 - needed_cw) % 360
    rotated_obs = [
        {"text": text, "bbox": _rotate_box_cw(box, pre_rot)} for text, box in upright_obs
    ]
    assert infer_upright_rotation(rotated_obs, width=1240, height=1755) == needed_cw


def test_infer_upright_rotation_right_edge_vertical_header_and_edge_cases() -> None:
    right_edge_obs = [
        {
            "raw_text": "示例工厂新能源材料有限公司",
            "bbox": [0.947, 0.394, 0.055, 0.277],
            "bbox_origin": "lower-left normalized",
        },
        {
            "raw_text": "数据原始记录",
            "bbox": [0.922, 0.470, 0.040, 0.121],
            "bbox_origin": "lower-left normalized",
        },
        {
            "raw_text": "批号",
            "bbox": [0.924, 0.928, 0.021, 0.023],
            "bbox_origin": "lower-left normalized",
        },
    ]
    assert infer_upright_rotation(right_edge_obs, width=1240, height=1755) == 270
    upside_down_ll = [
        {
            "raw_text": "示例工厂新能源材料有限公司",
            "bbox": [0.30, 0.04, 0.40, 0.04],
            "bbox_origin": "lower-left normalized",
        },
        {
            "raw_text": "批号",
            "bbox": [0.75, 0.12, 0.10, 0.03],
            "bbox_origin": "lower-left normalized",
        },
    ]
    assert infer_upright_rotation(upside_down_ll, width=1755, height=1240) == 180
    assert infer_upright_rotation([], width=1240, height=1755) == 0

    pixel_obs = [
        {"text": "批号", "bbox": BBox(x=100.0, y=80.0, width=80.0, height=30.0)},
        {"text": "检测项目", "bbox": [220, 80, 140, 32]},
    ]
    assert infer_upright_rotation(pixel_obs, width=1200, height=900) == 0

    with pytest.raises(ValueError):
        infer_upright_rotation([], width=0, height=100)


def test_detect_table_grid_and_calibration_compatibility() -> None:
    rows = (20, 60, 100, 140)
    cols = (20, 65, 110, 155, 200)
    png_bytes = _draw_synthetic_grid_png(240, 180, rows, cols)

    grid = detect_table_grid(png_bytes, line_ratio=0.55)
    assert len(grid.row_lines) == 4
    assert len(grid.col_lines) == 5
    for actual, expected in zip(grid.row_lines, rows, strict=True):
        assert abs(actual - expected) <= 1
    for actual, expected in zip(grid.col_lines, cols, strict=True):
        assert abs(actual - expected) <= 1
    assert len(grid.cells) == 12
    assert grid.cells[0].cell_id == "r00_c00"
    assert grid.cells[-1].cell_id == "r02_c03"

    # Must satisfy assign_cells non-overlap & strict containment contract.
    assignments = assign_cells(
        grid.cells,
        (BBox(x=30.0, y=30.0, width=12.0, height=8.0),),
        width=240,
        height=180,
    )
    assert assignments[0].cell_id == "r00_c00"
    assert assignments[0].reason == "human_review_required"

    # Must satisfy scan_review calibration schema without edits.
    payload = build_calibration_payload(grid, page=1, image_sha256="deadbeef")
    calibrated = _calibration_cells(payload, width=240, height=180, page=1, image_sha256="deadbeef")
    assert len(calibrated) == 12


def test_crop_grid_cells_maps_marker_back_to_original() -> None:
    rows = (20, 60, 100)
    cols = (20, 70, 130)
    marker = (84, 74, 8, 5)
    png_bytes = _draw_synthetic_grid_png(160, 120, rows, cols, marker_box=marker)

    grid = detect_table_grid(png_bytes, line_ratio=0.55)
    crops = crop_grid_cells(png_bytes, grid, pad_px=4, inset_px=3)
    target = dict((cell.cell_id, page) for cell, page in crops)["r01_c01"]

    pw, ph, psamples = decode_gray8_png(target.png_bytes)
    xs = [c for r in range(ph) for c in range(pw) if psamples[r * pw + c] == 15]
    ys = [r for r in range(ph) for c in range(pw) if psamples[r * pw + c] == 15]
    assert xs and ys
    proc_box = BBox(
        x=float(min(xs)),
        y=float(min(ys)),
        width=float(max(xs) - min(xs) + 1),
        height=float(max(ys) - min(ys) + 1),
    )
    mapped = map_proc_bbox_to_orig(proc_box, target)
    assert mapped == BBox(x=84.0, y=74.0, width=8.0, height=5.0)


def test_detect_table_grid_blank_and_invalid_inputs() -> None:
    blank_png = encode_gray8_png(bytes([255]) * (120 * 80), 120, 80)
    grid = detect_table_grid(blank_png)
    assert grid.row_lines == ()
    assert grid.col_lines == ()
    assert grid.cells == ()

    with pytest.raises(ValueError):
        detect_table_grid(blank_png, dark_threshold=256)
    with pytest.raises(ValueError):
        detect_table_grid(blank_png, band_px=0)
    with pytest.raises(ValueError):
        detect_table_grid(blank_png, line_ratio=0.0)
    with pytest.raises(ValueError):
        detect_table_grid(blank_png, min_line_gap_px=1)
    with pytest.raises(ValueError):
        detect_table_grid(blank_png, min_cell_w=0)
    with pytest.raises(ValueError):
        build_calibration_payload(grid, page=0)
    with pytest.raises(ValueError):
        crop_grid_cells(blank_png, grid, pad_px=-1)
    with pytest.raises(ValueError):
        crop_grid_cells(blank_png, grid, inset_px=-1)
    with pytest.raises(ValueError):
        crop_row_bands(blank_png, grid, min_band_h=0)
    with pytest.raises(ValueError):
        crop_col_bands(blank_png, grid, min_band_w=0)


def test_crop_row_and_col_bands_roundtrip_and_validation() -> None:
    rows = (20, 60, 100, 140)
    cols = (20, 65, 110, 155, 200)
    marker = (120, 72, 10, 6)
    png_bytes = _draw_synthetic_grid_png(240, 180, rows, cols, marker_box=marker)
    grid = detect_table_grid(png_bytes, line_ratio=0.55)

    row_bands = crop_row_bands(png_bytes, grid, pad_px=8, inset_px=2)
    col_bands = crop_col_bands(png_bytes, grid, pad_px=8, inset_px=2)
    assert [band.band_id for band in row_bands] == ["row_00", "row_01", "row_02"]
    assert [band.band_id for band in col_bands] == ["col_00", "col_01", "col_02", "col_03"]

    for target_page in (row_bands[1].page, col_bands[2].page):
        pw, ph, psamples = decode_gray8_png(target_page.png_bytes)
        xs = [c for r in range(ph) for c in range(pw) if psamples[r * pw + c] == 15]
        ys = [r for r in range(ph) for c in range(pw) if psamples[r * pw + c] == 15]
        assert xs and ys
        proc_box = BBox(
            x=float(min(xs)),
            y=float(min(ys)),
            width=float(max(xs) - min(xs) + 1),
            height=float(max(ys) - min(ys) + 1),
        )
        assert map_proc_bbox_to_orig(proc_box, target_page) == BBox(
            x=120.0, y=72.0, width=10.0, height=6.0
        )

    blank_png = encode_gray8_png(bytes([255]) * (120 * 80), 120, 80)
    blank_grid = detect_table_grid(blank_png)
    assert crop_row_bands(blank_png, blank_grid) == ()
    assert crop_col_bands(blank_png, blank_grid) == ()


@pytest.mark.parametrize("rotation_deg", [90, 270])
def test_map_grid_to_orig_across_rotations(rotation_deg: int) -> None:
    upright_png = _draw_synthetic_grid_png(240, 180, (20, 60, 100, 140), (20, 75, 130, 185))
    # Turn upright image into rotated camera capture so rotating by ``rotation_deg`` restores it.
    pre_rot = (360 - rotation_deg) % 360
    captured = preprocess_page(upright_png, rotation_deg=pre_rot, pad_ratio=0.0)
    restored = preprocess_page(captured.png_bytes, rotation_deg=rotation_deg, pad_ratio=0.0)
    grid_upright = detect_table_grid(restored.png_bytes, line_ratio=0.55)
    assert len(grid_upright.cells) == 9

    orig_grid = map_grid_to_orig(grid_upright, restored)
    assert (orig_grid.width, orig_grid.height) == (captured.proc_width, captured.proc_height)
    assert len(orig_grid.cells) == 9

    payload = build_calibration_payload(orig_grid, page=1, image_sha256="cafebabe")
    calibrated = _calibration_cells(
        payload,
        width=orig_grid.width,
        height=orig_grid.height,
        page=1,
        image_sha256="cafebabe",
    )
    assert len(calibrated) == 9
    assert assign_cells(calibrated, (), width=orig_grid.width, height=orig_grid.height) == ()


@pytest.mark.parametrize("rotation_deg", [0, 270])
def test_remap_band_payload_to_orig_with_and_without_rotation(rotation_deg: int) -> None:
    upright_png = _draw_synthetic_grid_png(240, 180, (20, 80, 140), (20, 100, 180))
    if rotation_deg == 0:
        upright_page = None
        grid = detect_table_grid(upright_png, line_ratio=0.55)
        bands = crop_col_bands(upright_png, grid, pad_px=8, inset_px=1)
        orig_grid = grid
    else:
        pre_rot = (360 - rotation_deg) % 360
        captured = preprocess_page(upright_png, rotation_deg=pre_rot, pad_ratio=0.0)
        upright_page = preprocess_page(captured.png_bytes, rotation_deg=rotation_deg, pad_ratio=0.0)
        grid = detect_table_grid(upright_page.png_bytes, line_ratio=0.55)
        bands = crop_col_bands(upright_page.png_bytes, grid, pad_px=8, inset_px=1)
        orig_grid = map_grid_to_orig(grid, upright_page)

    band = bands[1]
    band_payload = {
        "schema": 1,
        "status": "PASS",
        "width": band.page.proc_width,
        "height": band.page.proc_height,
        "observations": [
            {"raw_text": "1.24", "confidence": 0.92, "bbox": [0.25, 0.65, 0.40, 0.15]}
        ],
    }
    tagged, dropped = remap_band_payload_to_orig(band_payload, band, upright_page=upright_page)
    assert dropped == 0
    assert len(tagged) == 1
    assert tagged[0]["source_band_id"] == "col_01"

    x, y, w, h = tagged[0]["bbox"]
    assert isinstance(x, float) and isinstance(y, float)
    assert isinstance(w, float) and isinstance(h, float)
    px_box = BBox(
        x=x * orig_grid.width,
        y=(1.0 - y - h) * orig_grid.height,
        width=w * orig_grid.width,
        height=h * orig_grid.height,
    )
    assigned = assign_cells(
        orig_grid.cells, (px_box,), width=orig_grid.width, height=orig_grid.height
    )
    assert assigned[0].cell_id == "r00_c01"


def test_merge_band_observations_preserves_headers_and_upgrades_cells() -> None:
    from src.infrastructure.ocr.cell_assignment import Cell

    cells = (
        Cell("r00_c00", BBox(20.0, 20.0, 80.0, 60.0)),
        Cell("r00_c01", BBox(100.0, 20.0, 80.0, 60.0)),
    )
    base = [
        {"raw_text": "示例工厂", "confidence": 0.99, "bbox": [0.10, 0.92, 0.50, 0.04]},
        {"raw_text": "260924-4", "confidence": 0.85, "bbox": [0.35, 0.65, 0.20, 0.12]},
        {"raw_text": "1.1|", "confidence": 0.30, "bbox": [0.15, 0.65, 0.18, 0.12]},
        {"raw_text": "0.08", "confidence": 0.60, "bbox": [0.50, 0.65, 0.18, 0.12]},
    ]
    bands = [
        {
            "raw_text": "1.12",
            "confidence": 0.88,
            "bbox": [0.15, 0.65, 0.16, 0.12],
            "source_band_id": "col_00",
        },
        {
            "raw_text": "|",
            "confidence": 0.20,
            "bbox": [0.40, 0.65, 0.05, 0.12],
            "source_band_id": "col_00",
        },
    ]
    merged = merge_band_observations(base, bands, cells, width=240, height=180)
    texts = [item["raw_text"] for item in merged]
    assert texts == ["示例工厂", "260924-4", "0.08", "1.12"]

    assert merge_band_observations(base, bands, (), width=240, height=180) == base
    with pytest.raises(ValueError):
        merge_band_observations(base, bands, cells, width=0, height=180)
