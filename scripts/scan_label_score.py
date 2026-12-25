"""Compare calibrated manual transcriptions with one image-bound OCR diagnostic run."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import Counter
from pathlib import Path

from scripts.scan_capture import _read_calibration, _read_image
from scripts.scan_review import _calibration_cells, _number, render_page
from src.domain.extraction.types import BBox
from src.infrastructure.ocr.cell_assignment import assign_cells
from src.infrastructure.ocr.vision_geometry import decode_png_header


def _touches(left: BBox, right: BBox) -> bool:
    return (
        left.x <= right.x + right.width
        and right.x <= left.x + left.width
        and left.y <= right.y + right.height
        and right.y <= left.y + left.height
    )


def score_page(
    image: bytes, calibration: object, labels: object, probe: object, *, source_page: int
) -> dict[str, object]:
    """Report separate coverage and exact-text counts without exposing transcriptions."""
    if type(source_page) is not int or not 1 <= source_page <= 1000:
        raise ValueError("invalid source page")
    header = decode_png_header(image)
    width, height = header.width, header.height
    digest = hashlib.sha256(image).hexdigest()
    if not 0 < width * height <= 20_000_000:
        raise ValueError("invalid PNG dimensions")
    cells = _calibration_cells(calibration, page=1, width=width, height=height, image_sha256=digest)
    if not isinstance(labels, dict) or set(labels) != {
        "schema",
        "source_page",
        "image_sha256",
        "width",
        "height",
        "cells",
    }:
        raise ValueError("invalid label fields")
    for key, expected in (
        ("schema", 1),
        ("source_page", source_page),
        ("width", width),
        ("height", height),
    ):
        if type(labels[key]) is not int or labels[key] != expected:
            raise ValueError("label page or dimensions mismatch")
    if labels["image_sha256"] != digest:
        raise ValueError("label image mismatch")
    entries = labels["cells"]
    if not isinstance(entries, list) or len(entries) != len(cells):
        raise ValueError("label cells do not match calibration")
    for cell, entry in zip(cells, entries, strict=True):
        if not isinstance(entry, dict) or set(entry) != {"cell_id", "bbox", "state", "text"}:
            raise ValueError("invalid label entry")
        box = cell.bbox
        rectangle = entry["bbox"]
        if (
            not isinstance(rectangle, list)
            or [_number(v) for v in rectangle] != [box.x, box.y, box.width, box.height]
            or entry["cell_id"] != cell.cell_id
        ):
            raise ValueError("label cells do not match calibration")
        state, value = entry["state"], entry["text"]
        if state == "readable":
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ValueError("invalid readable label")
        elif state not in ("blank", "unclear", "cross_cell", "unreviewed") or value is not None:
            raise ValueError("invalid label state or text")

    if (
        not isinstance(probe, dict)
        or probe.get("input_sha256") != digest
        or probe.get("provider") != "Apple Vision"
        or type(probe.get("perform_count")) is not int
        or probe["perform_count"] != 1
    ):
        raise ValueError("OCR result does not match image or expected probe")
    if probe.get("orientation") != "up; pre-oriented pixels only":
        raise ValueError("unexpected OCR page orientation")
    # Reuse the evidence viewer's strict response contract (including bounds and confidence).
    render_page(image, probe, 1)
    texts: dict[str, list[str]] = {cell.cell_id: [] for cell in cells}
    boxes = []
    for observation in probe["observations"]:
        if observation.get("bbox_origin") != "lower-left normalized":
            raise ValueError("unexpected OCR bbox origin")
        x, y, w, h = [_number(v) for v in observation["bbox"]]
        left, top, pixel_width, pixel_height = (
            x * width,
            (1 - y - h) * height,
            w * width,
            h * height,
        )
        if not all(
            math.isfinite(value)
            for value in (
                left,
                top,
                pixel_width,
                pixel_height,
                left + pixel_width,
                top + pixel_height,
            )
        ):
            raise ValueError("non-finite OCR pixel projection")
        boxes.append(BBox(left, top, pixel_width, pixel_height))
    assignments = assign_cells(cells, tuple(boxes), width=width, height=height)
    unresolved: set[str] = set()
    for observation, box, assignment in zip(probe["observations"], boxes, assignments, strict=True):
        if assignment.cell_id is not None:
            texts[assignment.cell_id].append(observation["raw_text"])
        else:
            unresolved.update(cell.cell_id for cell in cells if _touches(box, cell.bbox))

    counts: Counter[str] = Counter()
    for entry in entries:
        state, cell_id = entry["state"], entry["cell_id"]
        if state in ("unreviewed", "unclear", "cross_cell"):
            counts[state] += 1
            continue
        candidates = texts[cell_id]
        if cell_id in unresolved or len(candidates) > 1:
            counts[f"{state}_ocr_ambiguous"] += 1
        elif state == "blank":
            counts["blank_with_text" if candidates else "blank_no_text"] += 1
        elif not candidates:
            counts["readable_missing"] += 1
        else:
            counts[
                "readable_exact" if candidates[0] == entry["text"] else "readable_different"
            ] += 1
    return {
        "source_page": source_page,
        "probe_status": probe["status"],
        "reviewed_readable": sum(entry["state"] == "readable" for entry in entries),
        "reviewed_blank": sum(entry["state"] == "blank" for entry in entries),
        "counts": dict(sorted(counts.items())),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("calibration", type=Path)
    parser.add_argument("labels", type=Path)
    parser.add_argument("ocr", type=Path)
    parser.add_argument("--source-page", type=int, required=True)
    args = parser.parse_args()
    result = score_page(
        _read_image(args.image),
        _read_calibration(args.calibration),
        _read_calibration(args.labels),
        _read_calibration(args.ocr),
        source_page=args.source_page,
    )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
