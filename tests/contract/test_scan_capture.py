"""Direct probe capture binds displayed bytes to the same run's recognition."""

import hashlib
import json
import subprocess

import pytest

from scripts import scan_capture
from src.infrastructure.ocr.vision_geometry import controlled_generate_text_png


@pytest.fixture(autouse=True)
def capture_temp_parent(tmp_path, monkeypatch):
    # These contract tests fake Swift and sandbox-exec, including on Linux CI.
    monkeypatch.setattr(scan_capture, "_CAPTURE_TEMP_PARENT", tmp_path)


def _payload(image):
    _, record = controlled_generate_text_png()
    return {
        "schema": 1,
        "status": "PASS",
        "width": record.width,
        "height": record.height,
        "provider": "Apple Vision",
        "perform_count": 1,
        "input_sha256": hashlib.sha256(image).hexdigest(),
        "observations": [{"raw_text": "AB12", "confidence": 0.9, "bbox": [0.1, 0.2, 0.3, 0.4]}],
    }


def _fake_run(payload, *, replace_source=None, rc=0):
    def run(args, **kwargs):
        if args[0] == "/usr/bin/swiftc":
            from pathlib import Path

            Path(args[-1]).write_bytes(b"simulated binary")
            return subprocess.CompletedProcess(args, 0)
        if replace_source:
            replace_source.write_bytes(b"replaced after capture")
        kwargs["stdout"].write(json.dumps(payload).encode())
        return subprocess.CompletedProcess(args, rc)

    return run


def test_capture_keeps_same_held_bytes_even_if_original_path_changes(tmp_path, monkeypatch):
    png, _ = controlled_generate_text_png()
    image = tmp_path / "source.png"
    image.write_bytes(png)
    output = tmp_path / "review.html"
    monkeypatch.setattr(
        scan_capture.subprocess, "run", _fake_run(_payload(png), replace_source=image)
    )
    scan_capture.capture(image, output)
    report = output.read_text()
    assert hashlib.sha256(png).hexdigest() in report
    assert "AB12" in report
    assert "识别结果的来源未验证" in report
    assert output.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("mutation", ["missing", "mismatch", "status", "provider", "count"])
def test_rejects_unbound_or_invalid_probe_result_without_creating_report(
    tmp_path, monkeypatch, mutation
):
    png, _ = controlled_generate_text_png()
    image = tmp_path / "source.png"
    image.write_bytes(png)
    payload = _payload(png)
    if mutation == "missing":
        del payload["input_sha256"]
    elif mutation == "mismatch":
        payload["input_sha256"] = "0" * 64
    elif mutation == "status":
        payload["status"] = "FAIL"
    elif mutation == "provider":
        payload["provider"] = "unknown"
    else:
        payload["perform_count"] = 0
    monkeypatch.setattr(scan_capture.subprocess, "run", _fake_run(payload))
    output = tmp_path / "review.html"
    with pytest.raises(ValueError):
        scan_capture.capture(image, output)
    assert not output.exists()


def test_nonzero_boundary_failure_remains_reviewable(tmp_path, monkeypatch):
    png, _ = controlled_generate_text_png()
    image = tmp_path / "source.png"
    image.write_bytes(png)
    payload = _payload(png)
    payload.update(status="FAIL", code="OBSERVATION_OUT_OF_BOUNDS", out_of_bounds_indices=[0])
    payload["observations"][0]["bbox"] = [-0.01, 0.2, 0.3, 0.4]
    monkeypatch.setattr(scan_capture.subprocess, "run", _fake_run(payload, rc=1))
    output = tmp_path / "review.html"
    scan_capture.capture(image, output)
    assert "越界，待核对" in output.read_text()


def test_symlink_and_missing_result_are_refused(tmp_path, monkeypatch):
    png, _ = controlled_generate_text_png()
    image = tmp_path / "source.png"
    image.write_bytes(png)
    link = tmp_path / "alias.png"
    link.symlink_to(image)
    with pytest.raises(OSError):
        scan_capture.capture(link, tmp_path / "review.html")
    monkeypatch.setattr(scan_capture.subprocess, "run", _fake_run({}, rc=1))
    with pytest.raises(ValueError):
        scan_capture.capture(image, tmp_path / "review.html")
    assert not (tmp_path / "review.html").exists()


def test_old_imported_review_is_explicitly_unverified(tmp_path):
    from scripts.scan_review import build_review

    png, _ = controlled_generate_text_png()
    (tmp_path / "upright-1.png").write_bytes(png)
    (tmp_path / "ocr-1.json").write_text(json.dumps(_payload(png)))
    output = tmp_path / "old.html"
    build_review(tmp_path, 1, output)
    assert "识别结果的来源未验证" in output.read_text()


def test_compile_failure_or_nonzero_pass_never_produces_report(tmp_path, monkeypatch):
    png, _ = controlled_generate_text_png()
    image = tmp_path / "source.png"
    image.write_bytes(png)
    output = tmp_path / "report.html"

    def compiler_failure(args, **kwargs):
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(scan_capture.subprocess, "run", compiler_failure)
    with pytest.raises(ValueError, match="compilation"):
        scan_capture.capture(image, output)
    assert not output.exists()
    monkeypatch.setattr(scan_capture.subprocess, "run", _fake_run(_payload(png), rc=1))
    with pytest.raises(ValueError, match="reviewable"):
        scan_capture.capture(image, output)
    assert not output.exists()


def test_existing_report_never_overwritten(tmp_path, monkeypatch):
    png, _ = controlled_generate_text_png()
    image = tmp_path / "source.png"
    image.write_bytes(png)
    output = tmp_path / "report.html"
    output.write_text("existing")
    monkeypatch.setattr(scan_capture.subprocess, "run", _fake_run(_payload(png)))
    with pytest.raises(FileExistsError):
        scan_capture.capture(image, output)
    assert output.read_text() == "existing"


def test_normal_review_writer_does_not_accept_caller_asserted_capture(tmp_path):
    from scripts.scan_review import write_review

    output = tmp_path / "fake.html"
    with pytest.raises(TypeError):
        write_review(["arbitrary OCR"], 1, output, captured=True)
    assert not output.exists()
    write_review(["arbitrary OCR"], 1, output)
    assert "识别结果的来源未验证" in output.read_text()


def _calibration(image):
    _, record = controlled_generate_text_png()
    return {
        "schema": 1,
        "page": 1,
        "width": record.width,
        "height": record.height,
        "image_sha256": hashlib.sha256(image).hexdigest(),
        "cells": [{"cell_id": "A1", "bbox": [20, 30, 75, 60]}],
    }


def test_matching_calibration_shows_candidate_on_same_captured_image(tmp_path, monkeypatch):
    png, _ = controlled_generate_text_png()
    image = tmp_path / "source.png"
    image.write_bytes(png)
    calibration = tmp_path / "calibration.json"
    calibration.write_text(json.dumps(_calibration(png)))
    output = tmp_path / "review.html"
    monkeypatch.setattr(scan_capture.subprocess, "run", _fake_run(_payload(png)))
    scan_capture.capture(image, output, calibration_path=calibration)
    report = output.read_text()
    assert "候选单元格：A1" in report
    assert "不代表原 PDF 页号" in report
    assert "识别结果的来源未验证" in report
    assert "待核对" in report


@pytest.mark.parametrize(
    "failure", ["wrong_image", "wrong_page", "wrong_size", "overlap", "outside", "null", "broken"]
)
def test_invalid_calibration_never_creates_report(tmp_path, monkeypatch, failure):
    png, _ = controlled_generate_text_png()
    image = tmp_path / "source.png"
    image.write_bytes(png)
    data = _calibration(png)
    if failure == "wrong_image":
        data["image_sha256"] = hashlib.sha256(b"different image").hexdigest()
    elif failure == "wrong_page":
        data["page"] = 3
    elif failure == "wrong_size":
        data["width"] += 1
    elif failure == "overlap":
        data["cells"].append({"cell_id": "B1", "bbox": [30, 40, 30, 30]})
    elif failure == "outside":
        data["cells"][0]["bbox"] = [-1, 0, 10, 10]
    elif failure == "null":
        data = None
    calibration = tmp_path / "calibration.json"
    calibration.write_text("{" if failure == "broken" else json.dumps(data))
    output = tmp_path / "review.html"
    monkeypatch.setattr(scan_capture.subprocess, "run", _fake_run(_payload(png)))
    with pytest.raises(ValueError):
        scan_capture.capture(image, output, calibration_path=calibration)
    assert not output.exists()


@pytest.mark.parametrize("width", [10, 20])
def test_boundary_and_cross_cell_observations_are_unresolved_in_capture(
    tmp_path, monkeypatch, width
):
    png, _ = controlled_generate_text_png()
    image = tmp_path / "source.png"
    image.write_bytes(png)
    calibration = _calibration(png)
    calibration["cells"] = [
        {"cell_id": "A", "bbox": [0, 0, 100, 94]},
        {"cell_id": "B", "bbox": [100, 0, 124, 94]},
    ]
    file = tmp_path / "calibration.json"
    file.write_text(json.dumps(calibration))
    payload = _payload(png)
    # Pixel x=90..100 touches the shared edge; x=90..110 crosses it.
    payload["observations"][0]["bbox"] = [90 / 224, 0.2, width / 224, 0.4]
    monkeypatch.setattr(scan_capture.subprocess, "run", _fake_run(payload))
    output = tmp_path / "report.html"
    scan_capture.capture(image, output, calibration_path=file)
    report = output.read_text()
    assert "单元格未确定" in report
    assert "候选单元格：" not in report


def test_fifo_calibration_is_rejected_without_waiting_for_writer(tmp_path):
    import os
    import sys

    fifo = tmp_path / "calibration.fifo"
    os.mkfifo(fifo)
    # A subprocess timeout makes a blocking-open regression fail safely.
    code = (
        "import sys\n"
        "sys.path.insert(0,sys.argv[2])\n"
        "from pathlib import Path\n"
        "from scripts.scan_capture import _read_calibration\n"
        "try: _read_calibration(Path(sys.argv[1]))\n"
        "except ValueError: sys.exit(0)\n"
        "sys.exit(1)\n"
    )
    from pathlib import Path

    repo = str(Path(__file__).resolve().parents[2])
    result = subprocess.run([sys.executable, "-c", code, str(fifo), repo], timeout=5, check=False)
    assert result.returncode == 0


def test_rejects_nonregular_and_oversized_calibration_without_report(tmp_path):
    from scripts.scan_capture import _read_calibration

    with pytest.raises(ValueError, match="invalid calibration file"):
        _read_calibration(tmp_path)
    path = tmp_path / "large.json"
    path.write_bytes(b" " * 1_000_001)
    with pytest.raises(ValueError, match="calibration too large"):
        _read_calibration(path)


def test_calibration_descriptor_closed_after_rejection(tmp_path, monkeypatch):
    import os

    path = tmp_path / "bad.json"
    path.write_bytes(b"{")
    original_open = os.open
    captured = []

    def record_open(*args, **kwargs):
        fd = original_open(*args, **kwargs)
        captured.append(fd)
        return fd

    monkeypatch.setattr(scan_capture.os, "open", record_open)
    with pytest.raises(ValueError, match="invalid calibration"):
        scan_capture._read_calibration(path)
    assert len(captured) == 1
    with pytest.raises(OSError):
        os.fstat(captured[0])
    path.write_bytes(b"{}")
    assert scan_capture._read_calibration(path) == {}
    assert len(captured) == 2
    with pytest.raises(OSError):
        os.fstat(captured[1])


def test_symlink_to_regular_calibration_remains_supported(tmp_path):
    path = tmp_path / "calibration.json"
    path.write_text('{"schema":1}')
    link = tmp_path / "calibration-link.json"
    link.symlink_to(path)
    assert scan_capture._read_calibration(link) == {"schema": 1}


def test_capture_with_preprocessing_binds_prepped_sha_and_remaps_to_orig(tmp_path, monkeypatch):
    from src.infrastructure.ocr.page_preprocess import preprocess_page

    png, _ = controlled_generate_text_png()
    prepped = preprocess_page(png, rotation_deg=90, pad_ratio=0.12)
    image = tmp_path / "source.png"
    image.write_bytes(png)
    output = tmp_path / "review.html"

    proc_payload = {
        "schema": 1,
        "status": "PASS",
        "width": float(prepped.proc_width),
        "height": float(prepped.proc_height),
        "provider": "Apple Vision",
        "perform_count": 1,
        "input_sha256": prepped.sha256,
        "observations": [{"raw_text": "AB12", "confidence": 0.9, "bbox": [0.25, 0.25, 0.2, 0.15]}],
    }
    monkeypatch.setattr(scan_capture.subprocess, "run", _fake_run(proc_payload))
    scan_capture.capture(image, output, rotation_deg=90, pad_ratio=0.12)

    report = output.read_text()
    assert output.stat().st_mode & 0o777 == 0o600
    assert hashlib.sha256(png).hexdigest() in report
    assert prepped.sha256 in report
    assert "preprocess-v1:rot90:" in report
    assert "AB12" in report

    # Mismatched input_sha256 (e.g. bound to orig instead of prepped) must be rejected
    bad_payload = dict(proc_payload, input_sha256=hashlib.sha256(png).hexdigest())
    monkeypatch.setattr(scan_capture.subprocess, "run", _fake_run(bad_payload))
    bad_output = tmp_path / "bad_review.html"
    with pytest.raises(ValueError, match="probe image mismatch"):
        scan_capture.capture(image, bad_output, rotation_deg=90, pad_ratio=0.12)
    assert not bad_output.exists()


def _synthetic_grid_png(
    width: int = 240,
    height: int = 180,
    rows: tuple[int, ...] = (20, 80, 140),
    cols: tuple[int, ...] = (20, 100, 180),
    *,
    marker: tuple[int, int, int, int] | None = None,
) -> bytes:
    from src.infrastructure.pdf.canonical_png import encode_gray8_png

    buf = bytearray([250]) * (width * height)
    for ry in rows:
        for dy in (0, 1):
            for xx in range(cols[0], cols[-1] + 1):
                buf[(ry + dy) * width + xx] = 20
    for cx in cols:
        for dx in (0, 1):
            for yy in range(rows[0], rows[-1] + 1):
                buf[yy * width + (cx + dx)] = 20
    if marker is not None:
        mx, my, mw, mh = marker
        for yy in range(my, my + mh):
            for xx in range(mx, mx + mw):
                buf[yy * width + xx] = 15
    return encode_gray8_png(bytes(buf), width, height)


def test_capture_auto_rotate_reprobes_when_rotation_needed(tmp_path, monkeypatch):
    from src.infrastructure.ocr.page_preprocess import preprocess_page

    png, _ = controlled_generate_text_png()
    rot270_prepped = preprocess_page(png, rotation_deg=270, pad_ratio=0.10)
    pad0_prepped = preprocess_page(png, rotation_deg=0, pad_ratio=0.10)
    image = tmp_path / "source.png"
    image.write_bytes(png)
    output = tmp_path / "auto_rot.html"

    calls = []

    def two_stage_run(args, **kwargs):
        if args[0] == "/usr/bin/swiftc":
            from pathlib import Path

            Path(args[-1]).write_bytes(b"simulated binary")
            return subprocess.CompletedProcess(args, 0)
        calls.append(args)
        if len(calls) == 1:
            payload = {
                "schema": 1,
                "status": "PASS",
                "width": float(pad0_prepped.proc_width),
                "height": float(pad0_prepped.proc_height),
                "provider": "Apple Vision",
                "perform_count": 1,
                "input_sha256": pad0_prepped.sha256,
                "observations": [
                    {
                        "raw_text": "示例工厂新能源材料有限公司",
                        "confidence": 0.98,
                        "bbox": [0.94, 0.40, 0.04, 0.25],
                        "bbox_origin": "lower-left normalized",
                    }
                ],
            }
        else:
            payload = {
                "schema": 1,
                "status": "PASS",
                "width": float(rot270_prepped.proc_width),
                "height": float(rot270_prepped.proc_height),
                "provider": "Apple Vision",
                "perform_count": 1,
                "input_sha256": rot270_prepped.sha256,
                "observations": [
                    {
                        "raw_text": "AB12",
                        "confidence": 0.92,
                        "bbox": [0.25, 0.25, 0.20, 0.15],
                        "bbox_origin": "lower-left normalized",
                    }
                ],
            }
        kwargs["stdout"].write(json.dumps(payload).encode())
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(scan_capture.subprocess, "run", two_stage_run)
    scan_capture.capture(image, output, pad_ratio=0.10, auto_rotate=True)

    assert len(calls) == 2
    report = output.read_text()
    assert rot270_prepped.proc_to_orig.ref in report
    assert "自动旋正推断角度: 270°" in report
    assert rot270_prepped.sha256 in report
    assert "AB12" in report


def test_capture_auto_rotate_skips_second_probe_when_upright(tmp_path, monkeypatch):
    png, record = controlled_generate_text_png()
    image = tmp_path / "source.png"
    image.write_bytes(png)
    output = tmp_path / "upright.html"

    sandbox_calls = 0

    def single_run(args, **kwargs):
        nonlocal sandbox_calls
        if args[0] == "/usr/bin/swiftc":
            from pathlib import Path

            Path(args[-1]).write_bytes(b"simulated binary")
            return subprocess.CompletedProcess(args, 0)
        sandbox_calls += 1
        payload = {
            "schema": 1,
            "status": "PASS",
            "width": record.width,
            "height": record.height,
            "provider": "Apple Vision",
            "perform_count": 1,
            "input_sha256": hashlib.sha256(png).hexdigest(),
            "observations": [
                {
                    "raw_text": "示例工厂",
                    "confidence": 0.95,
                    "bbox": [0.30, 0.90, 0.35, 0.04],
                    "bbox_origin": "lower-left normalized",
                }
            ],
        }
        kwargs["stdout"].write(json.dumps(payload).encode())
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(scan_capture.subprocess, "run", single_run)
    scan_capture.capture(image, output, auto_rotate=True)
    assert sandbox_calls == 1
    assert "自动旋正推断角度: 0°" in output.read_text()


def test_capture_auto_grid_assigns_candidates_and_keeps_review_guard(tmp_path, monkeypatch):
    png = _synthetic_grid_png()
    image = tmp_path / "grid.png"
    image.write_bytes(png)
    output = tmp_path / "grid_review.html"

    payload = {
        "schema": 1,
        "status": "PASS",
        "width": 240,
        "height": 180,
        "provider": "Apple Vision",
        "perform_count": 1,
        "input_sha256": hashlib.sha256(png).hexdigest(),
        "observations": [
            {
                "raw_text": "260924-4",
                "confidence": 0.91,
                "bbox": [30 / 240, 0.62, 40 / 240, 0.15],
                "bbox_origin": "lower-left normalized",
            }
        ],
    }
    monkeypatch.setattr(scan_capture.subprocess, "run", _fake_run(payload))
    scan_capture.capture(image, output, auto_grid=True)

    report = output.read_text()
    assert "候选单元格：r00_c00" in report
    assert "自动网格候选单元格数: 4（仅供参考，需人工核对）" in report
    assert "待核对" in report
    assert "识别结果的来源未验证" in report


def test_capture_rejects_conflicting_auto_flags(tmp_path):
    png, _ = controlled_generate_text_png()
    image = tmp_path / "source.png"
    image.write_bytes(png)
    cal = tmp_path / "cal.json"
    cal.write_text("{}")

    out1 = tmp_path / "out1.html"
    with pytest.raises(ValueError, match="auto_rotate"):
        scan_capture.capture(image, out1, rotation_deg=90, auto_rotate=True)
    assert not out1.exists()

    out2 = tmp_path / "out2.html"
    with pytest.raises(ValueError, match="auto_grid"):
        scan_capture.capture(image, out2, calibration_path=cal, auto_grid=True)
    assert not out2.exists()

    out3 = tmp_path / "out3.html"
    with pytest.raises(ValueError, match="col_bands"):
        scan_capture.capture(image, out3, col_bands=True)
    assert not out3.exists()


def test_capture_col_bands_merges_cell_observations_and_preserves_headers(tmp_path, monkeypatch):
    from pathlib import Path

    from src.infrastructure.ocr.table_grid import crop_col_bands, detect_table_grid

    png = _synthetic_grid_png(marker=(45, 45, 8, 5))
    full_sha = hashlib.sha256(png).hexdigest()
    grid = detect_table_grid(png)
    bands = crop_col_bands(png, grid, pad_px=16, inset_px=1)
    assert len(bands) == 2
    assert bands[0].page.sha256 != bands[1].page.sha256

    payloads_by_sha = {
        full_sha: {
            "schema": 1,
            "status": "PASS",
            "width": 240,
            "height": 180,
            "provider": "Apple Vision",
            "perform_count": 1,
            "input_sha256": full_sha,
            "observations": [
                {
                    "raw_text": "HEADER_OK",
                    "confidence": 0.99,
                    "bbox": [0.10, 0.92, 0.40, 0.04],
                    "bbox_origin": "lower-left normalized",
                },
                {
                    "raw_text": "BLUR_00",
                    "confidence": 0.30,
                    "bbox": [30 / 240, 0.62, 40 / 240, 0.15],
                    "bbox_origin": "lower-left normalized",
                },
            ],
        },
        bands[0].page.sha256: {
            "schema": 1,
            "status": "PASS",
            "width": bands[0].page.proc_width,
            "height": bands[0].page.proc_height,
            "provider": "Apple Vision",
            "perform_count": 1,
            "input_sha256": bands[0].page.sha256,
            "observations": [
                {
                    "raw_text": "BAND_00",
                    "confidence": 0.93,
                    "bbox": [0.25, 0.65, 0.40, 0.15],
                    "bbox_origin": "lower-left normalized",
                }
            ],
        },
        bands[1].page.sha256: {
            "schema": 1,
            "status": "PASS",
            "width": bands[1].page.proc_width,
            "height": bands[1].page.proc_height,
            "provider": "Apple Vision",
            "perform_count": 1,
            "input_sha256": bands[1].page.sha256,
            "observations": [
                {
                    "raw_text": "BAND_01",
                    "confidence": 0.91,
                    "bbox": [0.25, 0.65, 0.40, 0.15],
                    "bbox_origin": "lower-left normalized",
                }
            ],
        },
    }

    def multi_run(args, **kwargs):
        if args[0] == "/usr/bin/swiftc":
            Path(args[-1]).write_bytes(b"simulated binary")
            return subprocess.CompletedProcess(args, 0)
        root = Path(kwargs["env"]["OCR_PROBE_ROOT"])
        sha = hashlib.sha256((root / "text.png").read_bytes()).hexdigest()
        kwargs["stdout"].write(json.dumps(payloads_by_sha[sha]).encode())
        return subprocess.CompletedProcess(args, 0)

    image = tmp_path / "grid.png"
    image.write_bytes(png)
    output = tmp_path / "col_bands_review.html"
    monkeypatch.setattr(scan_capture.subprocess, "run", multi_run)
    scan_capture.capture(image, output, auto_grid=True, col_bands=True)

    report = output.read_text()
    expected_hasher = hashlib.sha256()
    for band in bands:
        raw_band = json.dumps(payloads_by_sha[band.page.sha256]).encode()
        expected_hasher.update(
            f"{band.band_id}:{band.page.sha256}\n".encode("ascii") + raw_band + b"\n"
        )
    expected_band_digest = expected_hasher.hexdigest()
    assert "HEADER_OK" in report
    assert "BAND_00" in report
    assert "BAND_01" in report
    assert "BLUR_00" not in report
    assert "候选单元格：r00_c00" in report
    assert "候选单元格：r00_c01" in report
    assert "列带辅助识别: 2 列，补充单元格观测 2 条（需人工核对）" in report
    assert f"列带识别记录联合 SHA-256: {expected_band_digest}" in report
    assert "识别结果的来源未验证" in report
