"""Capture one upright PNG with the local Vision probe and render a review page.

This is a local consistency check, not a signature or protection against a
malicious process running as the same user. No caller-supplied OCR is accepted.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path

from scripts.scan_review import render_page, write_review
from src.infrastructure.ocr.page_preprocess import (
    VALID_ROTATIONS,
    PreprocessedPage,
    preprocess_page,
    remap_vision_payload_to_orig,
)
from src.infrastructure.ocr.table_grid import (
    TableGrid,
    build_calibration_payload,
    crop_col_bands,
    detect_table_grid,
    infer_upright_rotation,
    map_grid_to_orig,
    merge_band_observations,
    remap_band_payload_to_orig,
)

_MAX_IMAGE = 32 * 1024 * 1024
_MAX_OUTPUT = 4_000_000
_MAX_CALIBRATION = 1_000_000
_CAPTURE_TEMP_PARENT = Path("/private/tmp")  # The Swift probe verifies this path.
_SOURCE = Path(__file__).resolve().parent.parent / "src/infrastructure/ocr/vision_probe/probe.swift"


def _read_image(path: Path) -> bytes:
    # Hold one descriptor and read one byte sequence, refusing symlinks and files
    # larger than the probe's bound. The held bytes feed both display and probe.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _MAX_IMAGE:
            raise ValueError("invalid image input")
        chunks = []
        remaining = info.st_size
        while remaining:
            chunk = os.read(fd, min(remaining, 1024 * 1024))
            if not chunk:
                raise ValueError("image changed during read")
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(fd, 1):
            raise ValueError("image changed during read")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _read_calibration(path: Path) -> object:
    # Open FIFOs and devices without blocking, then accept only regular files.
    # A symlink to a regular file remains supported as in the original CLI.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("invalid calibration file")
        if info.st_size > _MAX_CALIBRATION:
            raise ValueError("calibration too large")
        chunks: list[bytes] = []
        remaining = _MAX_CALIBRATION + 1
        while remaining:
            chunk = os.read(fd, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if remaining == 0:
            raise ValueError("calibration too large")
        try:
            calibration = json.loads(b"".join(chunks))
        except (ValueError, UnicodeError):
            raise ValueError("invalid calibration") from None
        if not isinstance(calibration, dict):
            raise ValueError("invalid calibration")
        return calibration
    finally:
        os.close(fd)


def _run_compiled_probe(
    *,
    profile: Path,
    binary: Path,
    root: Path,
    probe_bytes: bytes,
    expected_sha: str,
) -> tuple[dict[str, object], bytes]:
    image_file = root / "text.png"
    image_file.write_bytes(probe_bytes)
    os.chmod(image_file, 0o600)
    result_file = root / "result.json"
    with result_file.open("wb") as result, (root / "probe.log").open("wb") as log:
        process = subprocess.run(
            [
                "/usr/bin/sandbox-exec",
                "-f",
                str(profile),
                str(binary),
                "recognize",
                "text",
                "raw",
            ],
            stdout=result,
            stderr=log,
            env={"PATH": "/usr/bin:/bin", "OCR_PROBE_ROOT": str(root)},
            timeout=120,
            check=False,
        )
    if result_file.stat().st_size > _MAX_OUTPUT:
        raise ValueError("probe output too large")
    raw = result_file.read_bytes()
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ValueError("invalid probe output") from None
    if not isinstance(payload, dict) or payload.get("input_sha256") != expected_sha:
        raise ValueError("probe image mismatch")
    if payload.get("provider") != "Apple Vision" or payload.get("perform_count") != 1:
        raise ValueError("invalid probe provenance")
    if not (
        (process.returncode == 0 and payload.get("status") == "PASS")
        or (
            process.returncode == 1
            and payload.get("status") == "FAIL"
            and payload.get("code") == "OBSERVATION_OUT_OF_BOUNDS"
        )
    ):
        raise ValueError("probe did not produce reviewable output")
    return payload, raw


def _infer_rotation_from_payload(payload: dict[str, object]) -> int:
    obs = payload.get("observations")
    pw = payload.get("width")
    ph = payload.get("height")
    if (
        isinstance(obs, list)
        and all(isinstance(item, dict) for item in obs)
        and type(pw) is not bool
        and isinstance(pw, (int, float))
        and type(ph) is not bool
        and isinstance(ph, (int, float))
        and int(pw) > 0
        and int(ph) > 0
    ):
        return infer_upright_rotation(obs, width=int(pw), height=int(ph))
    return 0


def capture(
    image_path: Path,
    output: Path,
    *,
    calibration_path: Path | None = None,
    rotation_deg: int = 0,
    pad_ratio: float = 0.0,
    auto_rotate: bool = False,
    auto_grid: bool = False,
    col_bands: bool = False,
) -> None:
    """Compile the repository probe and use only its direct output in this run."""
    if auto_rotate and rotation_deg != 0:
        raise ValueError("cannot combine auto_rotate with non-zero rotation_deg")
    if auto_grid and calibration_path is not None:
        raise ValueError("cannot combine auto_grid with calibration_path")
    if col_bands and not auto_grid:
        raise ValueError("col_bands requires auto_grid")
    calibration = _read_calibration(calibration_path) if calibration_path is not None else None
    image = _read_image(image_path)
    orig_sha = hashlib.sha256(image).hexdigest()
    prepped: PreprocessedPage | None = (
        preprocess_page(image, rotation_deg=rotation_deg, pad_ratio=pad_ratio)
        if rotation_deg != 0 or pad_ratio != 0.0
        else None
    )
    probe_bytes = image if prepped is None else prepped.png_bytes
    expected = orig_sha if prepped is None else prepped.sha256
    source = _SOURCE.read_bytes()
    source_hash = hashlib.sha256(source).hexdigest()
    inferred_rot = 0
    with tempfile.TemporaryDirectory(
        prefix="codex-vision-ab-run-", dir=_CAPTURE_TEMP_PARENT
    ) as tmp:
        root = Path(tmp)
        os.chmod(root, 0o700)
        source_path = root / "probe.swift"
        source_path.write_bytes(source)
        os.chmod(source_path, 0o600)
        binary = root / "probe"
        # No shell and no caller-controlled executable, OCR output, or digest.
        with (root / "compile.log").open("wb") as log:
            compiled = subprocess.run(
                ["/usr/bin/swiftc", str(source_path), "-o", str(binary)],
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=120,
                check=False,
            )
        if compiled.returncode != 0:
            raise ValueError("probe compilation failed")
        binary_hash = hashlib.sha256(binary.read_bytes()).hexdigest()
        profile = root / "probe.sb"
        profile.write_text(
            "(version 1)\n(allow default)\n(deny network*)\n(deny file-write*)\n"
            f'(allow file-write* (subpath "{root}"))\n',
            encoding="utf-8",
        )
        os.chmod(profile, 0o600)
        payload, raw = _run_compiled_probe(
            profile=profile,
            binary=binary,
            root=root,
            probe_bytes=probe_bytes,
            expected_sha=expected,
        )
        if auto_rotate:
            inferred_rot = _infer_rotation_from_payload(payload)
            if inferred_rot != 0:
                prepped = preprocess_page(image, rotation_deg=inferred_rot, pad_ratio=pad_ratio)
                payload, raw = _run_compiled_probe(
                    profile=profile,
                    binary=binary,
                    root=root,
                    probe_bytes=prepped.png_bytes,
                    expected_sha=prepped.sha256,
                )
        effective_rotation = inferred_rot if auto_rotate else rotation_deg
        auto_grid_count: int | None = None
        upright: PreprocessedPage | None = None
        grid_source_bytes = image
        detected_grid: TableGrid | None = None
        orig_grid: TableGrid | None = None
        if auto_grid:
            if effective_rotation == 0:
                detected_grid = detect_table_grid(image)
                orig_grid = detected_grid
            else:
                upright = preprocess_page(image, rotation_deg=effective_rotation, pad_ratio=0.0)
                grid_source_bytes = upright.png_bytes
                detected_grid = detect_table_grid(grid_source_bytes)
                orig_grid = map_grid_to_orig(detected_grid, upright)
            auto_grid_count = len(orig_grid.cells)
            if 1 <= auto_grid_count <= 1000:
                calibration = build_calibration_payload(orig_grid, page=1, image_sha256=orig_sha)
        if prepped is not None:
            render_payload, dropped_margin = remap_vision_payload_to_orig(payload, prepped)
        else:
            render_payload, dropped_margin = dict(payload), 0
        col_band_count: int | None = None
        col_band_digest: str | None = None
        band_obs_added = 0
        if (
            col_bands
            and detected_grid is not None
            and orig_grid is not None
            and 1 <= len(orig_grid.cells) <= 1000
            and len(detected_grid.col_lines) >= 2
        ):
            bands = crop_col_bands(grid_source_bytes, detected_grid, pad_px=16, inset_px=1)
            col_band_count = len(bands)
            band_hasher = hashlib.sha256()
            all_band_obs: list[dict[str, object]] = []
            for band in bands:
                band_payload, band_raw = _run_compiled_probe(
                    profile=profile,
                    binary=binary,
                    root=root,
                    probe_bytes=band.page.png_bytes,
                    expected_sha=band.page.sha256,
                )
                band_hasher.update(
                    f"{band.band_id}:{band.page.sha256}\n".encode("ascii") + band_raw + b"\n"
                )
                tagged_obs, band_dropped = remap_band_payload_to_orig(
                    band_payload, band, upright_page=upright
                )
                dropped_margin += band_dropped
                all_band_obs.extend(tagged_obs)
            col_band_digest = band_hasher.hexdigest()
            base_obs_raw = render_payload.get("observations")
            base_obs = (
                [item for item in base_obs_raw if isinstance(item, dict)]
                if isinstance(base_obs_raw, list)
                else []
            )
            merged_obs = merge_band_observations(
                base_obs,
                all_band_obs,
                orig_grid.cells,
                width=orig_grid.width,
                height=orig_grid.height,
            )
            band_obs_added = sum(1 for item in merged_obs if "source_band_id" in item)
            render_payload = dict(render_payload)
            render_payload["observations"] = merged_obs
        section = "<p>本报告仅含本次输入的单张图片；报告页 1 不代表原 PDF 页号。</p>" + render_page(
            image, render_payload, 1, calibration=calibration
        )
        if prepped is not None:
            section += (
                f'<p class="hash">原图 SHA-256: {orig_sha}</p>'
                f'<p class="hash">预处理输入 SHA-256: {prepped.sha256}</p>'
                f'<p class="hash">坐标映射参考: {prepped.proc_to_orig.ref}'
                f"（丢弃纯白边观测: {dropped_margin}）</p>"
            )
        if auto_rotate:
            section += f'<p class="hash">自动旋正推断角度: {effective_rotation}°</p>'
        if auto_grid_count is not None:
            section += (
                f'<p class="hash">自动网格候选单元格数: {auto_grid_count}'
                "（仅供参考，需人工核对）</p>"
            )
        if col_band_count is not None:
            section += (
                f'<p class="hash">列带辅助识别: {col_band_count} 列，'
                f"补充单元格观测 {band_obs_added} 条（需人工核对）</p>"
            )
            if col_band_digest is not None:
                section += f'<p class="hash">列带识别记录联合 SHA-256: {col_band_digest}</p>'
        section += (
            f'<p class="hash">识别记录 SHA-256: {hashlib.sha256(raw).hexdigest()}</p>'
            f'<p class="hash">本次探针源代码 SHA-256: {source_hash}</p>'
            f'<p class="hash">本次探针程序 SHA-256: {binary_hash}</p>'
        )
        write_review([section], 1, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--calibration", type=Path)
    parser.add_argument("--rotate", type=int, default=0, choices=list(VALID_ROTATIONS))
    parser.add_argument("--pad-ratio", type=float, default=0.0)
    parser.add_argument("--auto-rotate", action="store_true")
    parser.add_argument("--auto-grid", action="store_true")
    parser.add_argument("--col-bands", action="store_true")
    args = parser.parse_args()
    capture(
        args.image,
        args.output,
        calibration_path=args.calibration,
        rotation_deg=args.rotate,
        pad_ratio=args.pad_ratio,
        auto_rotate=args.auto_rotate,
        auto_grid=args.auto_grid,
        col_bands=args.col_bands,
    )
    print("本次采集的图像摘要一致；结果仍需人工核对。")


if __name__ == "__main__":
    main()
