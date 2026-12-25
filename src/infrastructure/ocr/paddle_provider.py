"""Injectable, local PaddleOCR adapter. This module never resolves image_ref as a path."""

from __future__ import annotations

import io
from collections.abc import Iterable, Mapping, Sequence
from importlib import import_module
from typing import Protocol, cast, runtime_checkable

from src.domain.extraction.ports import OcrInputError, PageBytesOcrProvider
from src.domain.extraction.types import BBox, BBoxSpace, OcrPageInput, OcrResult, OcrToken


@runtime_checkable
class PaddleEngineProtocol(Protocol):
    def __call__(self, data: bytes) -> Iterable[object]: ...


class PaddleOcrProvider(PageBytesOcrProvider):
    name = "paddle"

    def __init__(self, *, engine: PaddleEngineProtocol, version: str = "paddle-local-v1") -> None:
        self._engine = engine
        self._version = version

    @property
    def version(self) -> str:
        return self._version

    def extract(self, page: OcrPageInput) -> OcrResult:
        raise OcrInputError("paddle provider requires validated in-memory page bytes")

    def extract_bytes(self, page: OcrPageInput, data: bytes) -> OcrResult:
        if not data:
            raise OcrInputError("paddle provider requires non-empty page bytes")
        detections = self._engine(data)
        tokens = tuple(_token(item) for item in detections)
        return OcrResult(page.page_no, tokens, self.name, self.version, BBoxSpace.ORIG)


def _get(item: object, key: str) -> object:
    return item[key] if isinstance(item, dict) else getattr(item, key)


def _token(item: object) -> OcrToken:
    text = _get(item, "text")
    confidence = _get(item, "confidence")
    raw_box = _get(item, "bbox")
    if (
        not isinstance(text, str)
        or not isinstance(confidence, (int, float))
        or not 0 <= confidence <= 1
    ):
        raise OcrInputError("paddle detection has invalid text or confidence")
    try:
        if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
            raise ValueError
        if all(isinstance(v, (int, float)) for v in raw_box):
            x, y, width, height = raw_box
        elif all(
            isinstance(point, (list, tuple))
            and len(point) == 2
            and all(isinstance(coord, (int, float)) for coord in point)
            for point in raw_box
        ):
            xs = [point[0] for point in raw_box]
            ys = [point[1] for point in raw_box]
            x, y = min(xs), min(ys)
            width, height = max(xs) - x, max(ys) - y
        else:
            raise ValueError
        bbox = BBox(float(x), float(y), float(width), float(height))
        if bbox.is_degenerate():
            raise ValueError
    except (TypeError, ValueError, IndexError, KeyError):
        raise OcrInputError("paddle detection has invalid bbox") from None
    return OcrToken(text=text, bbox=bbox, confidence=float(confidence))


def _poly_to_points(raw_poly: object) -> list[list[float]] | None:
    if hasattr(raw_poly, "tolist"):
        raw_poly = raw_poly.tolist()
    if not isinstance(raw_poly, Sequence) or isinstance(raw_poly, (str, bytes)):
        return None
    points: list[list[float]] = []
    for pt in raw_poly:
        if (
            not isinstance(pt, Sequence)
            or isinstance(pt, (str, bytes))
            or len(pt) != 2
            or not isinstance(pt[0], (int, float))
            or not isinstance(pt[1], (int, float))
        ):
            return None
        points.append([float(pt[0]), float(pt[1])])
    if len(points) != 4:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    if max(xs) <= min(xs) or max(ys) <= min(ys):
        return None
    return points


def _extract_attr_or_key(entry: object, key: str) -> object:
    if isinstance(entry, Mapping):
        return entry.get(key)
    if hasattr(entry, key):
        return getattr(entry, key)
    return None


def _normalize_paddle_output(raw: object) -> list[dict[str, object]]:
    """Normalize PaddleOCR 2.x (nested polygons/tuples) and 3.x (rec_texts/rec_polys) output."""
    if not isinstance(raw, Iterable) or isinstance(raw, (str, bytes)):
        return []
    items: list[dict[str, object]] = []
    for page_entry in raw:
        if page_entry is None:
            continue
        # PaddleOCR 3.x result dict / object format.
        rec_texts = _extract_attr_or_key(page_entry, "rec_texts")
        if isinstance(rec_texts, Sequence) and not isinstance(rec_texts, (str, bytes)):
            rec_scores = _extract_attr_or_key(page_entry, "rec_scores")
            rec_polys = _extract_attr_or_key(page_entry, "rec_polys")
            if rec_polys is None:
                rec_polys = _extract_attr_or_key(page_entry, "dt_polys")
            if not isinstance(rec_scores, Sequence) or not isinstance(rec_polys, Sequence):
                continue
            for text_val, score_val, poly_val in zip(
                rec_texts, rec_scores, rec_polys, strict=False
            ):
                if not isinstance(text_val, str) or not text_val.strip():
                    continue
                if isinstance(score_val, bool) or not isinstance(score_val, (int, float)):
                    continue
                conf = float(score_val)
                if not 0.0 <= conf <= 1.0:
                    continue
                points = _poly_to_points(poly_val)
                if points is None:
                    continue
                items.append({"text": text_val, "confidence": conf, "bbox": points})
            continue

        # PaddleOCR 2.x nested list format: [[poly, (text, score)], ...]
        if isinstance(page_entry, Sequence) and not isinstance(page_entry, (str, bytes)):
            for line in page_entry:
                if not isinstance(line, Sequence) or isinstance(line, (str, bytes)):
                    continue
                if len(line) != 2:
                    continue
                poly_raw, rec_raw = line
                if (
                    not isinstance(rec_raw, Sequence)
                    or isinstance(rec_raw, (str, bytes))
                    or len(rec_raw) != 2
                ):
                    continue
                text_val, score_val = rec_raw
                if not isinstance(text_val, str) or not text_val.strip():
                    continue
                if isinstance(score_val, bool) or not isinstance(score_val, (int, float)):
                    continue
                conf = float(score_val)
                if not 0.0 <= conf <= 1.0:
                    continue
                points = _poly_to_points(poly_raw)
                if points is None:
                    continue
                items.append({"text": text_val, "confidence": conf, "bbox": points})
    return items


class _PaddleRuntimeAdapter:
    """Decode in-memory image bytes and invoke PaddleOCR without touching image_ref."""

    def __init__(self, instance: object) -> None:
        self._instance = instance

    def __call__(self, data: bytes) -> list[dict[str, object]]:
        if not data:
            raise OcrInputError("paddle provider requires non-empty page bytes")
        try:
            pil_image = import_module("PIL.Image")
            numpy_mod = import_module("numpy")
        except ImportError:
            raise RuntimeError(
                "paddleocr image decoding requires optional dependencies pillow and numpy"
            ) from None
        with pil_image.open(io.BytesIO(data)) as img:
            rgb = img.convert("RGB")
            array = numpy_mod.asarray(rgb)
        if hasattr(self._instance, "predict"):
            raw = self._instance.predict(array)
        elif hasattr(self._instance, "ocr"):
            try:
                raw = self._instance.ocr(array, cls=True)
            except TypeError:
                raw = self._instance.ocr(array)
        else:
            raise RuntimeError("paddleocr instance exposes neither predict() nor ocr()")
        return _normalize_paddle_output(raw)


def load_default_paddle_engine() -> PaddleEngineProtocol:
    try:
        module = import_module("paddleocr")
    except ImportError:
        raise RuntimeError(
            "paddleocr optional dependency is not installed; install locally or inject "
            "a PaddleEngineProtocol"
        ) from None
    engine_type = getattr(module, "PaddleOCR", None)
    if engine_type is None:
        raise RuntimeError("paddleocr module does not expose PaddleOCR")
    try:
        instance = engine_type(use_textline_orientation=True, lang="ch")
    except (TypeError, ValueError):
        instance = engine_type(use_angle_cls=True, lang="ch")
    return cast(PaddleEngineProtocol, _PaddleRuntimeAdapter(instance))
