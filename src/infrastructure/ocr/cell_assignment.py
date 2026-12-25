"""Conservative diagnostic assignment to explicitly supplied page rectangles.

All rectangles share original-image top-left pixel coordinates. This helper does
not detect a table, recognize text, establish geometry provenance, or approve data.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from src.domain.extraction.types import BBox


@dataclass(frozen=True, slots=True)
class Cell:
    cell_id: str
    bbox: BBox


@dataclass(frozen=True, slots=True)
class Assignment:
    cell_id: str | None
    reason: str


def _valid(box: BBox, width: int, height: int) -> bool:
    values = (box.x, box.y, box.width, box.height)
    try:
        finite = all(type(v) in (int, float) and math.isfinite(v) for v in values)
    except (TypeError, OverflowError):
        return False
    return (
        finite
        and not box.clipped
        and box.x >= 0
        and box.y >= 0
        and box.width > 0
        and box.height > 0
        and box.x + box.width <= width
        and box.y + box.height <= height
    )


def _overlap(a: BBox, b: BBox) -> bool:
    return (
        a.x < b.x + b.width
        and b.x < a.x + a.width
        and a.y < b.y + b.height
        and b.y < a.y + a.height
    )


def assign_cells(
    cells: tuple[Cell, ...], observations: tuple[BBox, ...], *, width: int, height: int
) -> tuple[Assignment, ...]:
    """Match only strict containment; all outputs require human verification.

    Touching a boundary, crossing cells, missing cells and invalid observations
    remain unresolved. Overlapping or duplicate cell definitions reject the layout.
    """
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError("invalid page dimensions")
    seen: set[str] = set()
    for index, cell in enumerate(cells):
        if not cell.cell_id.strip() or cell.cell_id in seen or not _valid(cell.bbox, width, height):
            raise ValueError("invalid cell layout")
        if any(_overlap(cell.bbox, previous.bbox) for previous in cells[:index]):
            raise ValueError("overlapping cells")
        seen.add(cell.cell_id)
    results: list[Assignment] = []
    for box in observations:
        if not _valid(box, width, height):
            results.append(Assignment(None, "invalid_observation"))
            continue
        matches = [
            cell.cell_id
            for cell in cells
            if cell.bbox.x < box.x
            and cell.bbox.y < box.y
            and box.x + box.width < cell.bbox.x + cell.bbox.width
            and box.y + box.height < cell.bbox.y + cell.bbox.height
        ]
        results.append(
            Assignment(matches[0], "human_review_required")
            if len(matches) == 1
            else Assignment(None, "unresolved_cell")
        )
    return tuple(results)
