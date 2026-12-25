"""Contract tests for the pure probe-response normalizer (offline synthetic only).

No Vision, no real samples, no DB, no network. Exercises the reshape from a *raw
probe-shaped* response (as emitted by the local probe in recognize mode: lacks
bbox_space/page_no, orientation descriptive) into an R1 OcrResult via
``normalize_vision_probe_response``:

  * positive control: asymmetric bbox nails the y-flip and original text preserved
  * legal edge: empty observations + evidence -> empty tokens, no exception
  * geometric guard: evidence None / wrong source / blank fixture id / int-truthy
    asserts / duck object -> VisionAdapterSpaceError (unproven ORIG/up)
  * pass-through failures preserved (status FAIL, schema bool, missing schema,
    non-list observations, non-mapping raw, dimension mismatch, off-page bbox,
    bool/out-of-range confidence) -> never washed into success
"""

import pytest

from src.domain.extraction.types import BBoxSpace, OcrPageInput, OcrResult
from src.infrastructure.ocr.vision_probe_normalizer import (
    GeometryEvidence,
    normalize_vision_probe_response,
)
from src.infrastructure.ocr.vision_response_adapter import (
    VisionAdapterBoundaryError,
    VisionAdapterDimensionError,
    VisionAdapterSchemaError,
    VisionAdapterSpaceError,
    VisionAdapterStatusError,
    VisionAdapterTypeError,
    VisionAdapterValueError,
)


def _page(width=1000, height=800, page_no=1, image_ref="page-1.png"):
    return OcrPageInput(page_no=page_no, image_ref=image_ref, width=width, height=height)


def _evidence(*, source="synthetic_fixture", fixture_id="fx-001", orig=True, up=True):
    return GeometryEvidence(source=source, fixture_id=fixture_id, asserts_orig=orig, asserts_up=up)


def _probe_raw(
    observations,
    width=1000,
    height=800,
    status="PASS",
    schema=1,
    orientation="up; pre-oriented pixels only",
):
    # Raw probe-shaped: lacks bbox_space/page_no; orientation is descriptive.
    return {
        "schema": schema,
        "status": status,
        "width": width,
        "height": height,
        "orientation": orientation,
        "observations": observations,
    }


def _obs(text, conf, bbox):
    return {"raw_text": text, "confidence": conf, "bbox": list(bbox)}


# --- positive control: raw probe shape -> OcrResult, text preserved, y-flip ---
def test_probe_shape_to_ocr_result_y_flip_and_text():
    obs = _obs("0123.45 O0 6789", 0.91, [0.1, 0.2, 0.3, 0.4])  # w != h so flip shows
    page = _page(1000, 800)
    result = normalize_vision_probe_response(_probe_raw([obs]), page, evidence=_evidence())
    assert isinstance(result, OcrResult)
    assert len(result.tokens) == 1
    tok = result.tokens[0]
    # exact ORIG top-left pixels, no rounding
    assert abs(tok.bbox.x - 0.1 * 1000) < 1e-6
    assert abs(tok.bbox.y - (1 - 0.2 - 0.4) * 800) < 1e-6  # 320.0, NOT 0.2*800
    assert abs(tok.bbox.width - 0.3 * 1000) < 1e-6
    assert abs(tok.bbox.height - 0.4 * 800) < 1e-6
    # naive (no-flip) would give y == 0.2*800 == 160.0 -> assert clearly NOT that
    assert abs(tok.bbox.y - 0.2 * 800) > 1.0
    # original text preserved (O0 NOT corrected)
    assert tok.text == "0123.45 O0 6789"
    assert tok.confidence == pytest.approx(0.91)
    # attribution + space
    assert result.bbox_space == BBoxSpace.ORIG
    assert result.page_no == page.page_no


# --- legal edge: empty observations + evidence -> empty tokens, no exception ---
def test_blank_observations_legal_with_evidence():
    page = _page()
    result = normalize_vision_probe_response(_probe_raw([]), page, evidence=_evidence())
    assert isinstance(result, OcrResult)
    assert result.tokens == ()


# --- geometric guard: evidence None -> SpaceError (unproven ORIG/up) ---
# This is the DESIGNATED test that must go RED under mutation M1.
def test_evidence_none_rejected():
    page = _page()
    with pytest.raises(VisionAdapterSpaceError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]), page, evidence=None
        )


# --- geometric guard: type is GeometryEvidence but not established -> SpaceError ---
def test_evidence_wrong_source_rejected():
    page = _page()
    with pytest.raises(VisionAdapterSpaceError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]),
            page,
            evidence=_evidence(source="production"),
        )


def test_evidence_blank_fixture_id_rejected():
    page = _page()
    with pytest.raises(VisionAdapterSpaceError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]),
            page,
            evidence=_evidence(fixture_id="   "),
        )


def test_evidence_int_truthy_asserts_rejected():
    page = _page()
    # asserts_orig = 1 (integer truthy) must be rejected by ``is True``.
    bad = GeometryEvidence(
        source="synthetic_fixture",
        fixture_id="fx",
        asserts_orig=1,
        asserts_up=True,
    )  # type: ignore[arg-type]
    with pytest.raises(VisionAdapterSpaceError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]), page, evidence=bad
        )


# --- type guard: duck object exposing establishes() but not GeometryEvidence ---
def test_duck_evidence_rejected():
    page = _page()

    class Duck:
        source = "synthetic_fixture"
        fixture_id = "fx"
        asserts_orig = True
        asserts_up = True

        def establishes_original_and_upright(self) -> bool:
            return True

    with pytest.raises(VisionAdapterSpaceError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]),
            page,
            evidence=Duck(),  # type: ignore[arg-type]
        )


# --- B1 strict str typing: non-str source/fixture_id (incl. custom __eq__) rejected ---
class _EqTrue:
    # A non-str object whose __eq__ returns True; must NOT satisfy the source check.
    def __eq__(self, other):  # pragma: no cover - defensive branch never reached
        return True

    def __hash__(self):
        return 0


class _EqRaise:
    # A non-str object whose __eq__ raises; must NOT leak (short-circuited by type check).
    def __eq__(self, other):  # pragma: no cover - defensive branch never reached
        raise RuntimeError("leaked")

    def __hash__(self):
        return 0


@pytest.mark.parametrize(
    "bad_source",
    [
        1,  # int
        b"synthetic_fixture",  # bytes
        True,  # bool (non-str)
        _EqTrue(),  # custom __eq__ -> True
        _EqRaise(),  # custom __eq__ -> raises
    ],
)
def test_evidence_source_non_str_rejected(bad_source):
    page = _page()
    ev = GeometryEvidence(  # type: ignore[arg-type]
        source=bad_source, fixture_id="fx", asserts_orig=True, asserts_up=True
    )
    with pytest.raises(VisionAdapterSpaceError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]), page, evidence=ev
        )


@pytest.mark.parametrize(
    "bad_fixture_id",
    [1, b"fx", True, _EqTrue(), _EqRaise()],
)
def test_evidence_fixture_id_non_str_rejected(bad_fixture_id):
    page = _page()
    ev = GeometryEvidence(  # type: ignore[arg-type]
        source="synthetic_fixture", fixture_id=bad_fixture_id, asserts_orig=True, asserts_up=True
    )
    with pytest.raises(VisionAdapterSpaceError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]), page, evidence=ev
        )


# --- B1: evidence subclass rejected (type(evidence) is GeometryEvidence, not subclass) ---
def test_evidence_subclass_rejected():
    page = _page()

    class _SubEvidence(GeometryEvidence):
        pass

    ev = _SubEvidence(
        source="synthetic_fixture", fixture_id="fx", asserts_orig=True, asserts_up=True
    )
    with pytest.raises(VisionAdapterSpaceError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]), page, evidence=ev
        )


# --- B1: asserts_up integer truthy rejected (mirror of asserts_orig) ---
def test_evidence_asserts_up_int_truthy_rejected():
    page = _page()
    bad = GeometryEvidence(  # type: ignore[arg-type]
        source="synthetic_fixture", fixture_id="fx", asserts_orig=True, asserts_up=1
    )
    with pytest.raises(VisionAdapterSpaceError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]), page, evidence=bad
        )


# --- B1: status missing preserved (not washed into success) ---
def test_probe_status_missing_rejected():
    page = _page()
    raw = _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])])
    del raw["status"]
    with pytest.raises(VisionAdapterStatusError):
        normalize_vision_probe_response(raw, page, evidence=_evidence())


# --- B1: exception message/cause desensitization (no raw text/payload leak) ---
def test_space_error_message_not_leak_raw():
    page = _page()
    raw = _probe_raw([_obs("SECRET_PAYLOAD_9Z", 0.5, [0.1, 0.1, 0.2, 0.2])])
    with pytest.raises(VisionAdapterSpaceError) as exc:
        normalize_vision_probe_response(raw, page, evidence=None)
    assert "SECRET_PAYLOAD_9Z" not in str(exc.value)
    assert exc.value.__cause__ is None


def test_type_error_message_not_leak_raw():
    page = _page()
    with pytest.raises(VisionAdapterTypeError) as exc:
        normalize_vision_probe_response(  # type: ignore[arg-type]
            ["not", "a", "mapping"], page, evidence=_evidence()
        )
    assert str(exc.value) == "vision adapter: raw must be a mapping"


# --- pass-through failures preserved (NOT washed into success) ---
def test_probe_status_fail_preserved():
    page = _page()
    with pytest.raises(VisionAdapterStatusError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])], status="FAIL"),
            page,
            evidence=_evidence(),
        )


def test_probe_schema_bool_rejected():
    page = _page()
    with pytest.raises(VisionAdapterSchemaError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])], schema=True),
            page,
            evidence=_evidence(),
        )


def test_probe_schema_missing_rejected():
    page = _page()
    raw = _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])])
    del raw["schema"]
    with pytest.raises(VisionAdapterSchemaError):
        normalize_vision_probe_response(raw, page, evidence=_evidence())


def test_probe_observations_none_rejected():
    page = _page()
    raw = _probe_raw([])
    raw["observations"] = None
    with pytest.raises(VisionAdapterTypeError):
        normalize_vision_probe_response(raw, page, evidence=_evidence())


def test_probe_observations_dict_rejected():
    page = _page()
    raw = _probe_raw([])
    raw["observations"] = {"raw_text": "x"}
    with pytest.raises(VisionAdapterTypeError):
        normalize_vision_probe_response(raw, page, evidence=_evidence())


def test_probe_observations_string_rejected():
    page = _page()
    raw = _probe_raw([])
    raw["observations"] = "x"
    with pytest.raises(VisionAdapterTypeError):
        normalize_vision_probe_response(raw, page, evidence=_evidence())


def test_raw_not_mapping_rejected():
    page = _page()
    with pytest.raises(VisionAdapterTypeError):
        normalize_vision_probe_response(
            ["not", "a", "mapping"],
            page,
            evidence=_evidence(),  # type: ignore[arg-type]
        )


def test_probe_dimension_mismatch_rejected():
    page = _page(1000, 800)
    with pytest.raises(VisionAdapterDimensionError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])], width=999),
            page,
            evidence=_evidence(),
        )


def test_probe_bbox_off_page_rejected():
    page = _page()
    with pytest.raises(VisionAdapterBoundaryError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 0.5, [0.8, 0.8, 0.3, 0.3])]), page, evidence=_evidence()
        )


def test_probe_confidence_bool_rejected():
    page = _page()
    with pytest.raises(VisionAdapterTypeError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", True, [0.1, 0.1, 0.2, 0.2])]),  # bool is int subclass
            page,
            evidence=_evidence(),
        )


def test_probe_confidence_out_of_range_rejected():
    page = _page()
    with pytest.raises(VisionAdapterValueError):
        normalize_vision_probe_response(
            _probe_raw([_obs("x", 1.5, [0.1, 0.1, 0.2, 0.2])]), page, evidence=_evidence()
        )
