"""Controlled runner: injectable ``Runner`` protocol, pure ``FakeRunner``, ``ControlledTransport``.

Implements the R4 contract v1.1 + Codex implementation interpretation v1.

This module does **not** implement a real subprocess runner. ``FakeRunner`` is a pure,
deterministic, synthetic source of an R1-compliant normalized response; it performs no
real engine call, no file IO, and no wall-clock timeout verification. The real transport
is a separate, not-yet-approved batch.

Design invariants (per interpretation v1):
  * ``ControlledTransport.extract`` validates the page *before* any runner call, so an
    illegal page triggers zero runner invocations.
  * ``RunnerRequest`` / ``RunnerResult`` type guards run before call/parse; ``bool`` is
    rejected where ``int``/``bytes`` is required; construction errors never embed the
    offending value in the message or ``__cause__``.
  * Output type / rc / two byte caps are checked *before* UTF-8 decode and JSON parse;
    parse errors (including ``RecursionError``) are desensitized (``from None``).
  * Simulated timeout/cancel raise fixed module exceptions mapped to ``transport_failure``
    with ``from None``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from src.domain.extraction.types import OcrPageInput
from src.infrastructure.ocr.vision_response_adapter import (
    MAX_PAGE_DIM,
    MAX_TOTAL_PIXELS,
    VisionAdapterDimensionError,
    VisionAdapterLengthError,
    VisionAdapterTransportError,
)

# --- strict configuration bounds (prevent budget bypass) ---
_MIN_TIMEOUT_S = 0.0  # exclusive
_MAX_TIMEOUT_S = 120.0
_MIN_BYTES = 1
_MAX_BYTES = 2_000_000


class RunnerTimeout(Exception):
    """Fixed simulated transport timeout (no real wall-clock verification)."""


class RunnerCancelled(Exception):
    """Fixed simulated transport cancellation (no real cleanup proof)."""


def _fail(msg: str) -> VisionAdapterTransportError:
    # Generic desensitized transport error; never embeds offending values.
    return VisionAdapterTransportError("transport_failure", msg)


def _check_result(res: object) -> RunnerResult:
    # B1: exact type guard BEFORE any attribute access on an injected result.
    # Reject duck types, RunnerResult subclasses, and unknown objects; require
    # exact builtin int / bytes for the fields (no bool, no subclasses).
    if type(res) is not RunnerResult:
        raise _fail("runner: result must be RunnerResult")
    if type(res.rc) is not int:
        raise _fail("runner: result rc must be int")
    if type(res.stdout) is not bytes:
        raise _fail("runner: result stdout must be bytes")
    if type(res.stderr) is not bytes:
        raise _fail("runner: result stderr must be bytes")
    return res


@dataclass(frozen=True)
class RunnerRequest:
    page: OcrPageInput
    timeout_s: float = 120.0
    max_stdout_bytes: int = 2_000_000
    max_stderr_bytes: int = 2_000_000

    def __post_init__(self) -> None:
        t = self.timeout_s
        # B3: strict builtin int/float (reject bool/subclass); overflow desensitized.
        if type(t) is not int and type(t) is not float:
            raise _fail("runner request: timeout must be a finite number")
        try:
            if not math.isfinite(t) or t <= _MIN_TIMEOUT_S or t > _MAX_TIMEOUT_S:
                raise _fail("runner request: timeout out of range")
        except OverflowError:
            raise _fail("runner request: timeout out of range") from None
        for name, val in (
            ("max_stdout_bytes", self.max_stdout_bytes),
            ("max_stderr_bytes", self.max_stderr_bytes),
        ):
            if type(val) is not int:
                raise _fail(f"runner request: {name} must be int")
            if val < _MIN_BYTES or val > _MAX_BYTES:
                raise _fail(f"runner request: {name} out of range")


@dataclass(frozen=True)
class RunnerResult:
    rc: int
    stdout: bytes
    stderr: bytes

    def __post_init__(self) -> None:
        # B1: strict builtin int / bytes (reject bool/subclass).
        if type(self.rc) is not int:
            raise _fail("runner result: rc must be int")
        if type(self.stdout) is not bytes:
            raise _fail("runner result: stdout must be bytes")
        if type(self.stderr) is not bytes:
            raise _fail("runner result: stderr must be bytes")


@runtime_checkable
class Runner(Protocol):
    def run(self, req: RunnerRequest) -> RunnerResult: ...


class FakeRunner:
    """Pure synthetic runner: returns a prebuilt immutable ``RunnerResult`` or a fixed simulation.

    Performs no IO and no real engine call. The successful normalized JSON payload is
    supplied by the caller from a same-source synthetic fixture and must already be
    R1-compliant. This runner NEVER produces a real probe original or real geometry proof.
    """

    def __init__(
        self,
        result: RunnerResult | None = None,
        *,
        simulate: type[RunnerTimeout] | type[RunnerCancelled] | None = None,
    ) -> None:
        # Runtime identity restriction (fixed two simulation classes only). ``is``
        # identity is used, never set/equality membership, so a crafted __eq__/__hash__
        # cannot smuggle a foreign class through; any unknown class/callable is
        # rejected here, before its constructor could ever be executed in ``run``.
        if (
            simulate is not None
            and simulate is not RunnerTimeout
            and simulate is not RunnerCancelled
        ):
            raise _fail("fake runner: simulate must be None/RunnerTimeout/RunnerCancelled")
        self._result = result
        self._simulate = simulate

    def run(self, req: RunnerRequest) -> RunnerResult:
        if self._simulate is not None:
            raise self._simulate()
        if self._result is None:
            raise _fail("fake runner: no result configured")
        return self._result


def _validate_page(page: OcrPageInput) -> None:
    """Strict page validation *before* any runner call (mirrors R1's gate)."""
    for name, val in (
        ("page_no", page.page_no),
        ("width", page.width),
        ("height", page.height),
    ):
        if isinstance(val, bool) or not isinstance(val, int):
            raise VisionAdapterDimensionError(
                "dimension_mismatch", f"vision adapter: page.{name} must be a positive int"
            )
        if val <= 0:
            raise VisionAdapterDimensionError(
                "dimension_mismatch", f"vision adapter: page.{name} must be > 0"
            )
    if page.width > MAX_PAGE_DIM or page.height > MAX_PAGE_DIM:
        raise VisionAdapterDimensionError(
            "dimension_mismatch", "vision adapter: page dimensions exceed limit"
        )
    if page.width * page.height > MAX_TOTAL_PIXELS:
        raise VisionAdapterDimensionError(
            "dimension_mismatch", "vision adapter: page total pixels exceed limit"
        )


class ControlledTransport:
    """``OcrTransport`` implementation that drives an injected ``Runner``.

    Responsibilities (per interpretation v1):
      * validate the page strictly *before* calling the runner (illegal page -> 0 calls);
      * call the runner exactly once (no retries);
      * map fixed simulated exceptions to ``transport_failure`` with ``from None``;
      * check rc and two byte caps *before* decoding/parsing;
      * return a fresh mapping for R1 to validate (schema/status errors stay R1's job).
    """

    def __init__(
        self,
        runner: Runner,
        *,
        default_timeout_s: float = 120.0,
        default_max_stdout_bytes: int = 2_000_000,
        default_max_stderr_bytes: int = 2_000_000,
    ) -> None:
        self._runner = runner
        self._default_timeout_s = default_timeout_s
        self._default_max_stdout_bytes = default_max_stdout_bytes
        self._default_max_stderr_bytes = default_max_stderr_bytes

    def extract(self, page: OcrPageInput) -> Mapping[str, object]:
        _validate_page(page)  # illegal page -> raise, zero runner calls
        req = RunnerRequest(
            page=page,
            timeout_s=self._default_timeout_s,
            max_stdout_bytes=self._default_max_stdout_bytes,
            max_stderr_bytes=self._default_max_stderr_bytes,
        )
        res = self._run_once(req)
        if res.rc != 0:
            raise _fail("runner: non-zero exit status")
        if len(res.stdout) > req.max_stdout_bytes:
            raise VisionAdapterLengthError("length_exceeded", "runner: stdout exceeds limit")
        if len(res.stderr) > req.max_stderr_bytes:
            raise VisionAdapterLengthError("length_exceeded", "runner: stderr exceeds limit")
        try:
            text = res.stdout.decode("utf-8")
        except UnicodeDecodeError:
            raise _fail("runner: stdout is not valid utf-8") from None
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, RecursionError):
            raise _fail("runner: stdout is not valid json") from None
        if not isinstance(parsed, dict):
            raise _fail("runner: payload is not a mapping")
        return parsed  # fresh object per call; no shared mutable cache

    def _run_once(self, req: RunnerRequest) -> RunnerResult:
        # B2: every runner-originated exception (including a private TransportError
        # message/cause) is uniformly re-raised as a fixed desensitized error with
        # ``from None``. BaseException (e.g. KeyboardInterrupt) is never swallowed.
        try:
            res = self._runner.run(req)
        except Exception:
            raise _fail("runner: unexpected failure") from None
        return _check_result(res)
