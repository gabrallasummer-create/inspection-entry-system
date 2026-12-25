"""Cell ownership stays conservative for uncertain scanned table geometry."""

import pytest

from src.domain.extraction.types import BBox
from src.infrastructure.ocr.cell_assignment import Cell, assign_cells

CELLS = (Cell("left", BBox(0, 0, 50, 50)), Cell("right", BBox(50, 0, 50, 50)))


def test_only_fully_interior_boxes_get_a_review_candidate():
    result = assign_cells(
        CELLS,
        (BBox(1, 1, 10, 10), BBox(49, 5, 2, 10), BBox(40, 5, 10, 10), BBox(5, 60, 5, 5)),
        width=100,
        height=100,
    )
    assert [(r.cell_id, r.reason) for r in result] == [
        ("left", "human_review_required"),
        (None, "unresolved_cell"),
        (None, "unresolved_cell"),
        (None, "unresolved_cell"),
    ]


@pytest.mark.parametrize(
    "box",
    [BBox(-1, 1, 2, 2), BBox(1, 1, 0, 2), BBox(1, 1, 2, 2, True), BBox(float("nan"), 1, 2, 2)],
)
def test_invalid_observations_remain_unresolved(box):
    assert assign_cells(CELLS, (box,), width=100, height=100)[0].reason == "invalid_observation"


@pytest.mark.parametrize(
    "cells",
    [
        (Cell("a", BBox(0, 0, 40, 40)), Cell("b", BBox(39, 0, 40, 40))),
        (Cell("a", BBox(0, 0, 40, 40)), Cell("a", BBox(50, 0, 40, 40))),
        (Cell("", BBox(0, 0, 40, 40)),),
        (Cell("a", BBox(90, 0, 40, 40)),),
    ],
)
def test_ambiguous_or_invalid_layout_is_rejected(cells):
    with pytest.raises(ValueError):
        assign_cells(cells, (), width=100, height=100)


def test_empty_layout_and_boolean_dimensions():
    assert assign_cells((), (BBox(1, 1, 2, 2),), width=100, height=100)[0].cell_id is None
    with pytest.raises(ValueError):
        assign_cells((), (), width=True, height=100)


@pytest.mark.parametrize("value", [True, "1", 10**400])
def test_malformed_numeric_values_cannot_assign_or_define_cells(value):
    box = BBox(value, 1, 2, 2)
    assert assign_cells(CELLS, (box,), width=100, height=100)[0].reason == "invalid_observation"
    with pytest.raises(ValueError):
        assign_cells((Cell("bad", box),), (), width=100, height=100)
