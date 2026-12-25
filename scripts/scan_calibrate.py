"""Create an offline single-image rectangle calibration page.

The page embeds the image and has no network connection. It exports geometry
only; rectangles remain manual annotations, not OCR or approval evidence.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import struct
import zlib
from pathlib import Path

from scripts.scan_capture import _read_image

_SCRIPT = r"""
(() => {
  'use strict';
  const svg = document.getElementById('page');
  const overlay = document.getElementById('overlay');
  const list = document.getElementById('cells');
  const message = document.getElementById('message');
  const undo = document.getElementById('undo');
  const save = document.getElementById('save');
  const meta = JSON.parse(document.getElementById('metadata').textContent);
  const cells = [];
  let nextId = 1;
  let start = null;
  let activePointer = null;
  let draft = null;
  let imageReady = false;
  const imageCheck = new Image();
  imageCheck.onload = () => {
    imageReady = imageCheck.naturalWidth === meta.width && imageCheck.naturalHeight === meta.height;
    message.textContent = imageReady ? '图片已加载，请拖动框选。' : '图片尺寸不一致，不能标定。';
  };
  imageCheck.onerror = () => { message.textContent = '图片无法解码，不能标定。'; };
  imageCheck.src = document.getElementById('source').getAttribute('href');
  function point(event) {
    const ctm = svg.getScreenCTM();
    if (!ctm) return null;
    const p = new DOMPoint(event.clientX, event.clientY).matrixTransform(ctm.inverse());
    return [Math.max(0, Math.min(meta.width, p.x)), Math.max(0, Math.min(meta.height, p.y))];
  }
  function round(value) { return Math.round(value); }
  function overlaps(a, b) {
    return a[0] < b[0] + b[2] && b[0] < a[0] + a[2] &&
           a[1] < b[1] + b[3] && b[1] < a[1] + a[3];
  }
  function refresh() {
    overlay.replaceChildren(); list.replaceChildren();
    for (const cell of cells) {
      const rect = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
      const [x, y, w, h] = cell.bbox;
      for (const [key, value] of Object.entries({x, y, width:w, height:h})) {
        rect.setAttribute(key, String(value));
      }
      rect.setAttribute('fill', 'none'); rect.setAttribute('stroke', '#067647');
      rect.setAttribute('stroke-width', '2'); rect.setAttribute('pointer-events', 'none');
      overlay.append(rect);
      const row = document.createElement('li');
      row.textContent = `${cell.cell_id}: [${cell.bbox.join(', ')}]`;
      list.append(row);
    }
    undo.disabled = cells.length === 0; save.disabled = cells.length === 0;
  }
  svg.addEventListener('pointerdown', (event) => {
    if (!imageReady || activePointer !== null || !event.isPrimary || event.button !== 0) return;
    start = point(event);
    if (start === null) return;
    activePointer = event.pointerId;
    svg.setPointerCapture(event.pointerId);
    draft = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
    draft.setAttribute('fill', 'rgba(23,92,211,0.12)');
    draft.setAttribute('stroke', '#175cd3'); draft.setAttribute('stroke-width', '2');
    draft.setAttribute('pointer-events', 'none'); overlay.append(draft);
    message.textContent = '拖动到单元格另一角后松开。';
  });
  svg.addEventListener('pointermove', (event) => {
    if (event.pointerId !== activePointer || start === null || draft === null) return;
    const end = point(event);
    if (end === null) return;
    const left = Math.min(start[0], end[0]), top = Math.min(start[1], end[1]);
    for (const [key, value] of Object.entries({x:left, y:top,
         width:Math.abs(start[0] - end[0]), height:Math.abs(start[1] - end[1])})) {
      draft.setAttribute(key, String(value));
    }
  });
  svg.addEventListener('pointerup', (event) => {
    if (event.pointerId !== activePointer || start === null) return;
    const end = point(event);
    activePointer = null;
    if (draft !== null) { draft.remove(); draft = null; }
    const origin = start; start = null;
    if (end === null) { message.textContent = '无法确定位置，请重新选择。'; return; }
    const left = round(Math.min(origin[0], end[0]));
    const top = round(Math.min(origin[1], end[1]));
    const right = round(Math.max(origin[0], end[0]));
    const bottom = round(Math.max(origin[1], end[1]));
    const bbox = [left, top, round(right - left), round(bottom - top)];
    if (bbox[2] < 1 || bbox[3] < 1) {
      message.textContent = '框太小，请重新选择。'; return;
    }
    if (cells.some((cell) => overlaps(cell.bbox, bbox))) {
      message.textContent = '框与已有单元格重叠，请重新选择。'; return;
    }
    if (cells.length >= 1000) { message.textContent = '最多标定 1000 个单元格。'; return; }
    cells.push({cell_id: `cell-${nextId++}`, bbox});
    refresh(); message.textContent = `已添加 ${cells.length} 个单元格，请核对边界。`;
  });
  function cancel(event) {
    if (event.pointerId === activePointer) {
      activePointer = null; start = null;
      if (draft !== null) { draft.remove(); draft = null; }
      message.textContent = '选择已取消。';
    }
  }
  svg.addEventListener('pointercancel', cancel);
  svg.addEventListener('lostpointercapture', cancel);
  undo.addEventListener('click', () => {
    if (cells.length) cells.pop();
    refresh(); message.textContent = '已撤销最后一个框。';
  });
  save.addEventListener('click', () => {
    if (!cells.length) return;
    const data = {schema:1, page:1, width:meta.width, height:meta.height,
                  image_sha256:meta.image_sha256, cells};
    const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)],
                                             {type:'application/json'}));
    const link = document.createElement('a');
    link.href = url; link.download = 'scan-calibration.json';
    document.body.append(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    message.textContent = '标定文件已交给浏览器下载，请检查浏览器下载位置。';
  });
  refresh();
})();
"""


def create_calibrator(image_path: Path, output: Path) -> None:
    image = _read_image(image_path)
    if (
        len(image) < 33
        or image[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        or zlib.crc32(image[12:29]) & 0xFFFFFFFF != struct.unpack(">I", image[29:33])[0]
    ):
        raise ValueError("invalid PNG header")
    width, height = struct.unpack(">II", image[16:24])
    if not (0 < width * height <= 20_000_000):
        raise ValueError("invalid PNG dimensions")
    meta = json.dumps(
        {"width": width, "height": height, "image_sha256": hashlib.sha256(image).hexdigest()}
    )
    script_hash = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
    png = base64.b64encode(image).decode()
    document = f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:;
style-src 'unsafe-inline'; script-src 'sha256-{script_hash}'; connect-src 'none';
base-uri 'none'; form-action 'none'">
<title>扫描单元格标定</title><style>
body{{font:16px/1.6 system-ui,sans-serif;margin:0;padding:24px;background:#f4f7fb;color:#172b4d}}
main{{max-width:1280px;margin:auto}}.notice{{background:#fff3d6;padding:14px}}
svg{{display:block;width:100%;height:auto;border:1px solid #aebdce;
touch-action:none;background:white}}
button{{font:inherit;padding:8px 16px;margin:12px 10px 0 0}}li{{font:14px monospace}}
#message{{min-height:1.6em}}@media(max-width:700px){{body{{padding:12px}}}}
</style></head><body><main><h1>扫描单元格标定</h1>
<p class="notice">本页仅用于单张已转正图片。报告页 1 不代表原 PDF 页号。
拖动框选单元格内部，避免跨行列；每个框都需人工核对。不会识别文字或写入 WPS。</p>
<p>拖动图片上的两角，框必须不重叠；可撤销最后一个框。</p>
<svg id="page" viewBox="0 0 {width} {height}" role="img" aria-label="扫描图片标定区域">
<image id="source" width="{width}" height="{height}" href="data:image/png;base64,{png}"/>
<g id="overlay"></g></svg>
<button id="undo" type="button" disabled>撤销最后一个</button>
<button id="save" type="button" disabled>下载标定文件</button>
<p id="message" role="status" aria-live="polite"></p><ol id="cells"></ol>
<p>标定文件由浏览器下载到浏览器设置的位置，只包含图片摘要、尺寸和框的位置。</p>
<script id="metadata" type="application/json">{meta}</script><script>{_SCRIPT}</script>
</main></body></html>'''
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(document)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    create_calibrator(args.image, args.output)


if __name__ == "__main__":
    main()
