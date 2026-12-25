"""Contract tests for the offline Vision response adapter (synthetic JSON + fake transport).

No Vision, no real samples, no DB, no network. Exercises:
  * positive control: asymmetric bbox nails the y-flip and original text is preserved
  * legal edge: empty observations -> empty tokens, no exception
  * negative controls (adapter must raise, not return partial): illegal status,
    dimension mismatch, bbox out-of-bounds, non-finite/bool confidence, invalid bbox,
    non-int schema, PROC space
  * transport failure -> desensitized adapter error (no raw/payload leak)
  * version / page attribution on OcrResult
"""

import pytest

from src.domain.extraction.ports import OcrProvider
from src.domain.extraction.types import BBoxSpace, OcrPageInput, OcrResult
from src.infrastructure.ocr.vision_response_adapter import (
    MAX_OBSERVATIONS,
    MAX_TEXT_LEN,
    PROVIDER_NAME,
    PROVIDER_VERSION,
    VisionAdapterBoundaryError,
    VisionAdapterDimensionError,
    VisionAdapterLengthError,
    VisionAdapterSchemaError,
    VisionAdapterSpaceError,
    VisionAdapterStatusError,
    VisionAdapterTransportError,
    VisionAdapterTypeError,
    VisionAdapterValueError,
    VisionResponseAdapter,
)


def _page(width=1000, height=800, page_no=1, image_ref="page-1.png"):
    return OcrPageInput(page_no=page_no, image_ref=image_ref, width=width, height=height)


class FakeTransport:
    def __init__(self, payload):
        self._payload = payload

    def extract(self, page):
        return self._payload


class FailingTransport:
    def extract(self, page):
        raise RuntimeError("boom-transport")


def _synth(
    observations,
    page_no=1,
    width=1000,
    height=800,
    status="PASS",
    bbox_space="ORIG",
    orientation="up",
):
    return {
        "schema": 1,
        "status": status,
        "page_no": page_no,
        "width": width,
        "height": height,
        "bbox_space": bbox_space,
        "orientation": orientation,
        "observations": observations,
    }


def _obs(text, conf, bbox):
    return {"raw_text": text, "confidence": conf, "bbox": list(bbox)}


# --- positive control: asymmetric bbox nails y-flip + original text preserved ---
def test_positive_y_flip_and_verbatim_text():
    # asymmetric box so the flip is observable (w != h)
    obs = _obs("0123.45 O0 6789", 0.91, [0.1, 0.2, 0.3, 0.4])
    page = _page(1000, 800)
    adapter = VisionResponseAdapter(FakeTransport(_synth([obs])))
    result = adapter.extract(page)
    assert isinstance(result, OcrResult)
    assert len(result.tokens) == 1
    tok = result.tokens[0]
    # exact ORIG top-left pixels, no rounding
    assert abs(tok.bbox.x - 0.1 * 1000) < 1e-6  # 100.0
    assert abs(tok.bbox.y - (1 - 0.2 - 0.4) * 800) < 1e-6  # 320.0 (NOT 0.2*800)
    assert abs(tok.bbox.width - 0.3 * 1000) < 1e-6  # 300.0
    assert abs(tok.bbox.height - 0.4 * 800) < 1e-6  # 320.0
    # naive (no-flip) would give y == 0.2*800 == 160.0 -> assert it is clearly NOT that
    assert abs(tok.bbox.y - 0.2 * 800) > 1.0
    # original text preserved, O0 NOT corrected
    assert tok.text == "0123.45 O0 6789"
    assert "O0" in tok.text
    assert tok.confidence == pytest.approx(0.91)
    # attribution + space
    assert result.provider == PROVIDER_NAME
    assert result.provider_version == PROVIDER_VERSION
    assert result.bbox_space == BBoxSpace.ORIG
    assert result.transform_ref is None
    assert result.page_no == page.page_no
    # protocol satisfied
    assert isinstance(adapter, OcrProvider)
    assert adapter.name == PROVIDER_NAME
    assert adapter.version == PROVIDER_VERSION


# --- legal edge: empty observations ---
def test_empty_observations_legal():
    page = _page()
    adapter = VisionResponseAdapter(FakeTransport(_synth([])))
    result = adapter.extract(page)
    assert isinstance(result, OcrResult)
    assert result.tokens == ()


# --- negative controls: adapter must raise (tests pass when it raises) ---
def test_illegal_status_raises():
    page = _page()
    adapter = VisionResponseAdapter(
        FakeTransport(_synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])], status="FAIL"))
    )
    with pytest.raises(VisionAdapterStatusError):
        adapter.extract(page)


def test_dimension_mismatch_raises():
    page = _page(1000, 800)
    adapter = VisionResponseAdapter(
        FakeTransport(_synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])], width=999, height=800))
    )
    with pytest.raises(VisionAdapterDimensionError):
        adapter.extract(page)


def test_bbox_out_of_bounds_raises():
    page = _page()
    adapter = VisionResponseAdapter(FakeTransport(_synth([_obs("x", 0.5, [0.8, 0.8, 0.3, 0.3])])))
    with pytest.raises(VisionAdapterBoundaryError):
        adapter.extract(page)


def test_confidence_nonfinite_or_bool_raises():
    page = _page()
    bad = _obs("x", float("nan"), [0.1, 0.1, 0.2, 0.2])
    with pytest.raises(VisionAdapterValueError):
        VisionResponseAdapter(FakeTransport(_synth([bad]))).extract(page)
    bad2 = _obs("x", True, [0.1, 0.1, 0.2, 0.2])  # bool is int subclass -> reject
    with pytest.raises(VisionAdapterTypeError):
        VisionResponseAdapter(FakeTransport(_synth([bad2]))).extract(page)


def test_invalid_bbox_type_or_value_raises():
    page = _page()
    bad = {"raw_text": "x", "confidence": 0.5, "bbox": [0.1, True, 0.2, 0.2]}
    with pytest.raises(VisionAdapterTypeError):
        VisionResponseAdapter(FakeTransport(_synth([bad]))).extract(page)
    bad2 = {"raw_text": "x", "confidence": 0.5, "bbox": [0.1, 0.1, -0.2, 0.2]}
    with pytest.raises(VisionAdapterValueError):
        VisionResponseAdapter(FakeTransport(_synth([bad2]))).extract(page)


def test_schema_not_int_or_bool_raises():
    page = _page()
    payload = _synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])])
    payload["schema"] = 1.0  # float, not int -> reject
    with pytest.raises(VisionAdapterSchemaError):
        VisionResponseAdapter(FakeTransport(payload)).extract(page)


def test_proc_space_rejected():
    page = _page()
    with pytest.raises(VisionAdapterSpaceError):
        VisionResponseAdapter(
            FakeTransport(_synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])], bbox_space="PROC"))
        ).extract(page)


def test_transport_failure_desensitized():
    page = _page()
    adapter = VisionResponseAdapter(FailingTransport())
    with pytest.raises(VisionAdapterTransportError) as excinfo:
        adapter.extract(page)
    msg = str(excinfo.value)
    # desensitized: must not embed raw text / image_ref / whole payload / original message
    assert "boom-transport" not in msg
    assert "0123" not in msg
    assert "page-1.png" not in msg
    assert excinfo.value.reason == "transport_failure"


# --- R1 contract coverage: missing fields / schema bool / orientation / page_no mismatch ---
def test_missing_observations_raises():
    page = _page()
    payload = _synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])])
    del payload["observations"]
    with pytest.raises(VisionAdapterTypeError):
        VisionResponseAdapter(FakeTransport(payload)).extract(page)


def test_schema_bool_raises():
    page = _page()
    payload = _synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])])
    payload["schema"] = True  # bool is not int -> reject
    with pytest.raises(VisionAdapterSchemaError):
        VisionResponseAdapter(FakeTransport(payload)).extract(page)


def test_orientation_not_up_rejected():
    page = _page()
    with pytest.raises(VisionAdapterSpaceError):
        VisionResponseAdapter(
            FakeTransport(_synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])], orientation="rotated"))
        ).extract(page)


def test_page_no_mismatch_raises():
    page = _page(page_no=1)
    with pytest.raises(VisionAdapterDimensionError):
        VisionResponseAdapter(
            FakeTransport(_synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])], page_no=2))
        ).extract(page)


# --- R1 contract coverage: last item illegal -> no partial result returned ---
def test_last_item_illegal_no_partial_result():
    page = _page()
    obs_list = [_obs(f"t{i}", 0.9, [0.1, 0.1, 0.2, 0.2]) for i in range(5)]
    obs_list.append(_obs("bad", 0.5, [0.8, 0.8, 0.3, 0.3]))  # last: bbox off-page
    with pytest.raises(VisionAdapterBoundaryError):
        VisionResponseAdapter(FakeTransport(_synth(obs_list))).extract(page)


# --- R1 contract coverage: fixed upper limits (reject BEFORE construction) ---
def test_observation_text_too_long_raises():
    page = _page()
    bad = _obs("A" * (MAX_TEXT_LEN + 1), 0.5, [0.1, 0.1, 0.2, 0.2])
    with pytest.raises(VisionAdapterLengthError):
        VisionResponseAdapter(FakeTransport(_synth([bad]))).extract(page)


def test_total_text_exceeded_raises():
    page = _page()
    # each ~4000 chars; 300 items => 1.2M > MAX_TOTAL_TEXT (1_000_000)
    obs_list = [_obs("B" * 4000, 0.9, [0.1, 0.1, 0.2, 0.2]) for _ in range(300)]
    with pytest.raises(VisionAdapterLengthError):
        VisionResponseAdapter(FakeTransport(_synth(obs_list))).extract(page)


def test_observations_count_exceeded_raises():
    page = _page()
    obs_list = [_obs("x", 0.9, [0.1, 0.1, 0.2, 0.2]) for _ in range(MAX_OBSERVATIONS + 1)]
    with pytest.raises(VisionAdapterLengthError):
        VisionResponseAdapter(FakeTransport(_synth(obs_list))).extract(page)


def test_text_not_str_raises():
    page = _page()
    bad = {"raw_text": 123, "confidence": 0.5, "bbox": [0.1, 0.1, 0.2, 0.2]}
    with pytest.raises(VisionAdapterTypeError):
        VisionResponseAdapter(FakeTransport(_synth([bad]))).extract(page)


# --- R1 contract coverage: huge int/float overflow -> explicit adapter exception ---
def test_confidence_overflow_raises():
    page = _page()
    bad = _obs("x", 10**400, [0.1, 0.1, 0.2, 0.2])  # float() OverflowError
    with pytest.raises(VisionAdapterValueError):
        VisionResponseAdapter(FakeTransport(_synth([bad]))).extract(page)


def test_bbox_overflow_raises():
    page = _page()
    bad = _obs("x", 0.5, [10**400, 0.1, 0.2, 0.2])  # float() OverflowError
    with pytest.raises(VisionAdapterValueError):
        VisionResponseAdapter(FakeTransport(_synth([bad]))).extract(page)


def test_confidence_inf_rejected():
    page = _page()
    bad = _obs("x", float("inf"), [0.1, 0.1, 0.2, 0.2])
    with pytest.raises(VisionAdapterValueError):
        VisionResponseAdapter(FakeTransport(_synth([bad]))).extract(page)


# --- R1 contract coverage: page strictly validated (reject bool/float) BEFORE transport ---
class CountingTransport:
    def __init__(self, payload):
        self._payload = payload
        self.calls = 0

    def extract(self, page):
        self.calls += 1
        return self._payload


def test_illegal_page_bool_rejected_before_transport():
    # bool page_no must be rejected without ever calling the transport
    page = OcrPageInput(page_no=True, image_ref="p.png", width=1000, height=800)
    adapter = VisionResponseAdapter(
        CountingTransport(_synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]))
    )
    with pytest.raises(VisionAdapterDimensionError):
        adapter.extract(page)
    assert adapter._transport.calls == 0


def test_illegal_page_float_rejected_before_transport():
    page = OcrPageInput(page_no=1, image_ref="p.png", width=1000.0, height=800)
    adapter = VisionResponseAdapter(
        CountingTransport(_synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]))
    )
    with pytest.raises(VisionAdapterDimensionError):
        adapter.extract(page)
    assert adapter._transport.calls == 0


def test_legal_page_transport_called_once_no_retry():
    page = _page()
    adapter = VisionResponseAdapter(
        CountingTransport(_synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]))
    )
    result = adapter.extract(page)
    assert isinstance(result, OcrResult)
    assert adapter._transport.calls == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
