"""Build an offline worksheet for transcribing a calibrated page from its source image."""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
from pathlib import Path

from scripts.scan_capture import _read_calibration, _read_image
from scripts.scan_review import _calibration_cells
from src.infrastructure.ocr.vision_geometry import decode_png_header

_SCRIPT = """
(() => {
  "use strict";
  const meta = JSON.parse(document.querySelector("#metadata").textContent);
  const page = document.querySelector("#page");
  const status = document.querySelector("#message");
  const form = document.querySelector("form");
  const save = document.querySelector("#save");
  let imageReady = false;

  function show(box) {
    page.setAttribute("viewBox", box.join(" "));
  }

  const full = [0, 0, meta.width, meta.height];
  document.querySelector("#overview").addEventListener("click", () => show(full));
  const rows = Array.from(form.querySelectorAll("fieldset"));
  rows.forEach((row, index) => {
    const select = row.querySelector("select");
    const input = row.querySelector("input");
    select.addEventListener("change", () => {
      const readable = select.value === "readable";
      input.disabled = !readable;
      input.required = readable;
      if (!readable) input.value = "";
    });
    row.querySelector("button").addEventListener("click", () => {
      const [x, y, width, height] = meta.cells[index].bbox;
      const margin = Math.max(4, Math.min(width, height) * 0.25);
      const left = Math.max(0, x - margin), top = Math.max(0, y - margin);
      show([left, top, Math.min(meta.width, x + width + margin) - left,
        Math.min(meta.height, y + height + margin) - top]);
      page.scrollIntoView({block:"nearest"});
    });
  });

  const check = new Image();
  check.onload = () => {
    imageReady = check.naturalWidth === meta.width && check.naturalHeight === meta.height;
    save.disabled = !imageReady;
    status.textContent = imageReady ? "原图已加载。" : "原图尺寸不符，无法导出。";
  };
  check.onerror = () => { status.textContent = "原图无法解码，无法导出。"; };
  check.src = document.querySelector("#source").getAttribute("href");

  form.addEventListener("submit", event => {
    event.preventDefault();
    if (!imageReady) return;
    const labels = rows.map((row, index) => {
      const state = row.querySelector("select").value;
      return {...meta.cells[index], state,
        text: state === "readable" ? row.querySelector("input").value : null};
    });
    if (labels.some(item => item.state === "readable" && !item.text.trim())) {
      status.textContent = "可辨认的单元格须填写原文。";
      return;
    }
    if (labels.every(item => item.state === "unreviewed")) {
      status.textContent = "请先核对至少一个单元格。";
      return;
    }
    const blob = new Blob([JSON.stringify({...meta, cells:labels}, null, 2) + "\\n"],
      {type:"application/json"});
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `scan-labels-page-${meta.source_page}.json`;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    status.textContent = "已发起下载，请将对照文件保存在私有目录。";
  });
})();
"""


def create_labels_page(
    image_path: Path, calibration_path: Path, output: Path, *, source_page: int
) -> None:
    if type(source_page) is not int or not 1 <= source_page <= 1000:
        raise ValueError("invalid source page")
    image = _read_image(image_path)
    header = decode_png_header(image)
    width, height = header.width, header.height
    if not 0 < width * height <= 20_000_000:
        raise ValueError("invalid PNG dimensions")
    calibration = _read_calibration(calibration_path)
    digest = hashlib.sha256(image).hexdigest()
    # Existing calibrator outputs page 1 for the single input image.
    cells = _calibration_cells(calibration, page=1, width=width, height=height, image_sha256=digest)
    regions = []
    overlays = []
    rows = []
    for cell in cells:
        box = cell.bbox
        regions.append({"cell_id": cell.cell_id, "bbox": [box.x, box.y, box.width, box.height]})
        label = html.escape(cell.cell_id)
        overlays.append(
            f'<rect x="{box.x}" y="{box.y}" width="{box.width}" height="{box.height}">'
            f"<title>{label}</title></rect>"
        )
        rows.append(
            f'<fieldset><legend>{label}</legend><button type="button">查看这一区域</button>'
            '<label>核对状态<select><option value="unreviewed">未核对</option>'
            '<option value="readable">可辨认</option><option value="blank">原图为空</option>'
            '<option value="unclear">字迹不清</option>'
            '<option value="cross_cell">跨格或边界有歧义</option></select></label>'
            '<label>原图文字<input type="text" maxlength="256" autocomplete="off" disabled></label>'
            "</fieldset>"
        )
    metadata = json.dumps(
        {
            "schema": 1,
            "source_page": source_page,
            "image_sha256": digest,
            "width": width,
            "height": height,
            "cells": regions,
        }
    ).replace("<", "\\u003c")
    source = base64.b64encode(image).decode("ascii")
    script_hash = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode("ascii")
    document = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:;
script-src 'sha256-{script_hash}'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>扫描原图人工对照</title><style>
body{{font:16px/1.6 system-ui;color:#152942;margin:auto;padding:16px;max-width:920px}}
svg{{display:block;width:100%;height:min(54vh,530px);border:1px solid #b9c7d5;margin-top:8px}}
rect{{fill:none;stroke:#16704b;stroke-width:2;vector-effect:non-scaling-stroke}}
fieldset{{margin:12px 0;border:1px solid #b9c7d5;display:flex;flex-wrap:wrap;gap:12px}}
button,select,input{{font:inherit;padding:5px;max-width:100%}} label{{display:grid}}
</style></head><body><h1>扫描原图人工对照</h1>
<p>原扫描第 {source_page} 页。请照原样录入小数点、符号和前导零。
字迹或边界有歧义时，请选择对应状态。</p>
<button type="button" id="overview">查看整页</button>
<svg id="page" viewBox="0 0 {width} {height}" aria-label="原图与标定单元格" role="img">
<image id="source" href="data:image/png;base64,{source}" width="{width}" height="{height}"/>
{"".join(overlays)}</svg><form>{"".join(rows)}
<button type="submit" id="save" disabled>下载人工对照 JSON</button>
<p id="message" role="status">正在加载原图。</p></form>
<script type="application/json" id="metadata">{metadata}</script><script>{_SCRIPT}</script>
</body></html>"""
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(document)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("calibration", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--source-page", type=int, required=True)
    args = parser.parse_args()
    create_labels_page(args.image, args.calibration, args.output, source_page=args.source_page)


if __name__ == "__main__":
    main()
