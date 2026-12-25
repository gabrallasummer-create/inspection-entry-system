"""Contract tests for the real-runner controlled subprocess execution (R5-A).

No real Apple Vision / Swift / probe. The injected entry is a FIXED audited Python
stub (source pinned by sha256, mode 0600, enforced by the runner's entry allowlist).
Timeout-cancel timing, fail-closed cleanup gating, and boundary behaviour are tested
with an injectable monotonic clock + fake process handle / fake (stateful) census, so
NO real /bin/ps is launched by these tests (the cleanup census goes through the same
injectable ``census`` seam as the operational census). The real-subprocess tests are
budget-gated and are NOT run while the honest process budget is exhausted.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import tempfile
import traceback

import pytest

from src.domain.extraction.types import OcrPageInput
from src.infrastructure.ocr.controlled_runner import ControlledTransport, RunnerRequest
from src.infrastructure.ocr.vision_geometry import (
    GenerationRecord,
    controlled_generate_text_png,
)
from src.infrastructure.ocr.vision_probe_runner import (
    ControlRecord,
    GroupCensus,
    RunnerConfig,
    SignalStatus,
    VisionProbeRunner,
)
from src.infrastructure.ocr.vision_response_adapter import (
    VisionAdapterTransportError,
    VisionResponseAdapter,
)

STUB_SOURCE = """import json, os, struct, subprocess, sys, time
ALLOWED = ("recognize", "sleep", "flood", "fail", "hold-pipe")
def _root():
    r = os.environ.get("OCR_PROBE_ROOT")
    if not r:
        sys.stderr.write("NO_ROOT\\n"); sys.exit(2)
    return r
def _mode():
    forced = os.environ.get("OCR_STUB_FORCE_MODE")
    if forced in ALLOWED:
        return forced
    mp = os.path.join(_root(), "stub_mode")
    if os.path.exists(mp):
        with open(mp) as f:
            m = f.read().strip()
        if m in ALLOWED:
            return m
    a = sys.argv[1] if len(sys.argv) > 1 else ""
    return a if a in ALLOWED else "recognize"
def _png_size():
    with open(os.path.join(_root(), "text.png"), "rb") as f:
        d = f.read()
    return struct.unpack(">II", d[16:24])
def _main():
    m = _mode()
    if m == "sleep":
        time.sleep(30); sys.exit(0)
    if m == "flood":
        while True:
            sys.stdout.buffer.write(b"A" * 65536); sys.stdout.buffer.flush()
    if m == "fail":
        sys.stderr.write("SECRET_STUB_STDERR\\n"); sys.stderr.flush()
        bad = {"schema": 1, "status": "FAIL", "code": "STUB",
               "message": "SECRET_STUB_MESSAGE"}
        sys.stdout.write(json.dumps(bad))
        sys.stdout.flush(); sys.exit(1)
    if m == "hold-pipe":
        child = [sys.executable, __file__, "sleep", "text", "raw"]
        subprocess.Popen(child, env=dict(os.environ, OCR_STUB_FORCE_MODE="sleep"))
        sys.exit(0)
    w, h = _png_size()
    obs = [{"raw_text": "AB12", "confidence": 0.9, "bbox": [0.1, 0.2, 0.3, 0.4]}]
    good = {"schema": 1, "status": "PASS", "width": w, "height": h,
            "observations": obs}
    sys.stdout.write(json.dumps(good))
    sys.stdout.flush(); sys.exit(0)
_main()
"""

PINNED_STUB_SHA256 = hashlib.sha256(STUB_SOURCE.encode("utf-8")).hexdigest()

_PER_CAP = {"stub": 8, "helper": 12, "child": 2}


class _BudgetExceeded(BaseException):
    """Hard stop; not swallowed by the runner's ``except Exception``."""


class _BudgetLedger:
    def __init__(self) -> None:
        self.budget_path = os.environ.get("R5A_BUDGET_PATH")
        self.counts_path = os.environ.get("R5A_COUNTS_PATH")
        self.fail_path = os.environ.get("R5A_FAIL_PATH")
        self.per = {"stub": 0, "helper": 0, "child": 0}
        if self.budget_path:
            if not os.path.exists(self.budget_path):
                raise RuntimeError("R5A_BUDGET_FILE_MISSING")
            with open(self.budget_path, encoding="utf-8") as handle:
                self.remaining = json.load(handle)
        else:
            self.remaining = None

    def _log_fail(self, msg: str) -> None:
        if self.fail_path:
            with open(self.fail_path, "a", encoding="utf-8") as handle:
                handle.write(msg + "\n")

    def _spend(self, key: str, n: int = 1) -> None:
        if self.per[key] + n > _PER_CAP[key]:
            self._log_fail(f"PER_CAP_{key}_per_{self.per[key]}_need_{n}")
            raise _BudgetExceeded(f"per-call cap {key}")
        if self.remaining is not None:
            if self.remaining[key] < n:
                self._log_fail(f"CUM_CAP_{key}_rem_{self.remaining[key]}_need_{n}")
                raise _BudgetExceeded(f"cumulative cap {key}")
            self.remaining[key] -= n
            with open(self.budget_path, "w", encoding="utf-8") as handle:
                json.dump(self.remaining, handle)
        self.per[key] += n

    def record_stub(self) -> None:
        self._spend("stub")

    def record_helper(self) -> None:
        self._spend("helper")

    def record_child(self, count: int) -> None:
        if count > 0:
            self._spend("child", count)

    def dump(self) -> None:
        if self.counts_path:
            with open(self.counts_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(self.per) + "\n")


_LEDGER: _BudgetLedger | None = None


def _ledger() -> _BudgetLedger:
    global _LEDGER
    if _LEDGER is None:
        _LEDGER = _BudgetLedger()
    return _LEDGER


@pytest.fixture(scope="session", autouse=True)
def _session_ledger():
    led = _ledger()
    yield led
    led.dump()


@pytest.fixture(scope="session")
def stub_path() -> str:
    directory = tempfile.mkdtemp(prefix="r5a-stubsrc-")
    path = os.path.join(directory, "fake_probe.py")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(STUB_SOURCE)
    os.chmod(path, 0o600)  # B4: audited script must be mode 0600
    with open(path, "rb") as handle:
        assert hashlib.sha256(handle.read()).hexdigest() == PINNED_STUB_SHA256
    yield path


def _fixed() -> tuple[bytes, GenerationRecord]:
    return controlled_generate_text_png()


def _config(**overrides: object) -> RunnerConfig:
    base: dict[str, object] = {
        "recognition_seconds": 2.0,
        "global_seconds": 6.5,
        "term_grace_seconds": 2.0,
        "drain_seconds": 0.5,
        "poll_seconds": 0.1,
        "raw_output_bytes": 65536,
        "normalized_output_bytes": 65536,
        "max_input_bytes": 1_000_000,
        "root_bytes": 10 * 1024 * 1024,
        "launch_limit": 8,
        "perform_limit": 1,
    }
    base.update(overrides)
    return RunnerConfig(**base)  # type: ignore[arg-type]


def _page(record: GenerationRecord) -> OcrPageInput:
    return OcrPageInput(page_no=1, image_ref="page-1.png", width=record.width, height=record.height)


def _sys_executable() -> str:
    import sys

    return sys.executable


def _input_source(mode: str, *, tamper: bool = False):
    def source(req: RunnerRequest, root: object):
        png, _record = _fixed()
        return (png + b"x") if tamper else png, mode

    return source


def _fixed_interp() -> str:
    return os.path.realpath(_sys_executable())


def _real_runner(
    mode: str,
    stub: str,
    *,
    config: RunnerConfig,
    tamper: bool = False,
    entry_sha256: str = PINNED_STUB_SHA256,
    ledger: object = None,
    interpreter_realpath: str | None = None,
) -> VisionProbeRunner:
    return VisionProbeRunner(
        entry_argv_prefix=(_sys_executable(), stub),
        entry_sha256=entry_sha256,
        interpreter_realpath=(
            interpreter_realpath if interpreter_realpath is not None else _fixed_interp()
        ),
        config=config,
        input_source=_input_source(mode, tamper=tamper),
        controlled_root_prefix="r5a-stub-",
        ledger=ledger,  # type: ignore[arg-type]
    )


# --- config strictness (NaN / bool / perform_limit) ---
def test_config_rejects_nan_and_bool() -> None:
    with pytest.raises(VisionAdapterTransportError):
        _config(recognition_seconds=float("nan"))
    with pytest.raises(VisionAdapterTransportError):
        _config(poll_seconds=True)  # type: ignore[arg-type]


def test_perform_limit_zero_allowed() -> None:
    cfg = _config(perform_limit=0)
    assert cfg.perform_limit == 0


def test_perform_limit_negative_rejected() -> None:
    with pytest.raises(VisionAdapterTransportError):
        _config(perform_limit=-1)


# --- real subprocess (fixed audited stub); BUDGET-GATED, not run while exhausted ---
def test_legal_recognize_integration_single_flip(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    runner = _real_runner("recognize", stub_path, config=_config(), ledger=_ledger())
    result = VisionResponseAdapter(ControlledTransport(runner)).extract(page)
    tok = result.tokens[0]
    w = float(page.width)
    h = float(page.height)
    assert tok.text == "AB12"
    assert tok.bbox.x == pytest.approx(0.1 * w)
    assert tok.bbox.y == pytest.approx((1.0 - 0.2 - 0.4) * h)


def test_nonzero_rc_rejected_and_desensitized(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    runner = _real_runner("fail", stub_path, config=_config(), ledger=_ledger())
    with pytest.raises(VisionAdapterTransportError) as excinfo:
        runner.run(RunnerRequest(page=page))
    err = excinfo.value
    tb = "".join(traceback.format_exception(type(err), err, err.__traceback__))
    assert "SECRET" not in str(err) and "SECRET" not in tb


def test_output_cap_rejected(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    runner = _real_runner(
        "flood", stub_path, config=_config(raw_output_bytes=65536), ledger=_ledger()
    )
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))


def test_recognize_timeout_real_sleep_positive(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    runner = _real_runner(
        "sleep", stub_path, config=_config(recognition_seconds=1.0), ledger=_ledger()
    )
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))


def test_input_identity_rejected_before_spawn(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    led = _ledger()
    before = dict(led.per)
    runner = _real_runner("recognize", stub_path, config=_config(), tamper=True, ledger=led)
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))
    assert led.per["stub"] == before["stub"]


def test_entry_hash_mismatch_rejected_before_spawn(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    led = _ledger()
    before = dict(led.per)
    runner = _real_runner(
        "recognize", stub_path, config=_config(), entry_sha256="0" * 64, ledger=led
    )
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))
    assert led.per["stub"] == before["stub"]


def test_drain_descendant_census_counts_and_stops(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    led = _ledger()
    before = led.per["child"]
    runner = _real_runner(
        "hold-pipe", stub_path, config=_config(recognition_seconds=1.0), ledger=led
    )
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))
    assert led.per["child"] >= before + 1


# --- fake-handle boundary tests (0 real subprocess; cleanup census via fake seam) ---
class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeHandle:
    def __init__(self, *, exits, rc=0, out=b"", err=b"", wait_timeout=False, pid=424242):
        self._exits = exits
        self._rc = rc
        self._out = out
        self._err = err
        self._out_sent = False
        self._err_sent = False
        self.signals: list[int] = []
        self.pid = pid
        self._wait_timeout = wait_timeout

    def poll(self):
        return self._rc if self._exits else None

    def wait(self, timeout):
        if self._wait_timeout:
            raise subprocess.TimeoutExpired("fake", timeout)
        return self._rc

    def read_available(self):
        if self._out_sent and self._err_sent:
            return b"", b""
        o, e = self._out, self._err
        self._out_sent = True
        self._err_sent = True
        return o, e

    def eof(self):
        return self._exits and self._out_sent and self._err_sent

    def signal_group(self, pgid, sig):
        self.signals.append(sig)
        return SignalStatus(sent=True, errno=None)

    def close(self):
        return None


class _RaisingHandle(_FakeHandle):
    def read_available(self):
        raise RuntimeError("injected-read-failure")


class _WaitSeqHandle(_FakeHandle):
    def __init__(self, *, wait_seq, **kw):
        super().__init__(**kw)
        self._wait_seq = list(wait_seq)
        self._wi = 0

    def wait(self, timeout):
        outcome = self._wait_seq[min(self._wi, len(self._wait_seq) - 1)]
        self._wi += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class _CloseRaisingHandle(_FakeHandle):
    def close(self):
        raise RuntimeError("injected-close-failure")


class _SeqCensus:
    def __init__(self, results):
        self._results = list(results)
        self._i = 0

    def __call__(self, pgid):
        res = self._results[min(self._i, len(self._results) - 1)]
        self._i += 1
        return res


class _RaisingCensus:
    def __init__(self, exc):
        self._exc = exc

    def __call__(self, pgid):
        raise self._exc


def _recognize_json(record: GenerationRecord) -> bytes:
    return json.dumps(
        {
            "schema": 1,
            "status": "PASS",
            "width": record.width,
            "height": record.height,
            "observations": [{"raw_text": "AB12", "confidence": 0.9, "bbox": [0.1, 0.2, 0.3, 0.4]}],
        }
    ).encode("utf-8")


def _fake_runner(
    stub,
    *,
    config=None,
    spawner=None,
    census=None,
    clock=None,
    wait_fn=None,
    ledger=None,
    interpreter_realpath=None,
):
    return VisionProbeRunner(
        entry_argv_prefix=(_sys_executable(), stub),
        entry_sha256=PINNED_STUB_SHA256,
        interpreter_realpath=(
            interpreter_realpath if interpreter_realpath is not None else _fixed_interp()
        ),
        config=config or _config(),
        input_source=_input_source("recognize"),
        controlled_root_prefix="r5a-m-",
        spawner=spawner,
        census=census,
        clock=clock if clock is not None else _monotonic_real,
        wait_fn=wait_fn if wait_fn is not None else _no_wait,
        ledger=ledger,
    )


def _monotonic_real() -> float:
    import time

    return time.monotonic()


def _no_wait(_s: float) -> None:
    return None


def test_stderr_cap_rejected(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    handle = _FakeHandle(exits=True, rc=0, out=b"", err=b"X" * 4096)
    runner = _fake_runner(
        stub_path,
        spawner=lambda a, r, e: handle,
        census=lambda pgid: GroupCensus(complete=True, live=[]),
    )
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page, max_stderr_bytes=16))


def test_cleanup_on_drive_exception_reaps_and_removes_root(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    handle = _RaisingHandle(exits=False)
    runner = _fake_runner(
        stub_path,
        spawner=lambda a, r, e: handle,
        census=lambda pgid: GroupCensus(complete=True, live=[]),
    )
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))
    assert runner.last_cleanup is not None
    assert runner._active_root is not None and not os.path.exists(str(runner._active_root))


# --- B1: cleanup gate blocks success on unknown/live/wait-timeout/close failure ---
def test_cleanup_cancels_live_descendant_and_verifies(stub_path: str) -> None:
    # leader exited + child still live: drive detects (reaped False); cleanup sends the
    # bounded group cancel (USR1->TERM->KILL) and re-checks until the group is clear.
    import signal as _signal

    _png, record = _fixed()
    page = _page(record)
    handle = _FakeHandle(exits=True, rc=0, out=_recognize_json(record))
    census = _SeqCensus(
        [
            GroupCensus(complete=True, live=[9999]),  # drive census
            GroupCensus(complete=True, live=[9999]),  # cleanup first
            GroupCensus(complete=True, live=[9999]),  # after USR1
            GroupCensus(complete=True, live=[9999]),  # after TERM
            GroupCensus(complete=True, live=[]),  # after KILL: clear
        ]
    )
    runner = _fake_runner(
        stub_path, spawner=lambda a, r, e: handle, census=census, wait_fn=_no_wait
    )
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))
    assert _signal.SIGUSR1 in handle.signals
    assert _signal.SIGTERM in handle.signals
    assert _signal.SIGKILL in handle.signals
    lc = runner.last_cleanup
    assert lc is not None and lc.get("census_live") == []  # re-check proved clear
    assert runner._active_root is not None and not os.path.exists(str(runner._active_root))


def test_cleanup_cannot_clear_descendant_keeps_root(stub_path: str) -> None:
    # cancel cannot clear the live descendant -> NOT cleaned; controlled root PRESERVED.
    import signal as _signal

    _png, record = _fixed()
    page = _page(record)
    handle = _FakeHandle(exits=True, rc=0, out=_recognize_json(record))
    census = _SeqCensus([GroupCensus(complete=True, live=[9999])] * 5)  # never clears
    runner = _fake_runner(
        stub_path, spawner=lambda a, r, e: handle, census=census, wait_fn=_no_wait
    )
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))
    assert _signal.SIGKILL in handle.signals
    lc = runner.last_cleanup
    assert lc is not None and lc.get("census_live") == [9999]
    assert lc.get("root_kept") == str(runner._active_root)
    assert os.path.exists(str(runner._active_root))  # NOT deleted (may be in use)


def test_cleanup_unknown_census_keeps_root(stub_path: str) -> None:
    # unknown census -> cannot claim cleaned; controlled root PRESERVED.
    _png, record = _fixed()
    page = _page(record)
    handle = _FakeHandle(exits=True, rc=0, out=_recognize_json(record))
    unknown = GroupCensus(complete=False, live=None, error="CENSUS_UNAVAILABLE")
    census = _SeqCensus([GroupCensus(complete=True, live=[9999]), unknown])
    runner = _fake_runner(
        stub_path, spawner=lambda a, r, e: handle, census=census, wait_fn=_no_wait
    )
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))
    lc = runner.last_cleanup
    assert lc is not None
    assert lc.get("census_complete") is False or lc.get("census_error") == "CENSUS_UNAVAILABLE"
    assert lc.get("root_kept") == str(runner._active_root)
    assert os.path.exists(str(runner._active_root))


def test_cleanup_second_wait_success_after_initial_timeout(stub_path: str) -> None:
    # drive clean (returns); cleanup initial wait TIMES OUT, cancel escalates, then the
    # SECOND bounded wait (after final signal/census) SUCCEEDS and final census is empty
    # -> cleanup judged done, root removed, run returns success.
    import signal as _signal

    _png, record = _fixed()
    page = _page(record)
    handle = _WaitSeqHandle(
        exits=True,
        rc=0,
        out=_recognize_json(record),
        wait_seq=[0, subprocess.TimeoutExpired("x", 2.0), 0],
    )
    census = _SeqCensus(
        [
            GroupCensus(complete=True, live=[]),  # drive (clean -> returns)
            GroupCensus(complete=True, live=[9999]),  # cleanup first
            GroupCensus(complete=True, live=[9999]),  # after USR1
            GroupCensus(complete=True, live=[9999]),  # after TERM
            GroupCensus(complete=True, live=[]),  # after KILL: clear
        ]
    )
    runner = _fake_runner(
        stub_path, spawner=lambda a, r, e: handle, census=census, wait_fn=_no_wait
    )
    result = runner.run(RunnerRequest(page=page))
    assert result.rc == 0
    assert _signal.SIGUSR1 in handle.signals
    assert _signal.SIGTERM in handle.signals
    assert _signal.SIGKILL in handle.signals
    lc = runner.last_cleanup
    assert lc is not None and lc.get("leader_reaped") is True
    assert lc.get("census_live") == []
    assert runner._active_root is not None and not os.path.exists(str(runner._active_root))


def test_cleanup_second_wait_still_timeout_keeps_root(stub_path: str) -> None:
    # group cleared after KILL, but the SECOND bounded wait still times out -> leader not
    # reaped -> NOT cleaned; controlled root PRESERVED even though the group is empty.
    import signal as _signal

    _png, record = _fixed()
    page = _page(record)
    handle = _WaitSeqHandle(
        exits=True,
        rc=0,
        out=_recognize_json(record),
        wait_seq=[0, subprocess.TimeoutExpired("x", 2.0), subprocess.TimeoutExpired("x", 2.0)],
    )
    census = _SeqCensus(
        [
            GroupCensus(complete=True, live=[]),  # drive (clean -> returns)
            GroupCensus(complete=True, live=[9999]),
            GroupCensus(complete=True, live=[9999]),
            GroupCensus(complete=True, live=[9999]),
            GroupCensus(complete=True, live=[]),  # after KILL: clear
        ]
    )
    runner = _fake_runner(
        stub_path, spawner=lambda a, r, e: handle, census=census, wait_fn=_no_wait
    )
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))
    assert _signal.SIGKILL in handle.signals
    lc = runner.last_cleanup
    assert lc is not None and lc.get("leader_reaped") is False
    assert lc.get("census_live") == []  # group cleared ...
    assert lc.get("root_kept") == str(runner._active_root)  # ... but root preserved
    assert os.path.exists(str(runner._active_root))


def test_cleanup_unified_predicate_escalates_unknown_error(stub_path: str) -> None:
    # unified group_clear: complete=True/live=None (unknown) and error+[] are NOT clear, so
    # escalation continues USR1->TERM->KILL; only the final empty/no-error census clears.
    import signal as _signal

    _png, record = _fixed()
    page = _page(record)
    handle = _FakeHandle(exits=True, rc=0, out=_recognize_json(record))
    census = _SeqCensus(
        [
            GroupCensus(complete=True, live=[9999]),  # drive
            GroupCensus(complete=True, live=[9999]),  # cleanup first
            GroupCensus(complete=True, live=None),  # c1: unknown (complete/liveNone)
            GroupCensus(complete=True, live=[], error="CENSUS_X"),  # c2: error + []
            GroupCensus(complete=True, live=[]),  # after KILL: clear
        ]
    )
    runner = _fake_runner(
        stub_path, spawner=lambda a, r, e: handle, census=census, wait_fn=_no_wait
    )
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))
    assert _signal.SIGUSR1 in handle.signals
    assert _signal.SIGTERM in handle.signals  # escalated past unknown c1
    assert _signal.SIGKILL in handle.signals  # escalated past error c2
    lc = runner.last_cleanup
    assert lc is not None and lc.get("census_live") == []  # final clear
    assert runner._active_root is not None and not os.path.exists(str(runner._active_root))


def test_cleanup_wait_timeout_blocks_success(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    handle = _WaitSeqHandle(
        exits=True,
        rc=0,
        out=_recognize_json(record),
        wait_seq=[0, subprocess.TimeoutExpired("x", 2.0)],
    )
    census = _SeqCensus([GroupCensus(complete=True, live=[]), GroupCensus(complete=True, live=[])])
    runner = _fake_runner(stub_path, spawner=lambda a, r, e: handle, census=census)
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))
    assert runner.last_cleanup is not None
    assert runner.last_cleanup.get("leader_reaped") is False


def test_cleanup_close_error_blocks_success(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    handle = _CloseRaisingHandle(exits=True, rc=0, out=_recognize_json(record))
    census = _SeqCensus([GroupCensus(complete=True, live=[]), GroupCensus(complete=True, live=[])])
    runner = _fake_runner(stub_path, spawner=lambda a, r, e: handle, census=census)
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))
    assert runner.last_cleanup is not None
    assert runner.last_cleanup.get("close_error") is True


def test_base_exception_cleaned_then_reraised(stub_path: str) -> None:
    # budget stop (BaseException) mid-drive: cleanup still runs, original re-raised.
    _png, record = _fixed()
    page = _page(record)
    handle = _FakeHandle(exits=True, rc=0, out=_recognize_json(record))
    boom = _BudgetExceeded("cumulative cap helper")
    runner = _fake_runner(stub_path, spawner=lambda a, r, e: handle, census=_RaisingCensus(boom))
    with pytest.raises(_BudgetExceeded):
        runner.run(RunnerRequest(page=page))
    assert runner.last_cleanup is not None  # cleanup ran; diagnostics preserved


# --- B4: entry prefix must be a fixed (interpreter, script) two-tuple ---
def test_entry_must_be_two_tuple() -> None:
    with pytest.raises(VisionAdapterTransportError):
        VisionProbeRunner(
            entry_argv_prefix=[_sys_executable(), "x"],  # type: ignore[arg-type]
            entry_sha256="0" * 64,
            interpreter_realpath=_fixed_interp(),
            config=_config(),
            input_source=_input_source("recognize"),
            controlled_root_prefix="r5a-m-",
        )
    with pytest.raises(VisionAdapterTransportError):
        VisionProbeRunner(
            entry_argv_prefix=(_sys_executable(), "x", "extra"),  # type: ignore[arg-type]
            entry_sha256="0" * 64,
            interpreter_realpath=_fixed_interp(),
            config=_config(),
            input_source=_input_source("recognize"),
            controlled_root_prefix="r5a-m-",
        )


def test_entry_script_mode_must_be_0600(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    os.chmod(stub_path, 0o644)
    try:
        runner = _real_runner("recognize", stub_path, config=_config(), ledger=_ledger())
        with pytest.raises(VisionAdapterTransportError):
            runner.run(RunnerRequest(page=page))
    finally:
        os.chmod(stub_path, 0o600)


def test_wrong_mode_rejected(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    runner = _real_runner("bogus", stub_path, config=_config(), ledger=_ledger())
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))


# --- B4: interpreter fixed-identity + root dev/ino replacement (pure static tests) ---
def test_interpreter_realpath_mismatch_rejected(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    led = _ledger()
    before = dict(led.per)
    runner = _real_runner(
        "recognize",
        stub_path,
        config=_config(),
        interpreter_realpath="/nonexistent/fixed/interpreter",
        ledger=led,
    )
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))
    assert led.per["stub"] == before["stub"]  # rejected before spawn


def test_remove_root_rejects_replaced_dir() -> None:
    # dev/ino bound at creation; a same-mode/same-uid replaced dir is rejected pre-rmtree.
    runner = VisionProbeRunner(
        entry_argv_prefix=(_sys_executable(), "x"),
        entry_sha256="0" * 64,
        interpreter_realpath=_fixed_interp(),
        config=_config(),
        input_source=_input_source("recognize"),
        controlled_root_prefix="r5a-m-",
    )
    root = runner._make_root()
    original = root.with_name(root.name + "-held")
    try:
        # Keep the original inode alive: unlink/mkdir can immediately reuse it on Linux.
        assert not original.exists()
        os.rename(root, original)
        os.mkdir(root, 0o700)
        assert root.stat().st_ino != original.stat().st_ino
        with pytest.raises(VisionAdapterTransportError):
            runner._remove_root_checked(root)
    finally:
        with contextlib.suppress(OSError):
            os.rmdir(root)
        with contextlib.suppress(OSError):
            os.rmdir(original)


# --- M1: timeout -> cancel timing (white-box _drive; fake clock + fake handle) ---
def test_m1_timeout_cancels_at_recognition_deadline(stub_path: str) -> None:
    import signal as _signal

    _png, record = _fixed()
    page = _page(record)
    clock = _FakeClock()
    runner = VisionProbeRunner(
        entry_argv_prefix=(_sys_executable(), stub_path),
        entry_sha256=PINNED_STUB_SHA256,
        interpreter_realpath=_fixed_interp(),
        config=_config(recognition_seconds=2.0, global_seconds=6.5),
        input_source=_input_source("recognize"),
        controlled_root_prefix="r5a-m1-",
        clock=clock,
        wait_fn=lambda s: clock.advance(s),
        census=lambda pgid: GroupCensus(complete=True, live=[]),
    )
    handle = _FakeHandle(exits=False, wait_timeout=True)
    control: ControlRecord = runner._drive(handle, handle.pid, RunnerRequest(page=page))
    assert control.reason == "TIME_LIMIT"
    assert _signal.SIGUSR1 in handle.signals


# --- M2: fail-closed on unknown/incomplete group census (fake handle + fake census) ---
def test_m2_unknown_census_stops(stub_path: str) -> None:
    _png, record = _fixed()
    page = _page(record)
    handle = _FakeHandle(exits=True, rc=0, out=_recognize_json(record))
    runner = _fake_runner(
        stub_path,
        spawner=lambda a, r, e: handle,
        census=lambda pgid: GroupCensus(complete=True, live=None),
    )
    with pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))
