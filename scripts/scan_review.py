"""Local, read-only OCR evidence viewer. No extraction, approval or WPS calls.

Input: pre-oriented upright-N.png and probe ocr-N.json files in a private folder.
The caller must establish page orientation before running this diagnostic tool.
Every observation remains unverified, including high-confidence observations.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import math
import os
import struct
import zlib
from pathlib import Path

from src.domain.extraction.types import BBox
from src.infrastructure.ocr.cell_assignment import Cell, assign_cells


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("invalid observation number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError("invalid observation number") from None
    if not math.isfinite(number):
        raise ValueError("invalid observation number")
    return number


def _calibration_cells(
    calibration: object, *, page: int, width: int, height: int, image_sha256: str
) -> tuple[Cell, ...]:
    if not isinstance(calibration, dict) or set(calibration) != {
        "schema",
        "page",
        "width",
        "height",
        "image_sha256",
        "cells",
    }:
        raise ValueError("invalid calibration")
    for key, expected in (("schema", 1), ("page", page), ("width", width), ("height", height)):
        if type(calibration[key]) is not int or calibration[key] != expected:
            raise ValueError("calibration page or dimensions mismatch")
    if calibration["image_sha256"] != image_sha256:
        raise ValueError("calibration image mismatch")
    raw_cells = calibration["cells"]
    if not isinstance(raw_cells, list) or not 1 <= len(raw_cells) <= 1000:
        raise ValueError("invalid calibration cells")
    cells = []
    for item in raw_cells:
        if not isinstance(item, dict) or set(item) != {"cell_id", "bbox"}:
            raise ValueError("invalid calibration cell")
        cell_id, bbox = item["cell_id"], item["bbox"]
        if not isinstance(cell_id, str) or not 1 <= len(cell_id) <= 100:
            raise ValueError("invalid calibration cell id")
        if not isinstance(bbox, list) or len(bbox) != 4:
            raise ValueError("invalid calibration bbox")
        x, y, w, h = [_number(v) for v in bbox]
        cells.append(Cell(cell_id, BBox(x, y, w, h)))
    # Validate all cells even when no observations exist.
    assign_cells(tuple(cells), (), width=width, height=height)
    return tuple(cells)


def render_page(image: bytes, payload: object, page: int, *, calibration: object = None) -> str:
    """Preserve source coordinates; only the SVG viewport clips the display."""
    if type(page) is not int or page < 1:
        raise ValueError("invalid page")
    if (
        len(image) < 33
        or image[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        or zlib.crc32(image[12:29]) & 0xFFFFFFFF != struct.unpack(">I", image[29:33])[0]
    ):
        raise ValueError("invalid PNG header")
    width, height = struct.unpack(">II", image[16:24])
    if not (0 < width * height <= 20_000_000):
        raise ValueError("invalid PNG dimensions")
    if not isinstance(payload, dict) or type(payload.get("schema")) is not int:
        raise ValueError("invalid probe response")
    if payload["schema"] != 1:
        raise ValueError("unsupported probe schema")
    for key, expected in (("width", width), ("height", height)):
        if type(payload.get(key)) is not int or payload[key] != expected:
            raise ValueError("probe/image dimension mismatch")
    boundary_failure = (
        payload.get("status") == "FAIL" and payload.get("code") == "OBSERVATION_OUT_OF_BOUNDS"
    )
    if payload.get("status") != "PASS" and not boundary_failure:
        raise ValueError("probe failure has no reviewable observations")
    observations = payload.get("observations")
    if not isinstance(observations, list) or len(observations) > 10000:
        raise ValueError("invalid observations")
    cells: tuple[Cell, ...] | None = None
    if calibration is not None:
        cells = _calibration_cells(
            calibration,
            page=page,
            width=width,
            height=height,
            image_sha256=hashlib.sha256(image).hexdigest(),
        )
    assignments = None
    if cells is not None:
        pixel_boxes = []
        for item in observations:
            if not isinstance(item, dict):
                raise ValueError("invalid observation")
            bbox = item.get("bbox")
            if not isinstance(bbox, list) or len(bbox) != 4:
                raise ValueError("invalid observation geometry")
            x, y, w, h = [_number(v) for v in bbox]
            pixel_boxes.append(BBox(x * width, (1 - y - h) * height, w * width, h * height))
        assignments = assign_cells(cells, tuple(pixel_boxes), width=width, height=height)
    boxes: list[str] = []
    cell_boxes: list[str] = []
    if cells is not None:
        for cell in cells:
            box = cell.bbox
            cell_boxes.append(
                f'<rect x="{box.x}" y="{box.y}" width="{box.width}" height="{box.height}" '
                f'fill="none" stroke="#067647" stroke-width="2" stroke-dasharray="8 4">'
                f"<title>标定单元格：{html.escape(cell.cell_id)}</title></rect>"
            )
    rows: list[str] = []
    outside: list[int] = []
    for i, item in enumerate(observations):
        if not isinstance(item, dict) or not isinstance(item.get("raw_text"), str):
            raise ValueError("invalid observation")
        text = item["raw_text"]
        if len(text) > 10000:
            raise ValueError("observation text too long")
        confidence = _number(item.get("confidence"))
        bbox = item.get("bbox")
        if not isinstance(bbox, list) or len(bbox) != 4 or not 0 <= confidence <= 1:
            raise ValueError("invalid observation geometry or confidence")
        x, y, w, h = [_number(v) for v in bbox]
        if w <= 0 or h <= 0 or not all(math.isfinite(v) for v in (x + w, y + h)):
            raise ValueError("invalid observation dimensions")
        off_page = x < 0 or y < 0 or x + w > 1 or y + h > 1
        if off_page:
            outside.append(i)
        label = "越界，待核对" if off_page else "待核对"
        if confidence < 0.8:
            label += "；低置信度"
        if assignments is not None:
            assignment = assignments[i]
            if assignment.cell_id is not None:
                label += "；候选单元格：" + html.escape(assignment.cell_id)
            else:
                label += "；单元格未确定"
        key = f"p{page}-o{i}"
        color = "#b42318" if off_page or confidence < 0.8 else "#175cd3"
        boxes.append(
            f'<a href="#{key}"><rect x="{x * width}" y="{(1 - y - h) * height}" '
            f'width="{w * width}" height="{h * height}" fill="transparent" '
            f'stroke="{color}" stroke-width="1.5"><title>{i + 1}: '
            f"{html.escape(text)}</title></rect></a>"
        )
        rows.append(
            f'<tr id="{key}"><td>{i + 1}</td><td class="raw">{html.escape(text)}</td>'
            f"<td>{confidence:.3f}</td><td>{label}</td>"
            f'<td class="coords">{html.escape(json.dumps(bbox))}</td></tr>'
        )
    if boundary_failure:
        indices = payload.get("out_of_bounds_indices")
        if (
            not isinstance(indices, list)
            or any(type(v) is not int for v in indices)
            or indices != outside
            or not outside
        ):
            raise ValueError("boundary failure evidence mismatch")
    elif outside:
        raise ValueError("PASS response has out-of-bounds observations")
    encoded = base64.b64encode(image).decode("ascii")
    digest = hashlib.sha256(image).hexdigest()
    return (
        f'<section id="page-{page}"><h2>第 {page} 页 · {len(rows)} 个识别框</h2>'
        f"<p>越界框 {len(outside)} 个。所有文字均待核对；点击原图上的框可定位到下表。</p>"
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="第 {page} 页原图和识别框">'
        f'<image width="{width}" height="{height}" '
        f'href="data:image/png;base64,{encoded}"/>{"".join(cell_boxes)}{"".join(boxes)}</svg>'
        "<table><thead><tr><th>序号</th><th>原始识别文字</th><th>置信度</th>"
        "<th>核对状态</th><th>原始坐标（左下原点，归一化）</th></tr></thead>"
        f'<tbody>{"".join(rows)}</tbody></table><p class="hash">图像 SHA-256: {digest}</p>'
        "</section>"
    )


def build_review(
    directory: Path, pages: int, output: Path, *, calibration_path: Path | None = None
) -> None:
    if not 1 <= pages <= 100:
        raise ValueError("invalid page count")
    calibration: object = None
    calibration_page: int | None = None
    if calibration_path is not None:
        if calibration_path.stat().st_size > 1_000_000:
            raise ValueError("calibration too large")
        calibration = json.loads(calibration_path.read_bytes())
        if not isinstance(calibration, dict) or type(calibration.get("page")) is not int:
            raise ValueError("invalid calibration page")
        calibration_page = calibration["page"]
        if not 1 <= calibration_page <= pages:
            raise ValueError("calibration page outside report")
    sections: list[str] = []
    for page in range(1, pages + 1):
        image_path = directory / f"upright-{page}.png"
        raw_path = directory / f"ocr-{page}.json"
        if image_path.stat().st_size > 32 * 1024 * 1024 or raw_path.stat().st_size > 4_000_000:
            raise ValueError("input too large")
        raw = raw_path.read_bytes()
        section = render_page(
            image_path.read_bytes(),
            json.loads(raw),
            page,
            calibration=calibration if page == calibration_page else None,
        )
        sections.append(
            section + f'<p class="hash">识别记录 SHA-256: {hashlib.sha256(raw).hexdigest()}</p>'
        )
    write_review(sections, pages, output)


def write_review(sections: list[str], pages: int, output: Path) -> None:
    links = " · ".join(f'<a href="#page-{p}">第 {p} 页</a>' for p in range(1, pages + 1))
    document = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy"
content="default-src 'none'; img-src data:; style-src 'unsafe-inline';
base-uri 'none'; form-action 'none'">
<title>扫描件识别核对</title><style>
body{font:16px/1.6 system-ui,sans-serif;color:#172b4d;background:#f4f7fb;margin:0;padding:24px}
main{max-width:1280px;margin:auto}
section{background:white;padding:24px;margin:24px 0;border-radius:12px}
svg{display:block;width:100%;height:auto;overflow:hidden;border:1px solid #ccd5e0}
table{border-collapse:collapse;width:100%;margin:20px 0}
td,th{padding:8px;border:1px solid #d4dce6;text-align:left}
th{background:#edf2fa}.raw{white-space:pre-wrap;overflow-wrap:anywhere;min-width:140px}
.coords{font:12px monospace;overflow-wrap:anywhere;max-width:240px}tr:target{background:#fff0bb}
.hash{font:12px monospace;overflow-wrap:anywhere}
.notice{background:#fff3d6;padding:16px;border-left:4px solid #a35c00}
a{color:#175cd3}nav{padding:12px 0}
@media(max-width:700px){body,section{padding:12px}table{font-size:12px}}
</style></head><body><main><h1>扫描件识别核对</h1>
<p class="notice">本机诊断结果，全部待人工核对。置信度不等于识别准确率；
本页不能保存修改、确认记录或写入 WPS。
红框表示低置信度或越界。原始坐标完整保留，超出图像的部分仅在显示时被遮挡。</p>"""
    origin = "识别结果的来源未验证；须人工核对。"
    document += f"<p>{origin}</p><nav>{links}</nav>{''.join(sections)}</main></body></html>"
    # Exclusive owner-only output: never overwrite source images, prior evidence or symlinks.
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(document)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--pages", type=int, required=True)
    parser.add_argument("--calibration", type=Path)
    args = parser.parse_args()
    build_review(args.directory, args.pages, args.output, calibration_path=args.calibration)


if __name__ == "__main__":
    main()
