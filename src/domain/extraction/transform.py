"""Mapping boxes between a provider/pre-processed space and the original page.

Two rules drive this module (M3 scope §2.1):

* **corners, never x/y/w/h** — once rotation or skew is involved a rectangle is not
  described by its top-left plus a scaled width/height, so every box is mapped corner
  by corner and the axis-aligned envelope is taken afterwards;
* **never fabricate a locatable box** — a degenerate box, an invalid matrix or a box
  that lands entirely off the page yields ``None`` so the caller can suspend the field
  instead of drawing a plausible-but-false highlight.

Pure logic: no IO, no configuration, no clock.
"""

import math
from dataclasses import dataclass

from src.domain.extraction.types import BBox, Point

IDENTITY_REF = "identity"


@dataclass(frozen=True, slots=True)
class Transform:
    """An affine map ``(x, y) -> (a·x + b·y + e, c·x + d·y + f)``.

    A plain scale/translate is expressed with ``b = c = 0``; rotation and de-skew need
    the full matrix. ``ref`` identifies the transform instance so a stored field can
    always be traced back to how its box was produced.
    """

    a: float = 1.0
    b: float = 0.0
    c: float = 0.0
    d: float = 1.0
    e: float = 0.0
    f: float = 0.0
    ref: str = IDENTITY_REF

    @staticmethod
    def identity(ref: str = IDENTITY_REF) -> "Transform":
        """No-op map, used when a provider consumed the original image directly."""
        return Transform(ref=ref)

    @staticmethod
    def scaling(
        scale_x: float,
        scale_y: float,
        offset_x: float = 0.0,
        offset_y: float = 0.0,
        ref: str = "scale",
    ) -> "Transform":
        """Pure scale + translation (covers resize and crop, *not* rotation)."""
        return Transform(a=scale_x, d=scale_y, e=offset_x, f=offset_y, ref=ref)

    def determinant(self) -> float:
        return self.a * self.d - self.b * self.c

    def is_valid(self) -> bool:
        """A matrix is usable only when finite and invertible."""
        values = (self.a, self.b, self.c, self.d, self.e, self.f)
        if not all(math.isfinite(value) for value in values):
            return False
        determinant = self.determinant()
        return math.isfinite(determinant) and determinant != 0

    def apply_point(self, point: Point) -> Point:
        """Map a single point; the caller must have checked :meth:`is_valid`."""
        return Point(
            x=self.a * point.x + self.b * point.y + self.e,
            y=self.c * point.x + self.d * point.y + self.f,
        )

    def apply_bbox(
        self,
        bbox: BBox,
        *,
        page_width: int | None = None,
        page_height: int | None = None,
    ) -> BBox | None:
        """Map a box to the original space, or return ``None`` when it cannot be located.

        ``None`` is returned for: a degenerate input box, an invalid matrix,
        non-finite results, a box lying entirely outside the page, and a box that
        degenerates after clipping. Partial overflow is clipped and flagged with
        ``clipped=True`` — it is never silently accepted, and never invented.
        """
        if bbox.is_degenerate() or not self.is_valid():
            return None
        corners = [self.apply_point(corner) for corner in bbox.corners()]
        if not all(math.isfinite(corner.x) and math.isfinite(corner.y) for corner in corners):
            return None
        xs = [corner.x for corner in corners]
        ys = [corner.y for corner in corners]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)

        clipped = False
        if page_width is not None and page_height is not None:
            if max_x <= 0 or min_x >= page_width or max_y <= 0 or min_y >= page_height:
                return None  # fully off-page: keep the field, drop the false box.
            if min_x < 0 or min_y < 0 or max_x > page_width or max_y > page_height:
                clipped = True
                min_x = max(0.0, min_x)
                min_y = max(0.0, min_y)
                max_x = min(float(page_width), max_x)
                max_y = min(float(page_height), max_y)

        mapped = BBox(
            x=min_x,
            y=min_y,
            width=max_x - min_x,
            height=max_y - min_y,
            clipped=clipped,
        )
        if mapped.is_degenerate():
            return None
        return mapped
