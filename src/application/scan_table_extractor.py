"""Pure structured-table extraction from OCR page tokens (zero I/O, zero enterprise names).

Given OCR ``FieldView`` items with ORIG-space bounding boxes, this module:
1. infers the upright clockwise rotation (0/90/180/270) from header anchors;
2. merges vertically stacked multi-line headers (e.g. ``振实密`` + ``度`` + ``(g/cm3)``);
3. clusters rows below the header band, skips unit/spec sub-header rows, and assigns
   tokens into canonical columns by x-center midpoint intervals;
4. falls back cleanly to key/value field extraction on non-tabular or synthetic pages.

All outputs are editable candidate rows requiring human confirmation before export.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from statistics import median
from typing import Any

from src.application.evidence_query_service import FieldView
from src.infrastructure.ocr.table_grid import DEFAULT_HEADER_ANCHORS, infer_upright_rotation

EXTENDED_HEADER_ANCHORS: tuple[str, ...] = DEFAULT_HEADER_ANCHORS + (
    "样品名称",
    "D10",
    "D50",
    "D90",
    "D100",
    "Dmax",
    "振实密度",
    "比表面积",
    "水分",
    "灰分",
    "固定碳",
    "挥发",
)

_PARENS_UNIT_RE = re.compile(
    r"[（(]\s*(?:um|µm|μm|mm|cm|g/cm[³3]|m[²2]/g|%|ppm|ppb|kg|mAh/g)\s*[)）]",
    re.I,
)
_NON_ALNUM_CJK_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_DECIMAL_TOKEN_RE = re.compile(
    r"^[<>≤≥~±]?\s*(-?\d+(?:\.\d+)?)\s*(?:%|ppm|ppb|um|µm|μm|g/cm[³3]|m[²2]/g)?$",
    re.I,
)
_EMBEDDED_DECIMAL_RE = re.compile(r"(-?\d+(?:\.\d+)?)")
_SPEC_ONLY_RE = re.compile(
    r"^(?:[<>≤≥＜＞]\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*[-~～—]\s*\d+(?:\.\d+)?)$"
)
_UNIT_TOKENS: frozenset[str] = frozenset(
    {
        "um",
        "µm",
        "μm",
        "mm",
        "g/cm3",
        "g/cm³",
        "m2/g",
        "m²/g",
        "%",
        "ppm",
        "ppb",
        "kg",
        "mah/g",
        "单位",
        "lsl",
        "usl",
        "下限",
        "上限",
        "内控",
    }
)
_DATE_RE = re.compile(r"^(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})$")
_SHORT_DATE_RE = re.compile(r"^(\d{1,2})[/\-.](\d{1,2})$")


@dataclass(frozen=True, slots=True)
class CanonicalFieldSpec:
    """Canonical business column definition shared by OCR extraction and Excel fill."""

    key: str
    label: str
    numeric: bool
    aliases: tuple[str, ...]


CANONICAL_FIELDS: tuple[CanonicalFieldSpec, ...] = (
    CanonicalFieldSpec("production_date", "生产日期", False, ("生产日期", "检测日期", "日期")),
    CanonicalFieldSpec("shift", "班组", False, ("班组", "班次")),
    CanonicalFieldSpec(
        "package_no",
        "包号/釜号",
        False,
        ("序号", "包号", "釜号", "样品名称", "样品号", "样本号"),
    ),
    CanonicalFieldSpec("batch_no", "批号", False, ("批号", "批次", "生产批号")),
    CanonicalFieldSpec("ship_batch_no", "发货批次", False, ("发货批次", "出货批次")),
    CanonicalFieldSpec("d00", "D00", True, ("D00", "D0", "d00", "d0")),
    CanonicalFieldSpec("d1", "D1", True, ("D1", "d1")),
    CanonicalFieldSpec("d10", "D10", True, ("D10", "d10")),
    CanonicalFieldSpec("d50", "D50", True, ("D50", "d50")),
    CanonicalFieldSpec("d90", "D90", True, ("D90", "d90")),
    CanonicalFieldSpec("d99", "D99", True, ("D99", "d99")),
    CanonicalFieldSpec("d100", "D100", True, ("D100", "Dmax", "DMAX", "d100", "dmax")),
    CanonicalFieldSpec("tap_density", "振实密度", True, ("振实密度", "振实", "TAP", "tap")),
    CanonicalFieldSpec("ssa", "比表面积", True, ("比表面积", "比表", "SSA", "ssa")),
    CanonicalFieldSpec("reported_ssa", "报告比表", True, ("报告比表", "报告比表面积")),
    CanonicalFieldSpec("magnetic", "磁性物", True, ("磁性物", "磁异物", "磁性物质")),
    CanonicalFieldSpec("fixed_carbon", "固定碳", True, ("固定碳", "碳量", "碳含量")),
    CanonicalFieldSpec("ash", "灰分", True, ("灰分", "灰份")),
    CanonicalFieldSpec("moisture", "水分", True, ("水分", "水份")),
    CanonicalFieldSpec("volatile", "挥发份", True, ("挥发份", "挥发分", "挥发")),
    CanonicalFieldSpec("capacity", "电量", True, ("电量", "克容量")),
    CanonicalFieldSpec("ice", "首效", True, ("首效", "首次效率")),
    CanonicalFieldSpec("graphitization", "石墨化度", True, ("石墨化度",)),
    CanonicalFieldSpec("ph", "PH值", True, ("PH值", "pH值", "PH", "pH", "ph")),
    CanonicalFieldSpec("fe", "Fe", True, ("Fe", "铁")),
    CanonicalFieldSpec("cr", "Cr", True, ("Cr", "铬")),
    CanonicalFieldSpec("ni", "Ni", True, ("Ni", "镍")),
    CanonicalFieldSpec("cu", "Cu", True, ("Cu", "铜")),
    CanonicalFieldSpec("zn", "Zn", True, ("Zn", "锌")),
    CanonicalFieldSpec("al", "Al", True, ("Al", "铝")),
    CanonicalFieldSpec("s", "S", True, ("S", "硫")),
    CanonicalFieldSpec("na", "Na", True, ("Na", "钠")),
    CanonicalFieldSpec("ca", "Ca", True, ("Ca", "钙")),
    CanonicalFieldSpec("si", "Si", True, ("Si", "硅")),
    CanonicalFieldSpec("ti", "Ti", True, ("Ti", "钛")),
    CanonicalFieldSpec("zr", "Zr", True, ("Zr", "锆")),
)

FIELD_BY_KEY: dict[str, CanonicalFieldSpec] = {spec.key: spec for spec in CANONICAL_FIELDS}
IDENTITY_KEYS: frozenset[str] = frozenset(
    {"production_date", "shift", "package_no", "batch_no", "ship_batch_no"}
)
MEASUREMENT_KEYS: frozenset[str] = frozenset(spec.key for spec in CANONICAL_FIELDS if spec.numeric)

# Normalize alias map (exact match after stripping units/punctuation/case).
# Ambiguous 1-char metal aliases like "s" require matching raw case or exact normalized token.
_EXACT_ALIAS_MAP: dict[str, str] = {}
for _spec in CANONICAL_FIELDS:
    for _alias in _spec.aliases:
        _norm = _NON_ALNUM_CJK_RE.sub("", _PARENS_UNIT_RE.sub("", _alias).lower())
        if _norm and _norm not in _EXACT_ALIAS_MAP:
            _EXACT_ALIAS_MAP[_norm] = _spec.key

# Ordered longest-first for substring fallback on noisy OCR headers (CJK >= 2 chars only).
_CJK_SUBSTRING_ALIASES: tuple[tuple[str, str], ...] = tuple(
    sorted(
        (
            (_NON_ALNUM_CJK_RE.sub("", alias.lower()), spec.key)
            for spec in CANONICAL_FIELDS
            for alias in spec.aliases
            if len(_NON_ALNUM_CJK_RE.sub("", alias.lower())) >= 2
            and any("\u4e00" <= ch <= "\u9fff" for ch in alias)
        ),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)


def normalize_header_text(text: str) -> str:
    """Strip whitespace, unit suffixes in parens, punctuation, and lower-case ASCII."""
    stripped = text.replace("\r", "").replace("\n", "").replace(" ", "").replace("\u3000", "")
    stripped = _PARENS_UNIT_RE.sub("", stripped)
    # Remove trailing bare unit markers like "g/cm3", "m2/g", "um", "ppm" when glued to header.
    stripped = re.sub(r"(?:g/cm[³3]|m[²2]/g|mah/g|µm|μm|um|ppm|ppb|kg)$", "", stripped, flags=re.I)
    return _NON_ALNUM_CJK_RE.sub("", stripped.lower())


def match_canonical_key(text: str) -> str | None:
    """Map an OCR or Excel header label to a canonical field key, or ``None``."""
    raw = text.strip()
    if not raw or len(raw) > 40:
        return None
    # Guard single-letter metal symbol "S" so lowercase words don't falsely match.
    if raw == "S":
        return "s"
    norm = normalize_header_text(raw)
    if not norm:
        return None
    # Guard "do"/"d0" OCR confusion ("D0" often OCR'd as "DO" in scans).
    if norm in {"d0", "do", "d00", "doo"}:
        return "d00"
    if norm in {"d10", "dio"}:
        return "d10"
    if norm in {"d50", "d5o"}:
        return "d50"
    if norm in {"d90", "d9o"}:
        return "d90"
    if norm in {"d100", "d1oo", "dmax"}:
        return "d100"
    exact = _EXACT_ALIAS_MAP.get(norm)
    if exact is not None:
        # Avoid false-positive "s" on arbitrary 1-char lowercase text.
        if exact == "s" and raw not in {"S", "硫"}:
            return None
        return exact
    # For longer noisy headers (e.g. "报告比表m2/g" or "振实密度g/cm3"), allow CJK alias match.
    for alias, key in _CJK_SUBSTRING_ALIASES:
        if alias in norm and len(norm) <= len(alias) + 4:
            # Never confuse "报告比表" with "比表".
            if key == "ssa" and "报告" in norm:
                return "reported_ssa"
            return key
    return None


@dataclass(frozen=True, slots=True)
class PageExtractionInput:
    page_no: int
    width: int
    height: int
    fields: Sequence[FieldView]


@dataclass(frozen=True, slots=True)
class ExtractedRowOut:
    row_id: str
    page_no: int
    source_row_index: int
    values: dict[str, str]
    confidence_avg: float
    low_confidence_fields: tuple[str, ...]
    raw_cells: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "row_id": self.row_id,
            "page_no": self.page_no,
            "source_row_index": self.source_row_index,
            "values": dict(self.values),
            "confidence_avg": round(self.confidence_avg, 4),
            "low_confidence_fields": list(self.low_confidence_fields),
            "raw_cells": dict(self.raw_cells),
        }


@dataclass(frozen=True, slots=True)
class ExtractedBatchTable:
    batch_id: str
    pages_scanned: int
    detected_rotations: dict[int, int]
    columns: list[dict[str, Any]]
    rows: list[ExtractedRowOut]
    warnings: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "pages_scanned": self.pages_scanned,
            "detected_rotations": {str(k): v for k, v in self.detected_rotations.items()},
            "columns": list(self.columns),
            "rows": [row.to_dict() for row in self.rows],
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class _RotToken:
    text: str
    confidence: float
    nx: float
    ny: float
    nw: float
    nh: float
    field_name: str | None

    @property
    def xc(self) -> float:
        return self.nx + self.nw * 0.5

    @property
    def yc(self) -> float:
        return self.ny + self.nh * 0.5

    @property
    def x2(self) -> float:
        return self.nx + self.nw

    @property
    def y2(self) -> float:
        return self.ny + self.nh


def _rotate_top_left(
    x: float, y: float, w: float, h: float, rotation_deg: int
) -> tuple[float, float, float, float]:
    if rotation_deg == 0:
        return (x, y, w, h)
    if rotation_deg == 90:
        return (1.0 - (y + h), x, h, w)
    if rotation_deg == 180:
        return (1.0 - (x + w), 1.0 - (y + h), w, h)
    return (y, 1.0 - (x + w), h, w)


def _to_rotated_tokens(page: PageExtractionInput) -> tuple[int, list[_RotToken]]:
    observations: list[dict[str, Any]] = []
    valid_fields: list[tuple[FieldView, tuple[float, float, float, float]]] = []
    w_img = float(max(page.width, 1))
    h_img = float(max(page.height, 1))
    for field in page.fields:
        text = field.raw_text.strip()
        if not text:
            continue
        bbox = field.bbox
        if bbox is None or not field.locatable:
            continue
        x = float(bbox["x"])
        y = float(bbox["y"])
        bw = float(bbox["width"])
        bh = float(bbox["height"])
        if bw <= 0 or bh <= 0:
            continue
        nx, ny, nw, nh = (x / w_img, y / h_img, bw / w_img, bh / h_img)
        observations.append({"text": text, "bbox": [nx, ny, nw, nh]})
        valid_fields.append((field, (nx, ny, nw, nh)))

    if not valid_fields:
        return 0, []

    rotation_deg = infer_upright_rotation(
        observations,
        width=max(page.width, 1),
        height=max(page.height, 1),
        anchors=EXTENDED_HEADER_ANCHORS,
    )
    tokens: list[_RotToken] = []
    for field, (nx, ny, nw, nh) in valid_fields:
        rx, ry, rw, rh = _rotate_top_left(nx, ny, nw, nh, rotation_deg)
        tokens.append(
            _RotToken(
                text=field.raw_text.strip(),
                confidence=float(field.confidence) if math.isfinite(field.confidence) else 0.0,
                nx=rx,
                ny=ry,
                nw=rw,
                nh=rh,
                field_name=field.field_name,
            )
        )
    return rotation_deg, tokens


def _cluster_by_y(tokens: Sequence[_RotToken], tolerance: float) -> list[list[_RotToken]]:
    ordered = sorted(tokens, key=lambda t: (t.yc, t.xc))
    bands: list[list[_RotToken]] = []
    band_centers: list[float] = []
    for tok in ordered:
        if bands and abs(tok.yc - band_centers[-1]) <= tolerance:
            bands[-1].append(tok)
            band_centers[-1] = sum(t.yc for t in bands[-1]) / len(bands[-1])
        else:
            bands.append([tok])
            band_centers.append(tok.yc)
    for band in bands:
        band.sort(key=lambda t: t.xc)
    return bands


def _x_overlap_ratio(a: _RotToken, b: _RotToken) -> float:
    inter = min(a.x2, b.x2) - max(a.nx, b.nx)
    if inter <= 0:
        return 0.0
    denom = min(a.nw, b.nw)
    return inter / denom if denom > 0 else 0.0


def _clean_numeric_value(raw: str) -> str | None:
    text = raw.strip().replace("，", ",").replace(" ", "")
    if not text:
        return None
    # Strip trailing % or unit markers; reject pure spec ranges like "12.5-15.5".
    if _SPEC_ONLY_RE.match(text):
        return None
    m = _DECIMAL_TOKEN_RE.match(text)
    if m:
        candidate = m.group(1)
    else:
        # Handle OCR gluing two tokens or stray characters when there's one clean decimal.
        matches = _EMBEDDED_DECIMAL_RE.findall(text)
        if len(matches) != 1:
            return None
        candidate = matches[0]
    try:
        dec = Decimal(candidate)
    except InvalidOperation:
        return None
    if not dec.is_finite():
        return None
    return candidate


def _is_unit_or_spec_row(row_tokens: Sequence[_RotToken], mapped: Mapping[str, str]) -> bool:
    if not row_tokens:
        return True
    non_empty = [t.text.strip() for t in row_tokens if t.text.strip()]
    if not non_empty:
        return True
    spec_or_unit_hits = 0
    for txt in non_empty:
        low = txt.lower().replace(" ", "").replace("（", "(").replace("）", ")")
        stripped = low.strip("()")
        if stripped in _UNIT_TOKENS or _SPEC_ONLY_RE.match(low):
            spec_or_unit_hits += 1
    if spec_or_unit_hits >= max(2, len(non_empty) // 2 + (1 if len(non_empty) % 2 else 0)):
        return True
    # Also skip rows whose mapped values contain only spec ranges (no clean date/batch/numbers).
    return bool(
        mapped
        and all(
            _SPEC_ONLY_RE.match(v.replace(" ", "")) or v.lower() in _UNIT_TOKENS
            for v in mapped.values()
        )
    )


def _find_header_columns(
    bands: Sequence[list[_RotToken]], median_h: float
) -> tuple[int, float, list[tuple[str, float, float]], set[int]]:
    """Return ``(header_band_idx, header_bottom_y, cols, consumed_token_ids)``.

    Allows merging vertically adjacent header tokens (within the next 1-2 bands) whose
    horizontal projections overlap, handling split headers like ``振实密`` + ``度``.
    """
    best_idx = -1
    best_bottom = 0.0
    best_cols: list[tuple[str, float, float]] = []
    best_consumed: set[int] = set()

    upper_limit = min(len(bands), max(12, len(bands) // 2))
    for i in range(upper_limit):
        band = bands[i]
        matched: dict[str, tuple[float, float]] = {}
        skip_barriers: list[tuple[float, float]] = []
        consumed: set[int] = {id(tok) for tok in band}
        bottom_y = max(t.y2 for t in band)
        for tok in band:
            # Handle headers merged horizontally with a non-canonical neighbor
            # (e.g. "釜号 原料名称" -> keep left portion as package_no, right as barrier).
            # Never split a canonical header followed by its unit suffix like "D0 (um)".
            if " " in tok.text.strip():
                parts = tok.text.strip().split()
                first_key = match_canonical_key(parts[0])
                second_part = parts[1] if len(parts) >= 2 else ""
                second_key = match_canonical_key(second_part) if second_part else None
                second_has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in second_part)
                if (
                    first_key is not None
                    and second_key is None
                    and second_has_cjk
                    and first_key not in matched
                ):
                    left_w = tok.nw * (len(parts[0]) / max(len(tok.text.strip()), 1))
                    right_w = tok.nw - left_w
                    matched[first_key] = (tok.nx + left_w * 0.5, left_w)
                    skip_barriers.append((tok.nx + left_w + right_w * 0.5, right_w))
                    continue

            key = match_canonical_key(tok.text)
            if key is not None and key not in matched:
                matched[key] = (tok.xc, tok.nw)
                # Also absorb an immediately stacked header continuation/unit fragment
                # (e.g. "度(g/cm3)" under "振实密" or "积(m2/g)" under "比表面").
                ext_bottom = tok.y2
                for j in range(i + 1, min(i + 3, len(bands))):
                    cont = next(
                        (
                            cand
                            for cand in bands[j]
                            if id(cand) not in consumed
                            and _x_overlap_ratio(tok, cand) >= 0.35
                            and 0.0 <= cand.ny - ext_bottom <= median_h * 1.5
                            and _clean_numeric_value(cand.text) != cand.text.strip()
                            and not _SPEC_ONLY_RE.match(cand.text.strip())
                            and (
                                "(" in cand.text
                                or "（" in cand.text
                                or any(
                                    u in cand.text.lower()
                                    for u in ("g/cm", "m2/g", "m²/g", "um", "%", "ppm")
                                )
                                or match_canonical_key(tok.text + cand.text) == key
                            )
                        ),
                        None,
                    )
                    if cont is not None:
                        consumed.add(id(cont))
                        ext_bottom = max(ext_bottom, cont.y2)
                        bottom_y = max(bottom_y, ext_bottom)
                continue
            # Try merging vertically stacked tokens below with x overlap.
            merged_text = tok.text
            merged_bottom = tok.y2
            merged_ids: list[int] = []
            merged_found = False
            for j in range(i + 1, min(i + 3, len(bands))):
                partner = next(
                    (
                        cand
                        for cand in bands[j]
                        if _x_overlap_ratio(tok, cand) >= 0.35
                        and 0.0 <= cand.ny - merged_bottom <= median_h * 2.5
                    ),
                    None,
                )
                if partner is None:
                    break
                merged_text += partner.text
                merged_bottom = max(merged_bottom, partner.y2)
                merged_ids.append(id(partner))
                mkey = match_canonical_key(merged_text)
                if mkey is not None and mkey not in matched:
                    matched[mkey] = (tok.xc, max(tok.nw, partner.nw))
                    bottom_y = max(bottom_y, merged_bottom)
                    consumed.update(merged_ids)
                    merged_found = True
                    break
            if not merged_found and not _SPEC_ONLY_RE.match(tok.text.strip()):
                skip_barriers.append((tok.xc, tok.nw))

        # Also pull in vertically centered single-line canonical headers from adjacent
        # header band i+1 whose x position does not collide with an already-matched column
        # (e.g. merged 2-row headers where "DO (um)", "Dmax", "灰分" sit slightly lower).
        if len(matched) >= 3 and i + 1 < len(bands):
            next_band = bands[i + 1]
            for cand in next_band:
                if id(cand) in consumed:
                    continue
                if cand.ny - bottom_y > median_h * 1.2:
                    continue
                ckey = match_canonical_key(cand.text)
                if ckey is not None and ckey not in matched:
                    collides = any(
                        abs(cand.xc - mxc) < max(cand.nw, mw) * 0.6 for mxc, mw in matched.values()
                    )
                    if not collides:
                        matched[ckey] = (cand.xc, cand.nw)
                        consumed.add(id(cand))
                        bottom_y = max(bottom_y, cand.y2)

        best_real = sum(1 for key, _xc, _w in best_cols if key != "__skip__")
        if len(matched) > best_real:
            best_idx = i
            best_bottom = bottom_y
            best_consumed = consumed
            combined = [(key, xc, w) for key, (xc, w) in matched.items()]
            combined.extend(("__skip__", xc, w) for xc, w in skip_barriers)
            best_cols = sorted(combined, key=lambda item: item[1])

    real_count = sum(1 for key, _xc, _w in best_cols if key != "__skip__")
    if real_count < 2:
        return -1, 0.0, [], set()
    return best_idx, best_bottom, best_cols, best_consumed


def _column_intervals(
    columns: Sequence[tuple[str, float, float]],
) -> list[tuple[str, float, float]]:
    intervals: list[tuple[str, float, float]] = []
    count = len(columns)
    for idx, (key, xc, width) in enumerate(columns):
        if idx == 0:
            left = max(0.0, xc - max(width, (columns[1][1] - xc) * 0.5))
        else:
            left = (columns[idx - 1][1] + xc) * 0.5
        if idx == count - 1:
            right = min(1.0, xc + max(width, (xc - columns[idx - 1][1]) * 0.5))
        else:
            right = (xc + columns[idx + 1][1]) * 0.5
        intervals.append((key, left, right))
    return intervals


def _fallback_key_value_row(page: PageExtractionInput) -> ExtractedRowOut | None:
    values: dict[str, str] = {}
    raw_cells: dict[str, str] = {}
    confs: list[float] = []
    low_conf: list[str] = []

    for field in page.fields:
        raw = field.raw_text.strip()
        key: str | None = None
        val_text = ""
        if field.field_name:
            key = match_canonical_key(field.field_name)
            if key is not None:
                val_text = (field.normalized_value or raw).strip()
        if key is None and (":" in raw or "：" in raw):
            sep = "：" if "：" in raw else ":"
            lhs, rhs = raw.split(sep, 1)
            key = match_canonical_key(lhs.strip())
            if key is not None:
                val_text = rhs.strip()
        if key is None or not val_text or key in values:
            continue
        spec = FIELD_BY_KEY[key]
        if spec.numeric:
            cleaned = _clean_numeric_value(val_text)
            if cleaned is None:
                continue
            values[key] = cleaned
        else:
            values[key] = val_text
        raw_cells[key] = raw
        conf = float(field.confidence) if math.isfinite(field.confidence) else 0.0
        confs.append(conf)
        if conf < 0.75:
            low_conf.append(key)

    if not values:
        return None
    return ExtractedRowOut(
        row_id=f"p{page.page_no}-r1",
        page_no=page.page_no,
        source_row_index=1,
        values=values,
        confidence_avg=sum(confs) / len(confs) if confs else 0.0,
        low_confidence_fields=tuple(sorted(set(low_conf))),
        raw_cells=raw_cells,
    )


def _normalize_date_text(raw: str) -> str:
    text = raw.strip()
    m = _DATE_RE.match(text)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1990 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31:
            return f"{year:04d}-{month:02d}-{day:02d}"
    ms = _SHORT_DATE_RE.match(text)
    if ms:
        month, day = int(ms.group(1)), int(ms.group(2))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return f"{month:02d}/{day:02d}"
    return text


def extract_batch_rows(batch_id: str, pages: Sequence[PageExtractionInput]) -> ExtractedBatchTable:
    """Extract editable candidate rows from all OCR pages in a batch."""
    detected_rotations: dict[int, int] = {}
    all_rows: list[ExtractedRowOut] = []
    warnings: list[str] = []
    seen_keys: list[str] = []

    for page in pages:
        rotation_deg, tokens = _to_rotated_tokens(page)
        detected_rotations[page.page_no] = rotation_deg
        if not tokens:
            warnings.append(f"第 {page.page_no} 页未检测到带坐标的 OCR 文本。")
            continue

        heights = [t.nh for t in tokens if t.nh > 0]
        median_h = float(median(heights)) if heights else 0.015
        row_tol = max(0.004, min(0.025, median_h * 0.65))
        bands = _cluster_by_y(tokens, row_tol)

        header_idx, header_bottom, header_cols, header_ids = _find_header_columns(bands, median_h)
        if header_idx < 0:
            fallback = _fallback_key_value_row(page)
            if fallback is not None:
                all_rows.append(fallback)
                for key in fallback.values:
                    if key not in seen_keys:
                        seen_keys.append(key)
                warnings.append(f"第 {page.page_no} 页未检测到完整表头，已按键值对回退提取 1 行。")
            else:
                warnings.append(f"第 {page.page_no} 页未检测到可匹配的表头列，请在页面手动补录行。")
            continue

        for key, _xc, _w in header_cols:
            if key != "__skip__" and key not in seen_keys:
                seen_keys.append(key)

        intervals = _column_intervals(header_cols)
        data_tokens = [
            t for t in tokens if id(t) not in header_ids and t.ny >= header_bottom - median_h * 0.25
        ]
        data_bands = _cluster_by_y(data_tokens, row_tol)

        row_counter = 0
        for row_tokens in data_bands:
            cell_buckets: dict[str, list[_RotToken]] = {}
            for tok in row_tokens:
                xc = tok.xc
                for key, left, right in intervals:
                    if left <= xc <= right:
                        if key != "__skip__":
                            cell_buckets.setdefault(key, []).append(tok)
                        break

            raw_cells: dict[str, str] = {}
            values: dict[str, str] = {}
            confs: list[float] = []
            low_conf: list[str] = []

            for key, bucket in cell_buckets.items():
                bucket_sorted = sorted(bucket, key=lambda t: t.xc)
                raw_text = " ".join(t.text for t in bucket_sorted).strip()
                if not raw_text:
                    continue
                raw_cells[key] = raw_text
                spec = FIELD_BY_KEY[key]
                avg_conf = sum(t.confidence for t in bucket_sorted) / len(bucket_sorted)
                if spec.numeric:
                    cleaned = _clean_numeric_value(raw_text)
                    if cleaned is None:
                        continue
                    values[key] = cleaned
                elif key == "production_date":
                    values[key] = _normalize_date_text(raw_text)
                else:
                    values[key] = raw_text
                confs.append(avg_conf)
                if avg_conf < 0.75:
                    low_conf.append(key)

            if _is_unit_or_spec_row(row_tokens, values):
                continue

            has_measurement = any(k in MEASUREMENT_KEYS for k in values)
            if len(values) < 2 and not has_measurement:
                continue

            row_counter += 1
            all_rows.append(
                ExtractedRowOut(
                    row_id=f"p{page.page_no}-r{row_counter}",
                    page_no=page.page_no,
                    source_row_index=row_counter,
                    values=values,
                    confidence_avg=sum(confs) / len(confs) if confs else 0.0,
                    low_confidence_fields=tuple(sorted(set(low_conf))),
                    raw_cells=raw_cells,
                )
            )
            if low_conf:
                joined = ", ".join(low_conf)
                warnings.append(
                    f"第 {page.page_no} 页第 {row_counter} 行存在低置信度识别项：{joined}，请核对。"
                )

    ordered_keys = [spec.key for spec in CANONICAL_FIELDS if spec.key in seen_keys]
    columns = [
        {
            "key": key,
            "label": FIELD_BY_KEY[key].label,
            "numeric": FIELD_BY_KEY[key].numeric,
        }
        for key in ordered_keys
    ]

    return ExtractedBatchTable(
        batch_id=batch_id,
        pages_scanned=len(pages),
        detected_rotations=detected_rotations,
        columns=columns,
        rows=all_rows,
        warnings=warnings[:30],
    )
