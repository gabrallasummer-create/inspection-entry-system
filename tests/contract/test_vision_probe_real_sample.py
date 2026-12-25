"""B3 集成测试 (step-06) + (a) 几何层窄化 (step-08)：真实 Apple Vision 识别样本。

仅当本地存在已编译 probe binary 与登记样本时运行；CI / 无 binary 环境自动 skip，
不破坏既有测试套件。真实 binary 路径可由环境变量 VISION_PROBE_BINARY 覆盖。

step-06 时端到端 OcrResult 受 vision_geometry.py 的 SYNTHETIC-ONLY 冻结几何层阻碍；
step-08 (a)（Liu 已允许）新增“已登记真实样本”窄化 allowlist 分支（不 blanket 放行、
冻结主体其余部分不动），卡点解除：已登记样本（sample_text.png, sha=fb17b20a）经
runner(真实 binary + sandbox)+adapter 端到端跑通到 OcrResult
（test_real_sample_end_to_end_through_geometry_passes）。窄化未 blanket 放行由
test_geometry_allowlist_narrows_but_frozen_body_unchanged 单元验证。
test_real_apple_vision_recognizes_sample 固化“真实 Apple Vision 识别样本”事实。
"""

import json
import os
import subprocess
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BINARY = os.environ.get("VISION_PROBE_BINARY", os.path.expanduser("~/x20-ocr-bin/probe"))
SAMPLE = os.path.expanduser("~/x20-ocr-bin/sample_text.png")
PROBE_SHA = "eebe643184cb9d57d3945eee8680595c1d5e49d1412ee22be42d5603c0e7c741"


def _have_real_assets() -> bool:
    if not (os.path.exists(BINARY) and os.path.exists(SAMPLE)):
        return False
    try:
        import hashlib

        with open(BINARY, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
        return digest == PROBE_SHA
    except OSError:
        return False


pytestmark = pytest.mark.skipif(
    not _have_real_assets(),
    reason="需要本地已编译且 sha256 匹配的 probe binary 与登记样本（step-06/B1）",
)


def test_real_apple_vision_recognizes_sample() -> None:
    """真实 Apple Vision 路径（VNRecognizeTextRequest rev3, zh-Hans/en-US）识别登记样本。

    样本为 Apple CoreGraphics 渲染的公开文字 "0123.45 O0 6789"，与受控固定合成产品无关。
    """
    root = tempfile.mkdtemp(prefix="codex-vision-ab-run-", dir="/private/tmp")
    os.chmod(root, 0o700)
    try:
        target = os.path.join(root, "text.png")
        with open(SAMPLE, "rb") as src, open(target, "wb") as dst:
            dst.write(src.read())
        os.chmod(target, 0o600)
        env = dict(os.environ, OCR_PROBE_ROOT=root)
        proc = subprocess.run(
            [BINARY, "recognize", "text", "raw"],
            env=env,
            capture_output=True,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        data = json.loads(proc.stdout.decode("utf-8"))
        assert data["status"] == "PASS", data
        assert data["perform_count"] == 1, data
        assert data["provider"] == "Apple Vision", data
        texts = [o["raw_text"] for o in data.get("observations", [])]
        # 真实 OCR：字母 O 与数字 0 被 Vision 混淆；"0123.45" 段须被真实识别出来。
        assert any("0123.45" in t for t in texts), texts
    finally:
        import shutil

        shutil.rmtree(root, ignore_errors=True)


def test_real_sample_end_to_end_through_geometry_passes() -> None:
    """B1 端到端（step-08 (a) 卡点解除）：已登记真实样本（sample_text.png, sha=fb17b20a）
    经 runner(真实 binary + sandbox-exec)+adapter 全链路，几何层窄化 allowlist 放行，
    端到端返回 OcrResult（真实 Apple Vision 识别结果），不再抛几何层错误（非 Mock 冒充实跑）。"""
    sys.path.insert(0, ROOT)
    from src.domain.extraction.types import OcrPageInput  # noqa: E402
    from src.infrastructure.ocr.controlled_runner import (  # noqa: E402
        ControlledTransport,
    )
    from src.infrastructure.ocr.vision_probe_runner import (  # noqa: E402
        RunnerConfig,
        VisionProbeRunner,
    )
    from src.infrastructure.ocr.vision_response_adapter import (  # noqa: E402
        VisionResponseAdapter,
    )

    def input_source(req, root):  # noqa: ANN001, ARG001
        with open(req.page.image_ref, "rb") as f:
            return f.read(), "recognize"

    cfg = RunnerConfig(
        recognition_seconds=30.0,
        global_seconds=60.0,
        term_grace_seconds=5.0,
        drain_seconds=2.0,
        poll_seconds=0.1,
        raw_output_bytes=2_000_000,
        normalized_output_bytes=2_000_000,
        max_input_bytes=8_000_000,
        root_bytes=8_000_000,
        launch_limit=1,
        perform_limit=1,
    )
    runner = VisionProbeRunner(
        probe_binary=BINARY,
        probe_binary_sha256=PROBE_SHA,
        forbid_real_launch=False,
        config=cfg,
        input_source=input_source,
        controlled_root_prefix="codex-vision-ab-run-",
    )
    transport = ControlledTransport(runner)
    adapter = VisionResponseAdapter(transport)
    page = OcrPageInput(page_no=1, image_ref=SAMPLE, width=640, height=360)
    # runner 内部真实启动 binary 并识别成功（raw.status=PASS），几何层窄化 allowlist 放行
    # 已登记样本，端到端返回 OcrResult（真实识别结果），不再抛几何层错误。
    result = adapter.extract(page)
    assert result is not None
    assert result.provider == "apple-vision-offline"
    texts = [t.text for t in result.tokens]
    # 真实 OCR 证据：字母 O 与数字 0 被 Vision 混淆；"0123.45" 段须被真实识别出来。
    assert any("0123.45" in t for t in texts), " ".join(texts)


def test_geometry_allowlist_narrows_but_frozen_body_unchanged() -> None:
    """窄化未 blanket 放行：非 allowlist 且非受控产品的样本仍被几何层冻结主体拒绝。

    纯单元（无需 binary），验证 step-08 (a) 仅放宽“已登记样本”分支，其余冻结主体不变。
    """
    sys.path.insert(0, ROOT)
    from src.domain.extraction.types import OcrPageInput  # noqa: E402
    from src.infrastructure.ocr.vision_geometry import (  # noqa: E402
        ImageHeader,
        RealGeometryEvidence,
        VisionAdapterTransportError,
        build_r1_mapping,
        controlled_generate_text_png,
        establish_real_geometry_evidence,
    )

    _, record = controlled_generate_text_png()
    # 非登记、非受控产品的 sha（任意 64 位十六进制，不等于 record.sha256 且不在 allowlist）
    bad_sha = "0" * 64
    header = ImageHeader(width=640, height=360)
    page = OcrPageInput(page_no=1, image_ref="unused", width=640, height=360)
    raw = {"width": 640, "height": 360, "schema": 1, "status": "PASS", "observations": []}
    # establish 仍拒绝（冻结主体对非 allowlist 不变）
    with pytest.raises(VisionAdapterTransportError):
        establish_real_geometry_evidence(
            input_sha256=bad_sha, header=header, raw_probe=raw, page=page
        )
    # 即便构造 allowed_sample=False 的 evidence，build_r1 仍要求维度等于受控产品（拒绝）
    ev = RealGeometryEvidence(
        record=record,
        input_sha256=bad_sha,
        header=header,
        probe_width=640,
        probe_height=360,
        page_no=1,
        image_ref="unused",
        allowed_sample=False,
    )
    with pytest.raises(VisionAdapterTransportError):
        build_r1_mapping(raw, page, ev)
