"""Pure normalization of a raw probe-shaped Vision response into R1 adapter input.

OFFLINE / SYNTHETIC-ONLY. This module does not call Apple Vision, does not spawn
subprocesses, does not read real image files, and does not touch production
transport. It reshapes a *raw probe-shaped* response (as emitted by the local
probe in ``recognize`` mode) into the strict dict consumed by
``vision_response_adapter.decode_vision_response``.

It adds only:
  * ``page_no`` — taken from the caller-supplied ``OcrPageInput``;
  * ``bbox_space="ORIG"`` / ``orientation="up"`` — set ONLY when an explicit
    offline geometric-evidence object establishes the geometric premise.

Everything else (``schema`` / ``status`` / ``width`` / ``height`` /
``observations``) is passed through verbatim and validated strictly by the R1
adapter; a probe ``FAIL`` or any malformed field is preserved as a rejection
and is NEVER washed into success.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from src.domain.extraction.types import OcrPageInput, OcrResult

from .vision_response_adapter import (
    VisionAdapterSpaceError,
    VisionAdapterTypeError,
    decode_vision_response,
)

# The only source value accepted for offline synthetic geometric evidence.
_SYNTHETIC_FIXTURE_SOURCE = "synthetic_fixture"


@dataclass(frozen=True)
class GeometryEvidence:
    """Offline synthetic-fixture geometric evidence (NOT a production-trust proof).

    This is a strict, offline-only marker asserting that, for the response being
    normalized, the bounding boxes are expressed in original-image lower-left
    normalized coordinates and the pixels are already upright. It is provided
    exclusively by a synthetic fixture caller; real geometric evidence is a
    separate batch and is NOT invented here.
    """

    source: str  # must equal _SYNTHETIC_FIXTURE_SOURCE
    fixture_id: str  # non-empty (pure-whitespace rejected)
    asserts_orig: bool
    asserts_up: bool

    def establishes_original_and_upright(self) -> bool:
        # Strict conjunction with strict str typing: use ``type(x) is str`` (not
        # isinstance) so a non-str object whose ``__eq__`` returns True cannot
        # pass the source/fixture_id check, and a ``__eq__`` that raises cannot
        # leak an exception. str subclasses are also rejected (no overridden
        # strip/``__eq__`` behavior). Both bools must be the real ``True`` (integer
        # truthy such as 1 is rejected by ``is True``).
        return (
            type(self.source) is str
            and self.source == _SYNTHETIC_FIXTURE_SOURCE
            and type(self.fixture_id) is str
            and len(self.fixture_id.strip()) > 0
            and self.asserts_orig is True
            and self.asserts_up is True
        )


def normalize_vision_probe_response(
    raw: Mapping[str, object],
    page: OcrPageInput,
    *,
    evidence: GeometryEvidence | None = None,
) -> OcrResult:
    """Reshape a raw probe-shaped response into an :class:`OcrResult`.

    Rejections (all preserved, none washed into success):
      * ``evidence`` is not a :class:`GeometryEvidence` (duck-typed or subclass
        objects are rejected before any method call) -> ``VisionAdapterSpaceError``;
      * geometric premise not established -> ``VisionAdapterSpaceError``;
      * ``raw`` is not a mapping -> ``VisionAdapterTypeError``;
      * the R1 adapter rejects the passed-through schema/status/width/height/
        observations (e.g. probe ``status="FAIL"``, non-int schema, bad bbox).

    ``raw``'s ``schema`` / ``status`` / ``width`` / ``height`` / ``observations``
    are passed through verbatim; this function never coerces a non-list
    ``observations`` to ``[]`` and never hard-codes ``schema`` / ``status``. Only
    an explicit legal empty list yields a blank success.
    """
    # Strict type guard FIRST: never call any method on an object that is not
    # exactly GeometryEvidence (rejects duck-typed objects that merely expose
    # establishes_original_and_upright(), and any subclass of GeometryEvidence).
    if type(evidence) is not GeometryEvidence:
        raise VisionAdapterSpaceError(
            "bbox_space_unsupported",
            "vision adapter: ORIG/up not established by geometric evidence",
        )
    if not evidence.establishes_original_and_upright():
        raise VisionAdapterSpaceError(
            "bbox_space_unsupported",
            "vision adapter: ORIG/up not established by geometric evidence",
        )
    if not isinstance(raw, Mapping):
        raise VisionAdapterTypeError("type_error", "vision adapter: raw must be a mapping")

    normalized: dict[str, object] = {
        "schema": raw.get("schema"),
        "status": raw.get("status"),
        "page_no": page.page_no,
        "width": raw.get("width"),
        "height": raw.get("height"),
        "bbox_space": "ORIG",
        "orientation": "up",
        "observations": raw.get("observations"),
    }
    # Defers all schema/status/dimension/observation validation to the R1 adapter,
    # which rejects illegal input (reject-before-construction) and never returns a
    # partial result.
    return decode_vision_response(normalized, page)
