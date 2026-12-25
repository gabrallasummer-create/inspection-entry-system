"""Contract tests for the controlled runner (pure fake runner, no real transport).

No real engine, no subprocess IO, no network, no DB. Exercises:
  * direct transport + adapter combination
  * illegal page -> zero runner calls
  * single-call semantics: legal / failure / simulated timeout
  * strict type guards (rc bool, non-bytes stdout/stderr)
  * byte caps (stdout / stderr over limit)
  * UTF-8 / JSON / top-level errors -> desensitized transport error (NOT R1 schema error)
  * valid JSON missing schema/status -> rejected by R1 (SchemaError/StatusError)
  * new-object isolation (no shared mutable cache)
  * synthetic geometry produces no real authorization
"""

from __future__ import annotations

import json
import traceback

import pytest

from src.domain.extraction.ports import OcrProvider
from src.domain.extraction.types import BBoxSpace, OcrPageInput, OcrResult
from src.infrastructure.ocr.controlled_runner import (
    ControlledTransport,
    FakeRunner,
    RunnerCancelled,
    RunnerRequest,
    RunnerResult,
    RunnerTimeout,
)
from src.infrastructure.ocr.vision_response_adapter import (
    PROVIDER_NAME,
    VisionAdapterDimensionError,
    VisionAdapterLengthError,
    VisionAdapterSchemaError,
    VisionAdapterStatusError,
    VisionAdapterTransportError,
    VisionResponseAdapter,
)


def _page(
    width: int = 1000, height: int = 800, page_no: int = 1, image_ref: str = "page-1.png"
) -> OcrPageInput:
    return OcrPageInput(page_no=page_no, image_ref=image_ref, width=width, height=height)


def _synth(
    observations: object,
    *,
    page_no: int = 1,
    width: int = 1000,
    height: int = 800,
    status: str = "PASS",
    bbox_space: str = "ORIG",
    orientation: str = "up",
) -> dict[str, object]:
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


def _obs(text: str, conf: float, bbox: list[float]) -> dict[str, object]:
    return {"raw_text": text, "confidence": conf, "bbox": list(bbox)}


def _result(payload: dict[str, object], *, rc: int = 0, stderr: bytes = b"") -> RunnerResult:
    stdout = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return RunnerResult(rc=rc, stdout=stdout, stderr=stderr)


class _CallCountRunner:
    def __init__(self) -> None:
        self.calls = 0

    def run(self, req: RunnerRequest) -> RunnerResult:
        self.calls += 1
        return _result(_synth([]))


# --- direct transport + adapter: legal synthetic -> OcrResult ---
def test_direct_transport_returns_mapping() -> None:
    page = _page()
    transport = ControlledTransport(
        FakeRunner(_result(_synth([_obs("AB12", 0.91, [0.1, 0.2, 0.3, 0.4])])))
    )
    raw = transport.extract(page)
    assert isinstance(raw, dict)
    assert raw["schema"] == 1


def test_adapter_via_transport_y_flip_and_verbatim() -> None:
    obs = _obs("0123.45 O0 6789", 0.91, [0.1, 0.2, 0.3, 0.4])
    page = _page(1000, 800)
    adapter = VisionResponseAdapter(ControlledTransport(FakeRunner(_result(_synth([obs])))))
    result = adapter.extract(page)
    assert isinstance(result, OcrResult)
    tok = result.tokens[0]
    # exact ORIG top-left pixels, y-flip applied
    assert abs(tok.bbox.y - (1 - 0.2 - 0.4) * 800) < 1e-6
    assert tok.text == "0123.45 O0 6789"
    assert result.bbox_space == BBoxSpace.ORIG
    assert isinstance(adapter, OcrProvider)


# --- illegal page -> zero runner calls ---
def test_illegal_page_zero_runner_calls() -> None:
    runner = _CallCountRunner()
    transport = ControlledTransport(runner)
    with pytest.raises(VisionAdapterDimensionError):
        transport.extract(_page(width=0))
    assert runner.calls == 0


def test_illegal_page_oversize_zero_runner_calls() -> None:
    runner = _CallCountRunner()
    transport = ControlledTransport(runner)
    with pytest.raises(VisionAdapterDimensionError):
        transport.extract(_page(width=99999))
    assert runner.calls == 0


# --- single call semantics ---
def test_legal_call_once() -> None:
    runner = _CallCountRunner()
    transport = ControlledTransport(runner)
    transport.extract(_page())
    assert runner.calls == 1


# --- rc non-zero rejected (designated M1 test; passes normally) ---
def test_rc_nonzero_rejected() -> None:
    page = _page()
    transport = ControlledTransport(
        FakeRunner(_result(_synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]), rc=1))
    )
    with pytest.raises(VisionAdapterTransportError):
        transport.extract(page)


# --- byte caps (designated M2 test; passes normally) ---
def test_stdout_length_exceeded_rejected() -> None:
    page = _page()
    payload = _synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])])
    transport = ControlledTransport(FakeRunner(_result(payload)), default_max_stdout_bytes=10)
    with pytest.raises(VisionAdapterLengthError):
        transport.extract(page)


def test_stderr_length_exceeded_rejected() -> None:
    page = _page()
    payload = _synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])])
    transport = ControlledTransport(
        FakeRunner(_result(payload, stderr=b"x" * 100)), default_max_stderr_bytes=10
    )
    with pytest.raises(VisionAdapterLengthError):
        transport.extract(page)


# --- strict type guards ---
def test_rc_bool_rejected() -> None:
    with pytest.raises(VisionAdapterTransportError):
        RunnerResult(rc=True, stdout=b"", stderr=b"")  # type: ignore[arg-type]


def test_stdout_nonbytes_rejected() -> None:
    with pytest.raises(VisionAdapterTransportError):
        RunnerResult(rc=0, stdout="not-bytes", stderr=b"")  # type: ignore[arg-type]


def test_stderr_nonbytes_rejected() -> None:
    with pytest.raises(VisionAdapterTransportError):
        RunnerResult(rc=0, stdout=b"", stderr="not-bytes")  # type: ignore[arg-type]


# --- UTF-8 / JSON / top-level errors -> transport error (normal negative controls) ---
def test_utf8_invalid_rejected() -> None:
    page = _page()
    transport = ControlledTransport(FakeRunner(RunnerResult(rc=0, stdout=b"\xff\xfe", stderr=b"")))
    with pytest.raises(VisionAdapterTransportError):
        transport.extract(page)


def test_json_invalid_rejected() -> None:
    page = _page()
    transport = ControlledTransport(
        FakeRunner(RunnerResult(rc=0, stdout=b"{not valid json", stderr=b""))
    )
    with pytest.raises(VisionAdapterTransportError):
        transport.extract(page)


def test_top_level_non_dict_rejected() -> None:
    page = _page()
    transport = ControlledTransport(FakeRunner(RunnerResult(rc=0, stdout=b"[1,2,3]", stderr=b"")))
    with pytest.raises(VisionAdapterTransportError):
        transport.extract(page)


# --- valid JSON missing schema/status -> rejected by R1 (normal negative controls) ---
def test_missing_schema_rejected_by_r1() -> None:
    page = _page()
    payload = _synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])])
    del payload["schema"]
    transport = ControlledTransport(FakeRunner(_result(payload)))
    with pytest.raises(VisionAdapterSchemaError):
        VisionResponseAdapter(transport).extract(page)


def test_status_fail_rejected_by_r1() -> None:
    page = _page()
    payload = _synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])], status="FAIL")
    transport = ControlledTransport(FakeRunner(_result(payload)))
    with pytest.raises(VisionAdapterStatusError):
        VisionResponseAdapter(transport).extract(page)


# --- simulated timeout / cancel ---
def test_simulated_timeout() -> None:
    page = _page()
    transport = ControlledTransport(FakeRunner(simulate=RunnerTimeout))
    with pytest.raises(VisionAdapterTransportError):
        transport.extract(page)


def test_simulated_cancelled() -> None:
    page = _page()
    transport = ControlledTransport(FakeRunner(simulate=RunnerCancelled))
    with pytest.raises(VisionAdapterTransportError):
        transport.extract(page)


# --- new-object isolation (no shared mutable cache) ---
def test_new_object_isolation() -> None:
    page = _page()
    transport = ControlledTransport(
        FakeRunner(_result(_synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])])))
    )
    a = transport.extract(page)
    b = transport.extract(page)
    a["_marker"] = 1
    assert "_marker" not in b


# --- synthetic geometry produces no real authorization ---
def test_synthetic_no_real_authorization() -> None:
    page = _page()
    adapter = VisionResponseAdapter(
        ControlledTransport(FakeRunner(_result(_synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])]))))
    )
    result = adapter.extract(page)
    assert isinstance(result, OcrResult)
    # attributed to the synthetic adapter only; no real provider/geometry evidence claim
    assert result.provider == PROVIDER_NAME


# --- B1: runtime result type guard (unknown / duck / subclass / field types) ---
class _UnknownResult:
    pass


class _DuckResult:
    rc = 0
    stdout = b""
    stderr = b""


class _SubResult(RunnerResult):
    pass


class _MyBytes(bytes):
    pass


def test_unknown_result_type_rejected() -> None:
    class _R:
        def run(self, req: RunnerRequest) -> object:
            return _UnknownResult()

    transport = ControlledTransport(_R())
    with pytest.raises(VisionAdapterTransportError):
        transport.extract(_page())


def test_duck_result_rejected() -> None:
    class _R:
        def run(self, req: RunnerRequest) -> object:
            return _DuckResult()

    transport = ControlledTransport(_R())
    with pytest.raises(VisionAdapterTransportError):
        transport.extract(_page())


def test_runner_result_subclass_rejected() -> None:
    class _R:
        def run(self, req: RunnerRequest) -> RunnerResult:
            return _SubResult(rc=0, stdout=b"", stderr=b"")

    transport = ControlledTransport(_R())
    with pytest.raises(VisionAdapterTransportError):
        transport.extract(_page())


def test_stdout_bytes_subclass_rejected() -> None:
    with pytest.raises(VisionAdapterTransportError):
        RunnerResult(rc=0, stdout=_MyBytes(b""), stderr=b"")  # type: ignore[arg-type]


# --- B2: runner's private error is desensitized (fixed message, from None) ---
class _SecretRunner:
    def run(self, req: RunnerRequest) -> RunnerResult:
        cause = ValueError("SECRET_CAUSE_DETAIL")
        raise VisionAdapterTransportError("transport_failure", "SECRET_MESSAGE_BODY") from cause


def test_runner_private_transport_error_desensitized() -> None:
    transport = ControlledTransport(_SecretRunner())
    with pytest.raises(VisionAdapterTransportError) as excinfo:
        transport.extract(_page())
    err = excinfo.value
    assert err.reason == "transport_failure"
    assert "SECRET_MESSAGE_BODY" not in str(err)
    assert "SECRET_CAUSE_DETAIL" not in str(err)
    tb = "".join(traceback.format_exception(type(err), err, err.__traceback__))
    assert "SECRET_MESSAGE_BODY" not in tb
    assert "SECRET_CAUSE_DETAIL" not in tb


class _PlainErrorRunner:
    def run(self, req: RunnerRequest) -> RunnerResult:
        raise RuntimeError("SECRET_PLAIN_DETAIL")


def test_runner_plain_exception_desensitized() -> None:
    transport = ControlledTransport(_PlainErrorRunner())
    with pytest.raises(VisionAdapterTransportError) as excinfo:
        transport.extract(_page())
    err = excinfo.value
    assert err.reason == "transport_failure"
    assert "SECRET_PLAIN_DETAIL" not in str(err)


class _CountFailRunner:
    def __init__(self) -> None:
        self.calls = 0

    def run(self, req: RunnerRequest) -> RunnerResult:
        self.calls += 1
        return _result(_synth([]), rc=1)


def test_nonzero_rc_single_call_no_retry() -> None:
    runner = _CountFailRunner()
    transport = ControlledTransport(runner)
    with pytest.raises(VisionAdapterTransportError):
        transport.extract(_page())
    assert runner.calls == 1


# --- B3: strict request config + page dimension guards (zero runner calls) ---
def test_timeout_huge_int_rejected() -> None:
    with pytest.raises(VisionAdapterTransportError):
        RunnerRequest(page=_page(), timeout_s=10**1000)  # type: ignore[arg-type]


def test_timeout_nan_rejected() -> None:
    with pytest.raises(VisionAdapterTransportError):
        RunnerRequest(page=_page(), timeout_s=float("nan"))  # type: ignore[arg-type]


def test_timeout_inf_rejected() -> None:
    with pytest.raises(VisionAdapterTransportError):
        RunnerRequest(page=_page(), timeout_s=float("inf"))  # type: ignore[arg-type]


def test_timeout_bool_rejected() -> None:
    with pytest.raises(VisionAdapterTransportError):
        RunnerRequest(page=_page(), timeout_s=True)  # type: ignore[arg-type]


def test_timeout_out_of_range_rejected() -> None:
    with pytest.raises(VisionAdapterTransportError):
        RunnerRequest(page=_page(), timeout_s=200.0)  # type: ignore[arg-type]


def test_max_bytes_bool_rejected() -> None:
    with pytest.raises(VisionAdapterTransportError):
        RunnerRequest(page=_page(), max_stdout_bytes=True)  # type: ignore[arg-type]


def test_page_bool_dimension_zero_calls() -> None:
    runner = _CallCountRunner()
    transport = ControlledTransport(runner)
    with pytest.raises(VisionAdapterDimensionError):
        transport.extract(_page(width=True))  # type: ignore[arg-type]
    assert runner.calls == 0


def test_page_float_dimension_zero_calls() -> None:
    runner = _CallCountRunner()
    transport = ControlledTransport(runner)
    with pytest.raises(VisionAdapterDimensionError):
        transport.extract(_page(width=1000.5))  # type: ignore[arg-type]
    assert runner.calls == 0


def test_deep_nested_json_rejected() -> None:
    page = _page()
    nested = b"[" * 20000 + b"]" * 20000
    transport = ControlledTransport(FakeRunner(RunnerResult(rc=0, stdout=nested, stderr=b"")))
    with pytest.raises(VisionAdapterTransportError):
        transport.extract(page)


def test_missing_status_rejected_by_r1() -> None:
    page = _page()
    payload = _synth([_obs("x", 0.5, [0.1, 0.1, 0.2, 0.2])])
    del payload["status"]
    transport = ControlledTransport(FakeRunner(_result(payload)))
    with pytest.raises(VisionAdapterStatusError):
        VisionResponseAdapter(transport).extract(page)


# --- B2 residual: FakeRunner.simulate runtime identity restriction ---
class _SubTimeout(RunnerTimeout):
    pass


class _SpoofMeta(type):
    def __eq__(cls, other: object) -> bool:
        return True  # attempts to impersonate via equality membership

    def __hash__(cls) -> int:
        return 0


class _Spoof(metaclass=_SpoofMeta):
    pass


def test_simulate_plain_exception_type_rejected() -> None:
    with pytest.raises(VisionAdapterTransportError):
        FakeRunner(simulate=Exception)  # type: ignore[arg-type]


def test_simulate_subclass_rejected() -> None:
    # a RunnerTimeout subclass is type-valid but rejected by identity at runtime
    with pytest.raises(VisionAdapterTransportError):
        FakeRunner(simulate=_SubTimeout)


def test_simulate_eq_spoof_rejected() -> None:
    # __eq__/__hash__ spoofing cannot defeat identity (``is``) restriction
    with pytest.raises(VisionAdapterTransportError):
        FakeRunner(simulate=_Spoof)  # type: ignore[arg-type]


def test_simulate_callable_rejected_no_side_effect() -> None:
    called = {"n": 0}

    def _factory() -> object:
        called["n"] += 1
        return RuntimeError()

    with pytest.raises(VisionAdapterTransportError):
        FakeRunner(simulate=_factory)  # type: ignore[arg-type]
    assert called["n"] == 0  # constructor/factory never executed


def test_simulate_legal_two_still_work() -> None:
    # the two fixed classes are accepted and still raise their fixed exception
    with pytest.raises(RunnerTimeout):
        FakeRunner(simulate=RunnerTimeout).run(RunnerRequest(page=_page()))
    with pytest.raises(RunnerCancelled):
        FakeRunner(simulate=RunnerCancelled).run(RunnerRequest(page=_page()))
