"""Coordinate transforms: corners mapped, degenerate boxes never fabricated."""

import math

from src.domain.extraction.transform import Transform
from src.domain.extraction.types import BBox, Point


def test_identity_leaves_box_unchanged():
    box = BBox(x=10.0, y=20.0, width=30.0, height=40.0)
    mapped = Transform.identity().apply_bbox(box)
    assert mapped == box


def test_scaling_maps_corners():
    box = BBox(x=10.0, y=10.0, width=10.0, height=10.0)
    mapped = Transform.scaling(2.0, 2.0).apply_bbox(box)
    assert mapped == BBox(x=20.0, y=20.0, width=20.0, height=20.0)


def test_rotation_uses_full_affine_on_all_four_corners():
    """A 90-degree rotation cannot be expressed as scaled x/y/w/h — corners are mapped."""
    rotated = Transform(a=0.0, b=-1.0, c=1.0, d=0.0, ref="rotate90")
    box = BBox(x=0.0, y=0.0, width=10.0, height=4.0)
    mapped = rotated.apply_bbox(box)
    assert mapped is not None
    assert mapped.width == 4.0
    assert mapped.height == 10.0
    assert mapped.x == -4.0
    assert mapped.y == 0.0


def test_partial_overflow_is_clipped_and_flagged():
    box = BBox(x=90.0, y=10.0, width=20.0, height=10.0)
    mapped = Transform.identity().apply_bbox(box, page_width=100, page_height=50)
    assert mapped is not None
    assert mapped.clipped is True
    assert mapped.x + mapped.width == 100.0


def test_fully_off_page_returns_none_instead_of_a_fake_box():
    box = BBox(x=300.0, y=10.0, width=20.0, height=10.0)
    assert Transform.identity().apply_bbox(box, page_width=100, page_height=50) is None


def test_zero_area_box_returns_none():
    assert Transform.identity().apply_bbox(BBox(x=1.0, y=1.0, width=0.0, height=5.0)) is None


def test_non_finite_box_returns_none():
    assert Transform.identity().apply_bbox(BBox(x=math.nan, y=1.0, width=5.0, height=5.0)) is None
    assert Transform.identity().apply_bbox(BBox(x=1.0, y=1.0, width=math.inf, height=5.0)) is None


def test_singular_matrix_is_rejected():
    singular = Transform(a=1.0, b=1.0, c=1.0, d=1.0, ref="singular")
    assert singular.is_valid() is False
    assert singular.apply_bbox(BBox(x=1.0, y=1.0, width=5.0, height=5.0)) is None


def test_non_finite_matrix_is_rejected():
    broken = Transform(a=math.nan, ref="nan")
    assert broken.is_valid() is False


def test_box_that_degenerates_after_clipping_returns_none():
    # A box hanging entirely off the left edge would clip to zero width.
    box = BBox(x=-50.0, y=10.0, width=20.0, height=10.0)
    assert Transform.identity().apply_bbox(box, page_width=100, page_height=50) is None


def test_overflowing_coordinates_return_none_instead_of_infinity():
    """A mapping that overflows to infinity cannot be drawn, so it is refused."""
    box = BBox(x=1e308, y=0.0, width=1e308, height=10.0)
    assert Transform.scaling(10.0, 10.0).apply_bbox(box) is None


def test_box_collapsing_to_zero_area_under_mapping_returns_none():
    # The matrix stays invertible (determinant 1e-320), yet the width underflows to
    # zero — a box that cannot be drawn must not be reported as drawn.
    box = BBox(x=0.0, y=0.0, width=1e-5, height=10.0)
    assert Transform.scaling(1e-320, 1.0, ref="collapse").apply_bbox(box) is None


def test_apply_point_is_affine():
    transform = Transform.scaling(3.0, 4.0, offset_x=1.0, offset_y=2.0)
    assert transform.apply_point(Point(1.0, 1.0)) == Point(4.0, 6.0)


def test_corners_cover_all_four_edges():
    box = BBox(x=0.0, y=0.0, width=2.0, height=3.0)
    assert len(box.corners()) == 4
    assert (2.0, 3.0) in [(point.x, point.y) for point in box.corners()]
