"""Content-based upright orientation inference and deterministic table grid detector.

All geometry uses top-left pixel or normalized coordinates matching ``page_preprocess``
and ``cell_assignment``. Outputs remain unapproved evidence requiring human review.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from src.domain.extraction.types import BBox
from src.infrastructure.ocr.cell_assignment import Cell, assign_cells
from src.infrastructure.ocr.page_preprocess import (
    CropBox,
    PreprocessedPage,
    decode_gray8_png,
    map_proc_bbox_to_orig,
    preprocess_page,
    remap_vision_payload_to_orig,
)

DEFAULT_HEADER_ANCHORS: tuple[str, ...] = (
    "示例工厂",
    "数据原始记录",
    "检测项目",
    "批号",
    "生产日期",
    "日期",
)

_VALID_ROTATIONS: tuple[int, ...] = (0, 90, 180, 270)


@dataclass(frozen=True, slots=True)
class TableGrid:
    """Detected rectilinear grid lines and non-overlapping cell rectangles."""

    width: int
    height: int
    row_lines: tuple[int, ...]
    col_lines: tuple[int, ...]
    cells: tuple[Cell, ...]


@dataclass(frozen=True, slots=True)
class GridBand:
    """Cropped row or column band image tied to its unpadded grid bounding box."""

    band_id: str
    bbox: BBox
    page: PreprocessedPage


def _extract_bbox(raw_bbox: Any) -> tuple[float, float, float, float] | None:
    if isinstance(raw_bbox, BBox):
        coords = (raw_bbox.x, raw_bbox.y, raw_bbox.width, raw_bbox.height)
    elif isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
        coords = (raw_bbox[0], raw_bbox[1], raw_bbox[2], raw_bbox[3])
    else:
        return None
    if not all(
        isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)
        for val in coords
    ):
        return None
    x, y, w, h = (float(val) for val in coords)
    if w <= 0.0 or h <= 0.0:
        return None
    return (x, y, w, h)


def _normalize_bbox(
    coords: tuple[float, float, float, float],
    *,
    width: int,
    height: int,
    lower_left: bool = False,
) -> tuple[float, float, float, float]:
    x, y, w, h = coords
    if max(x + w, y + h) > 1.5:
        nx, ny, nw, nh = (x / width, y / height, w / width, h / height)
    else:
        nx, ny, nw, nh = (x, y, w, h)
    if lower_left:
        ny = 1.0 - (ny + nh)
    return (nx, ny, nw, nh)


def _rotate_norm_bbox(
    coords: tuple[float, float, float, float], rotation_deg: int
) -> tuple[float, float, float, float]:
    x, y, w, h = coords
    if rotation_deg == 0:
        return (x, y, w, h)
    if rotation_deg == 90:
        return (1.0 - (y + h), x, h, w)
    if rotation_deg == 180:
        return (1.0 - (x + w), 1.0 - (y + h), w, h)
    return (y, 1.0 - (x + w), h, w)


def infer_upright_rotation(
    observations: Sequence[Mapping[str, Any]],
    *,
    width: int,
    height: int,
    anchors: Sequence[str] = DEFAULT_HEADER_ANCHORS,
) -> int:
    """Infer clockwise rotation (0/90/180/270) needed to orient a page upright.

    Accepts OCR observation mappings with ``text`` and ``bbox`` (normalized ``[x, y, w, h]``
    or pixel coordinates). Prefers orientations where multi-character lines are horizontal
    (``width >= height``) and header anchors sit cleanly in the upper region of the page.
    """
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError("invalid page dimensions")

    parsed: list[tuple[str, tuple[float, float, float, float]]] = []
    for obs in observations:
        text_raw = obs.get("text")
        if not isinstance(text_raw, str):
            text_raw = obs.get("raw_text")
        if not isinstance(text_raw, str):
            continue
        text = "".join(text_raw.split())
        if not text:
            continue
        raw_coords = _extract_bbox(obs.get("bbox"))
        if raw_coords is None:
            continue
        origin = str(obs.get("bbox_origin", "")).lower()
        parsed.append(
            (
                text,
                _normalize_bbox(
                    raw_coords,
                    width=width,
                    height=height,
                    lower_left="lower-left" in origin,
                ),
            )
        )

    if not parsed:
        return 0

    clean_anchors = tuple("".join(anchor.split()) for anchor in anchors if anchor.strip())
    scores: dict[int, float] = {}
    for deg in _VALID_ROTATIONS:
        score = 0.0
        for text, norm_box in parsed:
            nx, ny, nw, nh = _rotate_norm_bbox(norm_box, deg)
            cy = ny + nh * 0.5
            is_anchor = any(anchor in text for anchor in clean_anchors)
            if is_anchor:
                score += 6.0 if nw >= nh else -4.0
                if cy < 0.45:
                    score += 5.0 * (1.0 - max(0.0, cy) / 0.45)
                else:
                    score -= 3.0 * min(1.0, (cy - 0.45) / 0.55)
            elif len(text) >= 2:
                score += 1.0 if nw >= nh else -0.5
                if cy < 0.35 and nw >= nh:
                    score += 0.25
        scores[deg] = score

    return max(_VALID_ROTATIONS, key=lambda deg: (round(scores[deg], 6), 1 if deg == 0 else 0))


def _dark_translation_table(dark_threshold: int) -> bytes:
    return bytes([49] * dark_threshold + [48] * (256 - dark_threshold))


def _extract_line_centers(
    ratios: list[float], *, line_ratio: float, min_gap_px: int
) -> tuple[int, ...]:
    peaks: list[tuple[int, float]] = []
    start: int | None = None
    best_ratio = 0.0
    for idx, ratio in enumerate(ratios):
        if ratio >= line_ratio:
            if start is None:
                start = idx
                best_ratio = ratio
            elif ratio > best_ratio:
                best_ratio = ratio
        elif start is not None:
            peaks.append(((start + idx - 1) // 2, best_ratio))
            start = None
            best_ratio = 0.0
    if start is not None:
        peaks.append(((start + len(ratios) - 1) // 2, best_ratio))

    if not peaks:
        return ()

    merged: list[tuple[int, float]] = [peaks[0]]
    for center, ratio in peaks[1:]:
        prev_center, prev_ratio = merged[-1]
        if center - prev_center < min_gap_px:
            if ratio > prev_ratio:
                merged[-1] = (center, ratio)
        else:
            merged.append((center, ratio))
    return tuple(center for center, _ in merged)


def _compute_band_ratios(masks: list[int], *, band_px: int, denominator: int) -> list[float]:
    count = len(masks)
    if count == 0:
        return []
    eff_band = min(band_px, count)
    before = (eff_band - 1) // 2
    after = eff_band - before
    ratios: list[float] = []
    for idx in range(count):
        start = max(0, idx - before)
        end = min(count, idx + after)
        combined = 0
        for pos in range(start, end):
            combined |= masks[pos]
        ratios.append(combined.bit_count() / denominator)
    return ratios


def detect_table_grid(
    png_bytes: bytes,
    *,
    dark_threshold: int = 205,
    band_px: int = 7,
    line_ratio: float = 0.45,
    min_line_gap_px: int = 24,
    min_cell_w: int = 18,
    min_cell_h: int = 14,
) -> TableGrid:
    """Detect rectilinear table grid lines and non-overlapping cell boxes in a Gray8 PNG."""
    if not (0 <= dark_threshold <= 255):
        raise ValueError("dark_threshold must be in [0, 255]")
    if band_px < 1:
        raise ValueError("band_px must be >= 1")
    if not (0.0 < line_ratio <= 1.0) or not math.isfinite(line_ratio):
        raise ValueError("line_ratio must be in (0.0, 1.0]")
    if min_line_gap_px < 2:
        raise ValueError("min_line_gap_px must be >= 2")
    if min_cell_w < 1 or min_cell_h < 1:
        raise ValueError("minimum cell dimensions must be >= 1")

    width, height, samples = decode_gray8_png(png_bytes)
    table = _dark_translation_table(dark_threshold)

    row_masks = [
        int(samples[y * width : (y + 1) * width].translate(table), 2) for y in range(height)
    ]
    h_ratios = _compute_band_ratios(row_masks, band_px=band_px, denominator=width)
    row_lines = _extract_line_centers(h_ratios, line_ratio=line_ratio, min_gap_px=min_line_gap_px)
    if len(row_lines) < 2:
        return TableGrid(width=width, height=height, row_lines=row_lines, col_lines=(), cells=())

    y0 = row_lines[0]
    y1 = row_lines[-1]
    span_h = y1 - y0 + 1
    if span_h < min_cell_h:
        return TableGrid(width=width, height=height, row_lines=row_lines, col_lines=(), cells=())

    span_translated = samples[y0 * width : (y1 + 1) * width].translate(table)
    col_masks = [int(span_translated[x::width], 2) for x in range(width)]
    v_ratios = _compute_band_ratios(col_masks, band_px=band_px, denominator=span_h)
    col_lines = _extract_line_centers(v_ratios, line_ratio=line_ratio, min_gap_px=min_line_gap_px)
    if len(col_lines) < 2:
        return TableGrid(
            width=width, height=height, row_lines=row_lines, col_lines=col_lines, cells=()
        )

    cells: list[Cell] = []
    for r_idx in range(len(row_lines) - 1):
        y_top = row_lines[r_idx]
        y_bot = row_lines[r_idx + 1]
        cell_h = y_bot - y_top
        if cell_h < min_cell_h:
            continue
        for c_idx in range(len(col_lines) - 1):
            x_left = col_lines[c_idx]
            x_right = col_lines[c_idx + 1]
            cell_w = x_right - x_left
            if cell_w < min_cell_w:
                continue
            cells.append(
                Cell(
                    cell_id=f"r{r_idx:02d}_c{c_idx:02d}",
                    bbox=BBox(
                        x=float(x_left),
                        y=float(y_top),
                        width=float(cell_w),
                        height=float(cell_h),
                    ),
                )
            )

    return TableGrid(
        width=width,
        height=height,
        row_lines=row_lines,
        col_lines=col_lines,
        cells=tuple(cells),
    )


def build_calibration_payload(
    grid: TableGrid,
    *,
    page: int = 1,
    image_sha256: str = "",
) -> dict[str, Any]:
    """Build a schema-v1 calibration payload compatible with ``scripts.scan_review``."""
    if type(page) is not int or page < 1:
        raise ValueError("page must be an integer >= 1")
    return {
        "schema": 1,
        "page": page,
        "width": grid.width,
        "height": grid.height,
        "image_sha256": image_sha256,
        "cells": [
            {
                "cell_id": cell.cell_id,
                "bbox": [cell.bbox.x, cell.bbox.y, cell.bbox.width, cell.bbox.height],
            }
            for cell in grid.cells
        ],
    }


def _validate_crop_params(
    pad_px: int, inset_px: int, *, min_size: int | None = None, size_name: str = ""
) -> None:
    if type(pad_px) is not int or pad_px < 0:
        raise ValueError("pad_px must be >= 0")
    if type(inset_px) is not int or inset_px < 0:
        raise ValueError("inset_px must be >= 0")
    if min_size is not None and (type(min_size) is not int or min_size < 1):
        raise ValueError(f"{size_name} must be >= 1")


def _crop_inset_box(
    png_bytes: bytes,
    box: BBox,
    *,
    pad_px: int,
    inset_px: int,
) -> PreprocessedPage:
    raw_x = int(box.x)
    raw_y = int(box.y)
    raw_w = int(box.width)
    raw_h = int(box.height)
    eff_inset_x = inset_px if raw_w > 2 * inset_px else 0
    eff_inset_y = inset_px if raw_h > 2 * inset_px else 0
    crop_box = CropBox(
        x=raw_x + eff_inset_x,
        y=raw_y + eff_inset_y,
        width=raw_w - 2 * eff_inset_x,
        height=raw_h - 2 * eff_inset_y,
    )
    padding = (pad_px, pad_px, pad_px, pad_px)
    return preprocess_page(png_bytes, rotation_deg=0, pad_px=padding, crop_box=crop_box)


def crop_grid_cells(
    png_bytes: bytes,
    grid: TableGrid,
    *,
    pad_px: int = 4,
    inset_px: int = 1,
) -> tuple[tuple[Cell, PreprocessedPage], ...]:
    """Crop every cell in ``grid`` into a padded ``PreprocessedPage`` preserving mapping."""
    _validate_crop_params(pad_px, inset_px)
    return tuple(
        (cell, _crop_inset_box(png_bytes, cell.bbox, pad_px=pad_px, inset_px=inset_px))
        for cell in grid.cells
    )


def crop_row_bands(
    png_bytes: bytes,
    grid: TableGrid,
    *,
    pad_px: int = 8,
    inset_px: int = 1,
    min_band_h: int = 14,
) -> tuple[GridBand, ...]:
    """Crop full horizontal table rows spanned across ``grid.col_lines``."""
    _validate_crop_params(pad_px, inset_px, min_size=min_band_h, size_name="min_band_h")
    if len(grid.row_lines) < 2 or len(grid.col_lines) < 2:
        return ()
    x_min = grid.col_lines[0]
    span_w = grid.col_lines[-1] - x_min
    if span_w < 1:
        return ()

    bands: list[GridBand] = []
    for r_idx in range(len(grid.row_lines) - 1):
        y_top = grid.row_lines[r_idx]
        band_h = grid.row_lines[r_idx + 1] - y_top
        if band_h < min_band_h:
            continue
        box = BBox(x=float(x_min), y=float(y_top), width=float(span_w), height=float(band_h))
        page = _crop_inset_box(png_bytes, box, pad_px=pad_px, inset_px=inset_px)
        bands.append(GridBand(band_id=f"row_{r_idx:02d}", bbox=box, page=page))
    return tuple(bands)


def crop_col_bands(
    png_bytes: bytes,
    grid: TableGrid,
    *,
    pad_px: int = 8,
    inset_px: int = 1,
    min_band_w: int = 18,
) -> tuple[GridBand, ...]:
    """Crop full vertical table columns spanned across ``grid.row_lines``."""
    _validate_crop_params(pad_px, inset_px, min_size=min_band_w, size_name="min_band_w")
    if len(grid.row_lines) < 2 or len(grid.col_lines) < 2:
        return ()
    y_min = grid.row_lines[0]
    span_h = grid.row_lines[-1] - y_min
    if span_h < 1:
        return ()

    bands: list[GridBand] = []
    for c_idx in range(len(grid.col_lines) - 1):
        x_left = grid.col_lines[c_idx]
        band_w = grid.col_lines[c_idx + 1] - x_left
        if band_w < min_band_w:
            continue
        box = BBox(x=float(x_left), y=float(y_min), width=float(band_w), height=float(span_h))
        page = _crop_inset_box(png_bytes, box, pad_px=pad_px, inset_px=inset_px)
        bands.append(GridBand(band_id=f"col_{c_idx:02d}", bbox=box, page=page))
    return tuple(bands)


def map_grid_to_orig(grid: TableGrid, page: PreprocessedPage) -> TableGrid:
    """Project cells detected on ``page`` back into ``ORIG`` page coordinates."""
    mapped: list[Cell] = []
    for cell in grid.cells:
        orig_box = map_proc_bbox_to_orig(cell.bbox, page)
        if orig_box is None or orig_box.clipped:
            continue
        mapped.append(Cell(cell_id=cell.cell_id, bbox=orig_box))
    return TableGrid(
        width=page.orig_width,
        height=page.orig_height,
        row_lines=(),
        col_lines=(),
        cells=tuple(mapped),
    )


def remap_band_payload_to_orig(
    band_payload: Mapping[str, object],
    band: GridBand,
    *,
    upright_page: PreprocessedPage | None = None,
) -> tuple[list[dict[str, object]], int]:
    """Remap one cropped band probe payload back to ``ORIG`` coordinates and tag provenance."""
    remapped, dropped = remap_vision_payload_to_orig(band_payload, band.page)
    if upright_page is not None:
        remapped, dropped_rot = remap_vision_payload_to_orig(remapped, upright_page)
        dropped += dropped_rot
    raw_obs = remapped.get("observations")
    if not isinstance(raw_obs, list):
        raise ValueError("remapped observations must be a list")
    tagged: list[dict[str, object]] = []
    for item in raw_obs:
        if not isinstance(item, Mapping):
            raise ValueError("each observation must be a mapping")
        copied = dict(item)
        copied["source_band_id"] = band.band_id
        tagged.append(copied)
    return tagged, dropped


def _vision_obs_to_pixel_boxes(
    observations: Sequence[Mapping[str, object]],
    *,
    width: int,
    height: int,
) -> tuple[BBox, ...]:
    boxes: list[BBox] = []
    for obs in observations:
        coords = _extract_bbox(obs.get("bbox"))
        if coords is None:
            boxes.append(BBox(x=-1.0, y=-1.0, width=0.0, height=0.0, clipped=True))
            continue
        x, y, w, h = coords
        boxes.append(
            BBox(
                x=x * width,
                y=(1.0 - y - h) * height,
                width=w * width,
                height=h * height,
            )
        )
    return tuple(boxes)


def merge_band_observations(
    base_observations: Sequence[Mapping[str, object]],
    band_observations: Sequence[Mapping[str, object]],
    cells: tuple[Cell, ...],
    *,
    width: int,
    height: int,
) -> list[dict[str, object]]:
    """Replace full-page observations inside cells covered cleanly by band observations.

    Preserves all base headers, unresolved cross-cell text, and uncovered cells.
    """
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError("invalid page dimensions")
    if not cells:
        return [dict(item) for item in base_observations]

    band_boxes = _vision_obs_to_pixel_boxes(band_observations, width=width, height=height)
    band_assigns = assign_cells(cells, band_boxes, width=width, height=height)
    kept_band: list[dict[str, object]] = []
    covered_cells: set[str] = set()
    for obs, asgn in zip(band_observations, band_assigns, strict=True):
        if asgn.cell_id is not None:
            covered_cells.add(asgn.cell_id)
            kept_band.append(dict(obs))

    base_boxes = _vision_obs_to_pixel_boxes(base_observations, width=width, height=height)
    base_assigns = assign_cells(cells, base_boxes, width=width, height=height)
    kept_base = [
        dict(obs)
        for obs, asgn in zip(base_observations, base_assigns, strict=True)
        if asgn.cell_id not in covered_cells
    ]
    return kept_base + kept_band
