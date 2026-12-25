"""R5-B stage-1 pure-fake contract tests for the binary (sealed Mach-O) entry.

NO real Apple Vision / Swift / probe. The binary entry is verified against a FAKE
binary file (controlled temp file with a known sha256); the production spawner is
replaced by an injectable fake handle / fake census, so NO real subprocess, /bin/ps,
or signal is ever launched. Every pure-fake run is wrapped by ``_no_real_launch``,
which patches the real launch primitives (subprocess.Popen / subprocess.run /
os.system / os.posix_spawn) and asserts they are never called -> zero real events.

The PUBLIC zero-real-event guard for the whole B + harness + A pure-fake combination
is the OUT-OF-REPO pytest plugin ``r5b_zero_guard`` (loaded explicitly with
``-p r5b_zero_guard``); it blocks the real startup AND signal primitives and writes
an independent, machine-checkable zero-attempt report. No conftest is added to the
in-repo tree. The zero-real-event drive itself lives in this file
(``test_zero_real_event_binary_runner_drive``).

Stage 1 budget is 0 real launches: the one real-binary node (test_binary_real_synthetic_once)
is NOT defined here (it belongs to stage 2 and is gated by an explicit switch).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import subprocess
import sys
import traceback
from pathlib import Path

import pytest

from src.domain.extraction.types import OcrPageInput
from src.infrastructure.ocr.controlled_runner import RunnerRequest
from src.infrastructure.ocr.vision_geometry import (
    GenerationRecord,
    controlled_generate_text_png,
)
from src.infrastructure.ocr.vision_probe_runner import (
    _RECOGNIZE_ARGS,
    GroupCensus,
    RealLaunchForbidden,
    RunnerConfig,
    SignalStatus,
    VisionProbeRunner,
)
from src.infrastructure.ocr.vision_response_adapter import VisionAdapterTransportError


# --------------------------------------------------------------------------- #
# Real-launch guard: prove no real subprocess is ever started during pure-fake.  #
# --------------------------------------------------------------------------- #
@contextlib.contextmanager
def _no_real_launch() -> object:
    counter = {"n": 0}

    real_popen = subprocess.Popen
    real_run = subprocess.run
    real_system = os.system
    real_posix = getattr(os, "posix_spawn", None)

    def _boom(*_a: object, **_k: object) -> object:
        counter["n"] += 1
        raise RuntimeError("REAL_LAUNCH_ATTEMPTED")

    subprocess.Popen = _boom  # type: ignore[assignment]
    subprocess.run = _boom  # type: ignore[assignment]
    os.system = _boom  # type: ignore[assignment]
    if real_posix is not None:
        os.posix_spawn = _boom  # type: ignore[assignment]
    try:
        yield counter
    finally:
        subprocess.Popen = real_popen  # type: ignore[assignment]
        subprocess.run = real_run  # type: ignore[assignment]
        os.system = real_system  # type: ignore[assignment]
        if real_posix is not None:
            os.posix_spawn = real_posix  # type: ignore[assignment]
    assert counter["n"] == 0, f"real launch attempted {counter['n']} times"


# --------------------------------------------------------------------------- #
# Fixtures / helpers (mirror the A contract test seams).                        #
# --------------------------------------------------------------------------- #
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


def _input_source(mode: str):
    def source(_req: RunnerRequest, _root: object) -> tuple[bytes, str]:
        png, _record = _fixed()
        return png, mode

    return source


def _fake_binary(
    tmp_path, content: bytes = b"\xcf\xfa\xed\xfbMach-O-fake-bytes", mode: int = 0o755
):
    path = tmp_path / "fake_probe"
    path.write_bytes(content)
    os.chmod(path, mode)
    return str(path), hashlib.sha256(content).hexdigest()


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


def _monotonic_real() -> float:
    import time

    return time.monotonic()


def _no_wait(_s: float) -> None:
    return None


def _binary_runner(
    binary_path: str,
    binary_sha: str,
    *,
    config: RunnerConfig | None = None,
    spawner=None,
    census=None,
    clock=None,
    wait_fn=None,
    forbid_real_launch: bool = False,
    require_page_binding: bool = False,
    root_prefix: str = "r5b-",
):
    return VisionProbeRunner(
        probe_binary=binary_path,
        probe_binary_sha256=binary_sha,
        forbid_real_launch=forbid_real_launch,
        require_page_binding=require_page_binding,
        config=config or _config(),
        input_source=_input_source("recognize"),
        controlled_root_prefix=root_prefix,
        spawner=spawner,
        census=census,
        clock=clock if clock is not None else _monotonic_real,
        wait_fn=wait_fn if wait_fn is not None else _no_wait,
    )


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeHandle:
    def __init__(
        self,
        *,
        exits: bool,
        rc: int = 0,
        out: bytes = b"",
        err: bytes = b"",
        wait_timeout: bool = False,
        pid: int = 424242,
    ) -> None:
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

    def wait(self, timeout: float):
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

    def eof(self) -> bool:
        return self._exits and self._out_sent and self._err_sent

    def signal_group(self, pgid: int, sig: int) -> SignalStatus:
        self.signals.append(sig)
        return SignalStatus(sent=True, errno=None)

    def close(self) -> None:
        return None


# --------------------------------------------------------------------------- #
# 8 locked pure-fake nodes (real synthetic node is stage 2, not present here).   #
# --------------------------------------------------------------------------- #
def test_binary_entry_valid_fake(tmp_path: object) -> None:
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    png, record = _fixed()
    page = _page(record)
    handle = _FakeHandle(exits=True, rc=0, out=_recognize_json(record))
    runner = _binary_runner(
        p,
        sha,
        spawner=lambda a, r, e: handle,
        census=lambda pgid: GroupCensus(complete=True, live=[]),
    )
    with _no_real_launch():
        result = runner.run(RunnerRequest(page=page))
    assert result.rc == 0


@pytest.mark.parametrize(
    ("change", "accepted"),
    [
        (None, True),
        ({"input_sha256": "0" * 64}, False),
        ({"input_sha256": None}, False),
        ({"provider": "another provider"}, False),
        ({"perform_count": 0}, False),
        ({"perform_count": True}, False),
    ],
)
def test_application_binary_requires_same_page_and_one_vision_request(tmp_path, change, accepted):
    path, digest = _fake_binary(tmp_path)
    _, record = _fixed()
    data = json.loads(_recognize_json(record))
    data.update(input_sha256=record.sha256, provider="Apple Vision", perform_count=1)
    if change:
        data.update(change)
    handle = _FakeHandle(exits=True, rc=0, out=json.dumps(data).encode("utf-8"))
    runner = _binary_runner(
        path,
        digest,
        require_page_binding=True,
        spawner=lambda _args, _root, _env: handle,
        census=lambda _pid: GroupCensus(complete=True, live=[]),
    )
    request = RunnerRequest(page=_page(record))
    with _no_real_launch():
        if accepted:
            assert runner.run(request).rc == 0
        else:
            with pytest.raises(VisionAdapterTransportError):
                runner.run(request)


def test_replaced_staged_page_is_rejected_before_probe_launch(tmp_path, monkeypatch):
    path, digest = _fake_binary(tmp_path)
    replacement, record = _fixed()

    def unexpected_spawn(*_):
        pytest.fail("probe should not launch when the staged bytes were replaced")

    runner = _binary_runner(path, digest, require_page_binding=True, spawner=unexpected_spawn)
    monkeypatch.setattr(
        runner, "_input_source", lambda _req, _root: (replacement + b"x", "recognize")
    )
    monkeypatch.setattr(runner, "_write_exact", lambda fd, _data: os.write(fd, replacement))
    with (
        _no_real_launch(),
        pytest.raises(VisionAdapterTransportError, match="staged input differs"),
    ):
        runner.run(RunnerRequest(page=_page(record)))
    assert runner._active_root is not None and not runner._active_root.exists()


def test_binary_entry_hash_mismatch_rejected(tmp_path: object) -> None:
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    runner = _binary_runner(p, "0" * 64)  # wrong sha256
    with pytest.raises(VisionAdapterTransportError):
        runner._verify_binary()


def test_binary_entry_symlink_rejected(tmp_path: object) -> None:
    real_file, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    link = tmp_path / "link_probe"  # type: ignore[operator]
    link.symlink_to(real_file)  # type: ignore[arg-type]
    runner = _binary_runner(str(link), sha)
    with pytest.raises(VisionAdapterTransportError):
        runner._verify_binary()


def test_binary_entry_wrong_owner_or_mode_rejected(tmp_path: object) -> None:
    # 0o666 / 0o664 are group/other writable -> must be rejected (no group/other write allowed).
    p, sha = _fake_binary(tmp_path, mode=0o666)  # type: ignore[arg-type]
    runner = _binary_runner(p, sha)
    with pytest.raises(VisionAdapterTransportError):
        runner._verify_binary()
    p2, sha2 = _fake_binary(tmp_path, mode=0o664)  # type: ignore[arg-type]
    runner2 = _binary_runner(p2, sha2)
    with pytest.raises(VisionAdapterTransportError):
        runner2._verify_binary()


def test_binary_constructor_legacy_compatible(tmp_path: object) -> None:
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    interp = os.path.realpath(sys.executable)
    # legacy python entry still constructs (form == python)
    r_py = VisionProbeRunner(
        entry_argv_prefix=(sys.executable, p),
        entry_sha256=sha,
        interpreter_realpath=interp,
        config=_config(),
        input_source=_input_source("recognize"),
        controlled_root_prefix="r5b-",
    )
    assert r_py._form == "python"
    # binary entry constructs (form == binary)
    r_bin = _binary_runner(p, sha)
    assert r_bin._form == "binary"
    # both forms supplied -> error
    with pytest.raises(VisionAdapterTransportError):
        VisionProbeRunner(
            entry_argv_prefix=(sys.executable, p),
            entry_sha256=sha,
            interpreter_realpath=interp,
            probe_binary=p,
            config=_config(),
            input_source=_input_source("recognize"),
            controlled_root_prefix="r5b-",
        )
    # neither form supplied -> error
    with pytest.raises(VisionAdapterTransportError):
        VisionProbeRunner(
            config=_config(),
            input_source=_input_source("recognize"),
            controlled_root_prefix="r5b-",
        )
    # malformed sha256 length -> error
    with pytest.raises(VisionAdapterTransportError):
        VisionProbeRunner(
            probe_binary=p,
            probe_binary_sha256="xx",
            config=_config(),
            input_source=_input_source("recognize"),
            controlled_root_prefix="r5b-",
        )


def test_binary_real_launch_forbidden(tmp_path: object) -> None:
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    # No fake spawner injected: production _real_spawn would run, BUT the guard blocks it
    # before any subprocess.Popen. Proves the 0-real-launch threshold is independent.
    runner = _binary_runner(p, sha, forbid_real_launch=True)
    page = _page(_fixed()[1])
    with _no_real_launch(), pytest.raises(RealLaunchForbidden):
        runner.run(RunnerRequest(page=page))


def test_binary_m1_timeout_cancels_at_recognition_deadline(tmp_path: object) -> None:
    import signal as _signal

    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    png, record = _fixed()
    page = _page(record)
    clock = _FakeClock()
    runner = _binary_runner(
        p,
        sha,
        clock=clock,
        wait_fn=lambda s: clock.advance(s),
        census=lambda pgid: GroupCensus(complete=True, live=[]),
    )
    handle = _FakeHandle(exits=False, wait_timeout=True)
    control = runner._drive(handle, handle.pid, RunnerRequest(page=page))
    assert control.reason == "TIME_LIMIT"
    assert _signal.SIGUSR1 in handle.signals


def test_binary_m2_binary_entry_hash_mismatch_rejected(tmp_path: object) -> None:
    # M2 correctness node: hash mismatch is rejected at run() time (before any launch).
    # Injected fake spawner/census -> under the M2 mutation (hash-reject deleted) run() would
    # succeed (DID NOT RAISE) instead of raising -> red, proving the gate is real.
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    png, record = _fixed()
    page = _page(record)
    handle = _FakeHandle(exits=True, rc=0, out=_recognize_json(record))
    runner = _binary_runner(
        p,
        "0" * 64,
        spawner=lambda a, r, e: handle,
        census=lambda pgid: GroupCensus(complete=True, live=[]),
    )
    with _no_real_launch(), pytest.raises(VisionAdapterTransportError):
        runner.run(RunnerRequest(page=page))


def test_binary_spawn_uses_sandbox_exec_with_profile_and_root(tmp_path: object) -> None:
    # B2: the binary entry must be launched under a generated, hash-bound sandbox
    # profile and inside the legacy probe's controlled root (codex-vision-ab-run-*).
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    png, record = _fixed()
    page = _page(record)
    captured: list[object] = []

    def _capture_spawner(argv: list[str], root: object, env: dict[str, str]):
        # The profile lives inside the controlled root; assert it exists AT SPAWN TIME
        # (the root is cleaned up after run() returns, so a post-run existence check
        # would fail spuriously).
        profile = Path(argv[2])
        assert profile.exists(), "generated sandbox profile must exist at spawn time"
        captured.append((argv, root, env, hashlib.sha256(profile.read_bytes()).hexdigest()))
        return _FakeHandle(exits=True, rc=0, out=_recognize_json(record))

    runner = _binary_runner(
        p,
        sha,
        spawner=_capture_spawner,
        census=lambda pgid: GroupCensus(complete=True, live=[]),
    )
    with _no_real_launch():
        result = runner.run(RunnerRequest(page=page))
    assert result.rc == 0
    argv, root, _env, profile_hash = captured[0]  # type: ignore[assignment]
    # sandbox-exec wrapper with an explicit profile, then the binary, then fixed argv.
    assert argv[0] == "/usr/bin/sandbox-exec"
    assert argv[1] == "-f"
    assert argv[3] == p
    assert list(argv[4:]) == list(_RECOGNIZE_ARGS)
    # profile hash is bound (recomputed and stored, identical to the file on disk).
    assert runner._profile_sha256 == profile_hash
    # controlled root uses the legacy probe layout prefix (macOS /tmp -> /private/tmp).
    assert "codex-vision-ab-run-" in str(root)


def test_binary_verify_rejects_nonexecutable(tmp_path: object) -> None:
    # B2: a 0644 (no exec bit) binary must be rejected by entry verification.
    p, sha = _fake_binary(tmp_path, mode=0o644)  # type: ignore[arg-type]
    runner = _binary_runner(p, sha)
    with pytest.raises(VisionAdapterTransportError):
        runner._verify_binary()


def test_binary_verify_exec_ok(tmp_path: object) -> None:
    # B2: a correct 0755 sealed binary passes entry verification (no raise).
    p, sha = _fake_binary(tmp_path, mode=0o755)  # type: ignore[arg-type]
    runner = _binary_runner(p, sha)
    runner._verify_binary()  # must not raise


def test_binary_profile_uses_approved_allow_default_template(tmp_path: object) -> None:
    # R5-2: the profile must follow the APPROVED template (allow default + deny network
    # and deny file-write* EXCEPT the controlled root). A deny-default template would
    # make the real entry unusable (no build root / SDK / dylib / framework reads).
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    runner = _binary_runner(p, sha)
    root = tmp_path / "root"  # type: ignore[operator]
    root.mkdir()
    profile = runner._write_profile(root)
    content = profile.read_text(encoding="utf-8")
    assert "(allow default)" in content
    assert "(deny network*)" in content
    assert "(deny file-write*)" in content
    assert f'(allow file-write* (subpath "{root}"))' in content
    assert "(deny default)" not in content
    # owner-only mode (0600), never group/other readable.
    assert stat.S_IMODE(profile.stat().st_mode) == 0o600


def test_binary_profile_created_exclusive(tmp_path: object) -> None:
    # R5-2: the profile is created with O_EXCL|O_NOFOLLOW, so a pre-seeded file at the
    # profile path can never be reused (the create must fail instead of overwriting).
    # R5-3: the failure surfaces through the FIXED, value-free error surface: the raw
    # OSError (which carries the controlled root path) must not escape.
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    runner = _binary_runner(p, sha)
    root = tmp_path / "root"  # type: ignore[operator]
    root.mkdir()
    (root / "probe.sb").write_text("(version 1)\n(allow default)\n", encoding="utf-8")
    with pytest.raises(VisionAdapterTransportError) as excinfo:
        runner._write_profile(root)
    assert str(excinfo.value) == "runner: sandbox profile create failed"
    assert "probe.sb" not in str(excinfo.value)


def test_binary_profile_replacement_rejected_before_spawn(tmp_path: object) -> None:
    # R5-2: a controlled fake replacement of the profile content between the binding
    # and the spawn must be rejected by the pre-spawn identity/hash recheck.
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    runner = _binary_runner(p, sha)
    root = tmp_path / "root"  # type: ignore[operator]
    root.mkdir()
    profile = runner._write_profile(root)
    bound = runner._profile_hash(profile)
    # controlled replacement (same owner, same inode, different content)
    profile.write_bytes(b"(version 1)\n(allow default)\n(deny network*)\n")
    os.chmod(profile, 0o600)
    with pytest.raises(VisionAdapterTransportError):
        runner._verify_profile(profile, bound)


def test_zero_real_event_binary_runner_drive(tmp_path: object) -> None:
    # R5-3 (merged into the approved B file): the whole binary path is driven with fake
    # seams only. The out-of-repo guard plugin blocks the real startup/kill primitives
    # for this test and writes the independent zero-attempt report.
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    png, record = _fixed()
    page = _page(record)
    handle = _FakeHandle(exits=True, rc=0, out=_recognize_json(record))
    runner = _binary_runner(
        p,
        sha,
        spawner=lambda a, r, e: handle,
        census=lambda pgid: GroupCensus(complete=True, live=[]),
    )
    with _no_real_launch():
        result = runner.run(RunnerRequest(page=page))
    assert result.rc == 0
    # The forbidden path must be rejected BEFORE any real Popen.
    forbidden = _binary_runner(p, sha, forbid_real_launch=True)
    with _no_real_launch(), pytest.raises(RealLaunchForbidden):
        forbidden.run(RunnerRequest(page=page))


# --------------------------------------------------------------------------- #
# R5-3: exception desensitization of the sandbox-profile error exits.          #
# The raw OSError carries the controlled path / errno text; it must never reach  #
# the external surface (message, cause, context or the formatted traceback).    #
# --------------------------------------------------------------------------- #
SECRET_PATH = "/private/var/secret-controlled-root/SECRET_DIR/probe.sb"
SECRET_TEXT = "SECRET_ERRNO_TEXT"


def _assert_desensitized(exc: BaseException) -> None:
    """No secret may appear in the message, the cause, the context or the traceback."""
    assert "SECRET" not in str(exc), f"external message leaked: {exc!s}"
    assert exc.__cause__ is None, "the raw OSError must not survive as a cause"
    assert exc.__suppress_context__ is True, "the raw OSError context must be hidden"
    formatted = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    assert "SECRET" not in formatted, "the formatted traceback leaked the raw error"


def _profile_with_secret_open(monkeypatch, *, fail_from: int) -> object:
    """Patch os.open so that the Nth open of a 'probe.sb' path raises a leaky OSError."""
    real_open = os.open
    calls = {"n": 0}

    def _boom(path, *args, **kwargs):
        if str(path).endswith("probe.sb"):
            calls["n"] += 1
            if calls["n"] >= fail_from:
                raise OSError(2, SECRET_TEXT, str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", _boom)
    return calls


def test_binary_profile_create_error_is_desensitized(tmp_path: object, monkeypatch) -> None:
    # The profile create (O_EXCL) must surface a fixed, value-free error.
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    runner = _binary_runner(p, sha)
    root = tmp_path / "root"  # type: ignore[operator]
    root.mkdir()
    _profile_with_secret_open(monkeypatch, fail_from=1)
    with pytest.raises(VisionAdapterTransportError) as excinfo:
        runner._write_profile(root)
    assert str(excinfo.value) == "runner: sandbox profile create failed"
    _assert_desensitized(excinfo.value)


def test_binary_profile_verify_open_error_is_desensitized(tmp_path: object, monkeypatch) -> None:
    # The pre-spawn identity recheck open must surface a fixed, value-free error.
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    runner = _binary_runner(p, sha)
    root = tmp_path / "root"  # type: ignore[operator]
    root.mkdir()
    profile = runner._write_profile(root)
    bound = runner._profile_hash(profile)
    _profile_with_secret_open(monkeypatch, fail_from=1)
    with pytest.raises(VisionAdapterTransportError) as excinfo:
        runner._verify_profile(profile, bound)
    assert str(excinfo.value) == "runner: sandbox profile open failed"
    _assert_desensitized(excinfo.value)


def test_binary_profile_verify_read_error_is_desensitized(tmp_path: object, monkeypatch) -> None:
    # A read failure must surface a fixed, value-free error.
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    runner = _binary_runner(p, sha)
    root = tmp_path / "root"  # type: ignore[operator]
    root.mkdir()
    profile = runner._write_profile(root)
    bound = runner._profile_hash(profile)

    def _boom(_fd: int, _size: int) -> bytes:
        raise OSError(5, SECRET_TEXT, SECRET_PATH)

    monkeypatch.setattr(os, "read", _boom)
    with pytest.raises(VisionAdapterTransportError) as excinfo:
        runner._verify_profile(profile, bound)
    assert str(excinfo.value) == "runner: sandbox profile read failed"
    _assert_desensitized(excinfo.value)


def test_binary_profile_verify_stat_error_is_desensitized(tmp_path: object, monkeypatch) -> None:
    # An fstat failure must surface a fixed, value-free error.
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    runner = _binary_runner(p, sha)
    root = tmp_path / "root"  # type: ignore[operator]
    root.mkdir()
    profile = runner._write_profile(root)
    bound = runner._profile_hash(profile)

    def _boom(_fd: int) -> object:
        raise OSError(5, SECRET_TEXT, SECRET_PATH)

    monkeypatch.setattr(os, "fstat", _boom)
    with pytest.raises(VisionAdapterTransportError) as excinfo:
        runner._verify_profile(profile, bound)
    assert str(excinfo.value) == "runner: sandbox profile stat failed"
    _assert_desensitized(excinfo.value)


def test_binary_profile_verify_close_error_is_desensitized(tmp_path: object, monkeypatch) -> None:
    # A close failure must surface a fixed, value-free error (and must not mask the
    # successful verification result with a raw OSError).
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    runner = _binary_runner(p, sha)
    root = tmp_path / "root"  # type: ignore[operator]
    root.mkdir()
    profile = runner._write_profile(root)
    bound = runner._profile_hash(profile)
    real_close = os.close

    def _boom(fd: int) -> None:
        if fd >= 0:
            raise OSError(9, SECRET_TEXT, SECRET_PATH)
        real_close(fd)

    monkeypatch.setattr(os, "close", _boom)
    with pytest.raises(VisionAdapterTransportError) as excinfo:
        runner._verify_profile(profile, bound)
    assert str(excinfo.value) == "runner: sandbox profile close failed"
    _assert_desensitized(excinfo.value)


def test_binary_profile_verify_open_error_end_to_end_is_desensitized(
    tmp_path: object, monkeypatch
) -> None:
    # End-to-end: the exception that escapes run() (and hence the adapter) must be
    # fully desensitized -- message, cause, context and the FULL formatted traceback.
    p, sha = _fake_binary(tmp_path)  # type: ignore[arg-type]
    png, record = _fixed()
    page = _page(record)
    runner = _binary_runner(
        p,
        sha,
        census=lambda pgid: GroupCensus(complete=True, live=[]),
    )
    # The 1st probe.sb open is the profile create (must succeed), the 2nd is the
    # pre-spawn identity recheck (must fail).
    _profile_with_secret_open(monkeypatch, fail_from=2)
    with pytest.raises(VisionAdapterTransportError) as excinfo:
        runner.run(RunnerRequest(page=page))
    assert str(excinfo.value) == "runner: sandbox profile open failed"
    _assert_desensitized(excinfo.value)
