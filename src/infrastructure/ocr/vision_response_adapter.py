"""Offline adapter: normalize a synthetic Vision response (schema 1) into OcrResult.

Pure logic only (no IO, no configuration, no clock). It converts a *synthetic, already
normalized* response payload — produced by an injected transport — into the domain's
OcrResult. The transport is injected; this adapter does NOT launch Vision, read files,
open a network connection, or call the synthetic OCR provider, and it never falls back
to a default result.

The response schema (schema=1) is fixed and self-describing::

    {
      "schema": 1,
      "status": "PASS",
      "page_no": <positive int>,
      "width": <positive int, == page.width>,
      "height": <positive int, == page.height>,
      "bbox_space": "ORIG",
      "orientation": "up",
      "observations": [
        {"raw_text": <str>, "confidence": <float in [0,1]>,
         "bbox": [minX, minY, width, height] in ORIG lower-left normalized [0,1]},
        ...
      ]
    }

Only ORIG / orientation=up is accepted; PROC or any other space is rejected rather than
guessed. Boxes are converted from lower-left normalized to ORIG top-left pixels::

    x_px = minX * W
    y_px = (1 - minY - height) * H      # non-symmetric flip, exact, no rounding
    w_px = width * W
    h_px = height * H
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

from src.domain.extraction.types import (
    BBox,
    BBoxSpace,
    OcrPageInput,
    OcrResult,
    OcrToken,
)


@runtime_checkable
class OcrTransport(Protocol):
    """Injected transport: yields a synthetic, already-normalized response mapping."""

    def extract(self, page: OcrPageInput) -> Mapping[str, object]: ...


# --- fixed adapter metadata (NOT a model version; only the response-format version) ---
PROVIDER_NAME = "apple-vision-offline"
PROVIDER_VERSION = "1.0.0-response-adapter"

# --- fixed, non-negotiable validation constants ---
ADAPTER_SCHEMA = 1
ADAPTER_STATUS_OK = "PASS"
MAX_PAGE_DIM = 20000
MAX_TOTAL_PIXELS = 20_000_000
MAX_OBSERVATIONS = 10_000
MAX_TEXT_LEN = 4096
MAX_TOTAL_TEXT = 1_000_000
BBOX_LEN = 4


class VisionAdapterError(Exception):
    """Base adapter error with a stable ``reason`` code.

    The message is deliberately desensitized: it never embeds the raw observation
    text, the page ``image_ref``, or the whole payload — only the structural fact.
    """

    reason: str = "vision_adapter_error"

    def __init__(self, reason: str, message: str, cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        # chain the original exception without copying its content into args
        if cause is not None:
            self.__cause__ = cause


class VisionAdapterTypeError(VisionAdapterError):
    reason = "type_error"


class VisionAdapterSchemaError(VisionAdapterError):
    reason = "schema_invalid"


class VisionAdapterStatusError(VisionAdapterError):
    reason = "status_not_pass"


class VisionAdapterDimensionError(VisionAdapterError):
    reason = "dimension_mismatch"


class VisionAdapterSpaceError(VisionAdapterError):
    reason = "bbox_space_unsupported"


class VisionAdapterLengthError(VisionAdapterError):
    reason = "length_exceeded"


class VisionAdapterBoundaryError(VisionAdapterError):
    reason = "bbox_off_page"


class VisionAdapterValueError(VisionAdapterError):
    reason = "value_invalid"


class VisionAdapterTransportError(VisionAdapterError):
    reason = "transport_failure"


def _is_bool(value: Any) -> bool:
    return isinstance(value, bool)


def _require_int(value: Any, field: str) -> int:
    if _is_bool(value) or not isinstance(value, int):
        raise VisionAdapterTypeError(
            "type_error",
            f"vision adapter: field {field} must be an int (got {type(value).__name__})",
        )
    return value


def _require_number(value: Any, field: str) -> float:
    if _is_bool(value) or not isinstance(value, (int, float)):
        raise VisionAdapterTypeError(
            "type_error",
            f"vision adapter: field {field} must be a number (got {type(value).__name__})",
        )
    try:
        fv = float(value)
    except OverflowError:
        raise VisionAdapterValueError(
            "value_invalid", f"vision adapter: field {field} magnitude overflow (non-finite/absurd)"
        ) from None
    if not math.isfinite(fv):
        raise VisionAdapterValueError(
            "value_invalid", f"vision adapter: field {field} must be finite (got non-finite)"
        )
    return fv


def _validate_page(page: OcrPageInput) -> None:
    """Strictly validate the caller-supplied page before any transport call / decode.

    Rejects bool (an ``int`` subclass) and ``float`` for the integer fields, requires
    positive values, and enforces the same fixed upper bounds as the response
    dimensions. Runs *before* the transport is contacted so an illegal page is never
    sent outward, and again at the start of ``decode_vision_response``.
    """
    for name, val in (
        ("page_no", page.page_no),
        ("width", page.width),
        ("height", page.height),
    ):
        if _is_bool(val) or not isinstance(val, int):
            raise VisionAdapterDimensionError(
                "dimension_mismatch",
                f"vision adapter: page.{name} must be a positive int (got {type(val).__name__})",
            )
        if val <= 0:
            raise VisionAdapterDimensionError(
                "dimension_mismatch", f"vision adapter: page.{name} must be > 0"
            )
    if page.width > MAX_PAGE_DIM or page.height > MAX_PAGE_DIM:
        raise VisionAdapterDimensionError(
            "dimension_mismatch", "vision adapter: page dimensions exceed limit"
        )
    if page.width * page.height > MAX_TOTAL_PIXELS:
        raise VisionAdapterDimensionError(
            "dimension_mismatch", "vision adapter: page total pixels exceed limit"
        )


def decode_vision_response(payload: Mapping[str, object], page: OcrPageInput) -> OcrResult:
    """Convert a normalized synthetic Vision response into an OcrResult.

    The caller-supplied ``page`` is validated first (strict int fields, positive,
    within fixed bounds). Any validation failure raises a specific
    :class:`VisionAdapterError` and NEVER returns a partial result. ``raw_text`` is
    passed through verbatim (no glyph correction, no numeric parsing, no field
    generation). ``bbox_space`` must be ORIG with ``orientation='up'``; other spaces
    are rejected, not guessed. Observations are fully validated before any
    ``OcrToken``/``BBox``/``OcrResult`` is constructed (reject-before-construction).
    """
    if not isinstance(payload, Mapping):
        raise VisionAdapterTypeError("type_error", "vision adapter: payload must be a mapping")

    _validate_page(page)

    # --- top-level scalar validation (reject before traversal / construction) ---
    schema = payload.get("schema")
    if _is_bool(schema) or not isinstance(schema, int) or schema != ADAPTER_SCHEMA:
        raise VisionAdapterSchemaError(
            "schema_invalid", f"vision adapter: schema must be int {ADAPTER_SCHEMA}"
        )

    status = payload.get("status")
    if not isinstance(status, str) or status != ADAPTER_STATUS_OK:
        raise VisionAdapterStatusError(
            "status_not_pass", "vision adapter: status must be str 'PASS'"
        )

    page_no = _require_int(payload.get("page_no"), "page_no")
    if page_no <= 0:
        raise VisionAdapterDimensionError(
            "dimension_mismatch", "vision adapter: page_no must be > 0"
        )

    width = _require_int(payload.get("width"), "width")
    height = _require_int(payload.get("height"), "height")
    if width <= 0 or height <= 0:
        raise VisionAdapterDimensionError(
            "dimension_mismatch", "vision adapter: width/height must be > 0"
        )
    if width > MAX_PAGE_DIM or height > MAX_PAGE_DIM:
        raise VisionAdapterDimensionError(
            "dimension_mismatch", "vision adapter: page dimensions exceed limit"
        )
    if width * height > MAX_TOTAL_PIXELS:
        raise VisionAdapterDimensionError(
            "dimension_mismatch", "vision adapter: total pixels exceed limit"
        )
    if width != page.width or height != page.height:
        raise VisionAdapterDimensionError(
            "dimension_mismatch",
            "vision adapter: response width/height must equal page width/height",
        )
    if page_no != page.page_no:
        raise VisionAdapterDimensionError(
            "dimension_mismatch", "vision adapter: response page_no must equal page.page_no"
        )

    bbox_space = payload.get("bbox_space")
    if not isinstance(bbox_space, str) or bbox_space != BBoxSpace.ORIG.value:
        raise VisionAdapterSpaceError(
            "bbox_space_unsupported",
            "vision adapter: bbox_space must be 'ORIG' (PROC/unknown rejected)",
        )
    orientation = payload.get("orientation")
    if not isinstance(orientation, str) or orientation != "up":
        raise VisionAdapterSpaceError(
            "bbox_space_unsupported",
            "vision adapter: orientation must be 'up' (already-oriented original)",
        )

    observations = payload.get("observations")
    if not isinstance(observations, list):
        raise VisionAdapterTypeError("type_error", "vision adapter: observations must be a list")
    if len(observations) > MAX_OBSERVATIONS:
        raise VisionAdapterLengthError("length_exceeded", "vision adapter: too many observations")

    W = float(width)
    H = float(height)
    # Validate every observation first; only build domain objects after the whole
    # batch is proven legal (never return a partially built result).
    collected: list[tuple[str, float, tuple[float, float, float, float]]] = []
    total_text = 0

    for idx, obs in enumerate(observations):
        if not isinstance(obs, Mapping):
            raise VisionAdapterTypeError(
                "type_error", f"vision adapter: observation[{idx}] must be a mapping"
            )

        raw_text = obs.get("raw_text")
        if not isinstance(raw_text, str):
            raise VisionAdapterTypeError(
                "type_error", f"vision adapter: observation[{idx}].raw_text must be str"
            )
        if len(raw_text) > MAX_TEXT_LEN:
            raise VisionAdapterLengthError(
                "length_exceeded", f"vision adapter: observation[{idx}].raw_text too long"
            )
        total_text += len(raw_text)
        if total_text > MAX_TOTAL_TEXT:
            raise VisionAdapterLengthError(
                "length_exceeded", "vision adapter: total text length exceeded"
            )

        confidence = _require_number(obs.get("confidence"), f"observation[{idx}].confidence")
        if not (0.0 <= confidence <= 1.0):
            raise VisionAdapterValueError(
                "value_invalid", f"vision adapter: observation[{idx}].confidence out of [0,1]"
            )

        bbox = obs.get("bbox")
        if not isinstance(bbox, list) or len(bbox) != BBOX_LEN:
            raise VisionAdapterTypeError(
                "type_error", f"vision adapter: observation[{idx}].bbox must be a 4-element list"
            )
        nums: list[float] = []
        for bi, bv in enumerate(bbox):
            nums.append(_require_number(bv, f"observation[{idx}].bbox[{bi}]"))
        min_x, min_y, bw, bh = nums
        if bw <= 0 or bh <= 0:
            raise VisionAdapterValueError(
                "value_invalid", f"vision adapter: observation[{idx}].bbox must have positive w/h"
            )
        if min_x < 0 or min_y < 0 or (min_x + bw) > 1.0 or (min_y + bh) > 1.0:
            raise VisionAdapterBoundaryError(
                "bbox_off_page", f"vision adapter: observation[{idx}].bbox out of [0,1]"
            )
        collected.append((raw_text, confidence, (min_x, min_y, bw, bh)))

    # All observations legal -> construct domain objects now.
    tokens: list[OcrToken] = []
    for text, confidence, (min_x, min_y, bw, bh) in collected:
        # lower-left normalized -> ORIG top-left pixels, exact, no rounding
        x_px = min_x * W
        y_px = (1.0 - min_y - bh) * H
        w_px = bw * W
        h_px = bh * H
        tokens.append(
            OcrToken(
                text=text, bbox=BBox(x=x_px, y=y_px, width=w_px, height=h_px), confidence=confidence
            )
        )

    return OcrResult(
        page_no=page.page_no,
        tokens=tuple(tokens),
        provider=PROVIDER_NAME,
        provider_version=PROVIDER_VERSION,
        bbox_space=BBoxSpace.ORIG,
        transform_ref=None,
    )


class VisionResponseAdapter:
    """Thin OcrProvider over an injected transport that yields a synthetic response.

    The transport is provided by the infrastructure layer; this adapter performs no IO,
    never calls the synthetic OCR provider, and never falls back to a default result.
    """

    def __init__(self, transport: OcrTransport) -> None:
        self._transport = transport

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    @property
    def version(self) -> str:
        return PROVIDER_VERSION

    def extract(self, page: OcrPageInput) -> OcrResult:
        _validate_page(page)
        try:
            payload = self._transport.extract(page)
        except VisionAdapterError:
            raise
        except Exception as exc:  # desensitized chain; message excludes raw/payload
            raise VisionAdapterTransportError(
                "transport_failure", "vision adapter: transport.extract raised", cause=exc
            ) from exc
        return decode_vision_response(payload, page)
