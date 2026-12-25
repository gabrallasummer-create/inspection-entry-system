"""Real-runner controlled subprocess execution (R5-A first round, synthetic test path).

``VisionProbeRunner`` implements the R4 ``Runner`` protocol and plugs into the existing
``ControlledTransport`` unchanged. It drives an injected entry — a FIXED, read-only
``(interpreter, audited-script)`` two-tuple (the compiled Vision probe only under a
separately approved batch B) — with **no shell**, a fixed ``recognize text raw`` argv,
an explicit minimal env, a controlled input root with strict file identity, raw + stderr
output caps, a recognition deadline from ``req.timeout_s``, and a complete process-group
census. Every exit path after spawn (including ``BaseException`` such as a budget stop)
passes through a bounded, fail-closed cleanup that CONFIRMS leader exit via ``wait`` and
a full-group census through the single counting entry (``self._census``); cleanup that is
not proven (census error / live members / wait timeout / close or root-removal failure)
BLOCKS a success return, and any original ``BaseException`` is re-raised after cleanup
with the cleanup diagnostics preserved. Only this run's controlled root is removed (after
identity re-check; unknown/replaced roots are rejected, never blind-rmtree'd). Errors are
uniformly desensitized (``from None``); geometry is verified against the controlled fixed
product and the emitted ``RunnerResult`` is a normalized R1-compliant JSON (bbox preserved
as ORIG normalized bottom-left; R1 performs the single flip).

This module performs no real Vision / Swift / probe execution by itself. The ``spawner``
and ``census`` parameters are TEST-INJECTION seams only; production uses the real fixed
entry and the single real ``/bin/ps`` census path (counted via the ledger).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import shutil
import signal
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from src.domain.extraction.types import OcrPageInput
from src.infrastructure.ocr.controlled_runner import (
    RunnerRequest,
    RunnerResult,
)
from src.infrastructure.ocr.vision_geometry import (
    ImageHeader,
    build_r1_mapping,
    establish_real_geometry_evidence,
    verify_input_identity,
)
from src.infrastructure.ocr.vision_response_adapter import VisionAdapterTransportError

_RECOGNIZE_ARGS = ("recognize", "text", "raw")
_ALLOWED_STUB_MODES = frozenset({"recognize", "sleep", "flood", "fail", "hold-pipe"})
_MAX_ENTRY_BYTES = 8 * 1024 * 1024


def _fail(msg: str) -> VisionAdapterTransportError:
    return VisionAdapterTransportError("transport_failure", msg)


class RealLaunchForbidden(VisionAdapterTransportError):
    """Raised when a REAL subprocess launch is attempted while ``forbid_real_launch`` is set.

    This is the stage-1 zero-real-launch guard: an INDEPENDENT threshold that the two code
    mutations cannot delete. It fires inside the production ``_real_spawn`` (before any
    ``subprocess.Popen``), so a verified-but-forbidden entry never actually launches.
    """


def _monotonic_default() -> float:
    import time

    return time.monotonic()


def _sleep_default(seconds: float) -> None:
    import time

    time.sleep(seconds)


_MIN_TIMEOUT_S = 0.0
_MAX_TIMEOUT_S = 600.0
_MIN_BYTES = 1
_MAX_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class RunnerConfig:
    recognition_seconds: float
    global_seconds: float
    term_grace_seconds: float
    drain_seconds: float
    poll_seconds: float
    raw_output_bytes: int
    normalized_output_bytes: int
    max_input_bytes: int
    root_bytes: int
    launch_limit: int
    perform_limit: int

    def __post_init__(self) -> None:
        for name in (
            "recognition_seconds",
            "global_seconds",
            "term_grace_seconds",
            "drain_seconds",
            "poll_seconds",
        ):
            val = getattr(self, name)
            if type(val) is not int and type(val) is not float:
                raise _fail(f"runner config: {name} must be a finite number")
            try:
                finite = math.isfinite(val)
            except (TypeError, OverflowError):
                finite = False
            if not finite or val <= _MIN_TIMEOUT_S or val > _MAX_TIMEOUT_S:
                raise _fail(f"runner config: {name} out of range")
        for name in (
            "raw_output_bytes",
            "normalized_output_bytes",
            "max_input_bytes",
            "root_bytes",
            "launch_limit",
        ):
            val = getattr(self, name)
            if type(val) is not int:
                raise _fail(f"runner config: {name} must be int")
            if val < _MIN_BYTES or val > _MAX_BYTES:
                raise _fail(f"runner config: {name} out of range")
        # perform_limit: 0 allowed (probe may perform zero recognitions); reject negative/over.
        perf = self.perform_limit
        if type(perf) is not int:
            raise _fail("runner config: perform_limit must be int")
        if perf < 0 or perf > _MAX_BYTES:
            raise _fail("runner config: perform_limit out of range")
        if self.recognition_seconds > self.global_seconds:
            raise _fail("runner config: recognition exceeds global")


class ProcessLedger(Protocol):
    def record_stub(self) -> None: ...

    def record_helper(self) -> None: ...

    def record_child(self, count: int) -> None: ...


class _NullLedger:
    # Production default: the RunnerConfig caps below are ALWAYS enforced; the
    # stub/helper/child ledger is a test-only process budget and is a no-op here.
    def record_stub(self) -> None:
        return None

    def record_helper(self) -> None:
        return None

    def record_child(self, count: int) -> None:
        return None


@dataclass(frozen=True)
class SignalStatus:
    sent: bool
    errno: str | None


@dataclass(frozen=True)
class GroupCensus:
    complete: bool
    live: list[int] | None  # None = unknown; full-group members INCL leader; [] = clear
    error: str | None = None


@dataclass(frozen=True)
class ControlRecord:
    rc: int | None
    reason: str | None
    stdout: bytes
    stderr: bytes
    truncated: bool
    streams_complete: bool
    leader_wait: str
    group_census: GroupCensus
    signal_cancel: SignalStatus
    signal_term: SignalStatus
    signal_kill: SignalStatus
    cancel_census: GroupCensus | None = None

    @property
    def reaped(self) -> bool:
        return (
            self.leader_wait == "reaped"
            and self.group_census.complete
            and self.group_census.live == []
            and self.group_census.error is None
        )


class ProcHandle(Protocol):
    @property
    def pid(self) -> int: ...

    def poll(self) -> int | None: ...

    def wait(self, timeout: float) -> int: ...

    def read_available(self) -> tuple[bytes, bytes]: ...

    def eof(self) -> bool: ...

    def signal_group(self, pgid: int, sig: int) -> SignalStatus: ...

    def close(self) -> None: ...


CensusFn = Callable[[int], GroupCensus]
SpawnFn = Callable[[list[str], Path, dict[str, str]], ProcHandle]
InputSource = Callable[[RunnerRequest, Path], tuple[bytes, str]]


class _SubprocessHandle:
    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc
        self._out_eof = False
        self._err_eof = False
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                os.set_blocking(stream.fileno(), False)

    @property
    def pid(self) -> int:
        return self._proc.pid

    def poll(self) -> int | None:
        return self._proc.poll()

    def wait(self, timeout: float) -> int:
        return self._proc.wait(timeout=timeout)

    def _read(self, stream: object, mark_eof: Callable[[], None]) -> bytes:
        if stream is None:
            return b""
        fileno = stream.fileno()  # type: ignore[attr-defined]
        try:
            data = os.read(fileno, 65536)
        except BlockingIOError:
            return b""
        if data == b"":
            mark_eof()
            return b""
        return data

    def read_available(self) -> tuple[bytes, bytes]:
        out = self._read(self._proc.stdout, lambda: setattr(self, "_out_eof", True))
        err = self._read(self._proc.stderr, lambda: setattr(self, "_err_eof", True))
        return out, err

    def eof(self) -> bool:
        return self._out_eof and self._err_eof

    def signal_group(self, pgid: int, sig: int) -> SignalStatus:
        try:
            os.killpg(pgid, sig)
            return SignalStatus(sent=True, errno=None)
        except ProcessLookupError:
            return SignalStatus(sent=False, errno="ESRCH")
        except PermissionError:
            return SignalStatus(sent=False, errno="EPERM")

    def close(self) -> None:
        for stream in (self._proc.stdout, self._proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


def _own_directory(path: Path) -> Path:
    item = path.lstat()
    if not stat.S_ISDIR(item.st_mode) or path.is_symlink():
        raise _fail("runner: controlled root type invalid")
    if item.st_uid != os.getuid() or stat.S_IMODE(item.st_mode) != 0o700:
        raise _fail("runner: controlled root mode/owner invalid")
    return path.resolve(strict=True)


class VisionProbeRunner:
    def __init__(
        self,
        *,
        entry_argv_prefix: tuple[str, str] | None = None,
        entry_sha256: str = "",
        interpreter_realpath: str = "",
        probe_binary: str | None = None,
        probe_binary_sha256: str = "",
        forbid_real_launch: bool = False,
        require_page_binding: bool = False,
        allow_any_png: bool = False,
        config: RunnerConfig,
        input_source: InputSource,
        controlled_root_prefix: str,
        ledger: ProcessLedger | None = None,
        clock: Callable[[], float] = _monotonic_default,
        wait_fn: Callable[[float], None] = _sleep_default,
        spawner: SpawnFn | None = None,
        census: CensusFn | None = None,
    ) -> None:
        # Exactly ONE entry form: the fixed (interpreter, script) pair (R5-A) OR a sealed
        # compiled binary (R5-B batch). Mutually exclusive; A tests keep passing because they
        # still supply entry_argv_prefix and omit probe_binary.
        python_form = entry_argv_prefix is not None
        binary_form = probe_binary is not None
        if python_form == binary_form:
            raise _fail("runner: exactly one of entry_argv_prefix or probe_binary required")
        if binary_form:
            if not isinstance(probe_binary, str) or not probe_binary:
                raise _fail("runner: probe_binary must be a non-empty absolute path")
            if not os.path.isabs(probe_binary):
                raise _fail("runner: probe_binary must be an absolute path")
            if not isinstance(probe_binary_sha256, str) or len(probe_binary_sha256) != 64:
                raise _fail("runner: probe_binary_sha256 must be a 64-hex sha256")
            self._form: str = "binary"
            self._prefix: tuple[str, str] = ("", "")
            self._probe_binary: str | None = probe_binary
            self._entry_sha256 = probe_binary_sha256
            self._interpreter_realpath = ""
        else:
            if type(entry_argv_prefix) is not tuple or len(entry_argv_prefix) != 2:
                raise _fail("runner: entry must be a fixed (interpreter, script) pair")
            self._form = "python"
            self._prefix = entry_argv_prefix
            self._probe_binary = None
            self._entry_sha256 = entry_sha256
            self._interpreter_realpath = interpreter_realpath
        self._forbid_real_launch = forbid_real_launch
        self._require_page_binding = require_page_binding
        self._allow_any_png = allow_any_png
        self._config = config
        self._input_source = input_source
        # Binary (sealed Mach-O) form reuses the legacy probe's controlled-root layout
        # (/private/tmp/codex-vision-ab-run-*) so the sandbox profile and the binary agree
        # on the working root. The Python (A) form keeps the caller-supplied prefix.
        self._root_prefix = (
            "codex-vision-ab-run-" if self._form == "binary" else controlled_root_prefix
        )
        self._ledger: ProcessLedger = ledger if ledger is not None else _NullLedger()
        self._clock = clock
        self._wait = wait_fn
        self._spawner: SpawnFn = spawner if spawner is not None else self._real_spawn
        self._census: CensusFn = census if census is not None else self._real_census
        self._launches = 0
        self._active_root: Path | None = None
        self._root_identity: tuple[int, int] | None = None
        self.last_cleanup: dict[str, object] | None = None

    # --- run ---
    def run(self, req: RunnerRequest) -> RunnerResult:
        self.last_cleanup = None
        root = self._make_root()
        self._active_root = root
        handle: ProcHandle | None = None
        pending_base: BaseException | None = None
        try:
            data, mode = self._input_source(req, root)
            if mode not in _ALLOWED_STUB_MODES:
                raise _fail("runner: unknown stub mode")
            if mode != "recognize":
                self._write_mode(root, mode)
            input_sha, header = self._stage_and_verify(root, data, req.page)
            handle = self._spawn(root)
            pgid = handle.pid
            control = self._drive(handle, pgid, req)
            if control.cancel_census is not None and control.cancel_census.live is not None:
                self._ledger.record_child(len(_descendants(control.cancel_census.live, pgid)))
            self._check_terminal(control)
            self._check_root(root)
            raw = self._parse_raw(control.stdout)
            self._require_probe_pass(raw)
            if self._require_page_binding and (
                raw.get("input_sha256") != input_sha
                or raw.get("provider") != "Apple Vision"
                or type(raw.get("perform_count")) is not int
                or raw["perform_count"] != 1
            ):
                raise _fail("runner: probe output does not match the input page")
            evidence = establish_real_geometry_evidence(
                input_sha256=input_sha,
                header=header,
                raw_probe=raw,
                page=req.page,
                allow_any_png=self._allow_any_png,
            )
            mapping = build_r1_mapping(raw, req.page, evidence)
            normalized = self._serialize(mapping, req)
            return RunnerResult(rc=0, stdout=normalized, stderr=b"")
        except VisionAdapterTransportError:
            raise
        except Exception:
            raise _fail("runner: unexpected failure") from None
        except BaseException as be:  # e.g. budget stop: never swallowed
            pending_base = be
        finally:
            cleanup_ok = True
            if handle is not None:
                cleanup_ok, _diag = self._safe_cleanup(handle, root)
            else:
                try:
                    self._remove_root_checked(root)
                except BaseException:
                    self.last_cleanup = {"root_remove_error": True}
                    cleanup_ok = False
            if pending_base is not None:
                raise pending_base  # re-raised AFTER cleanup; diagnostics in last_cleanup
            if not cleanup_ok:
                raise _fail("runner: cleanup unproven")  # blocks a success return
        raise _fail("runner: unreachable")  # pragma: no cover

    # --- controlled root lifecycle ---
    def _make_root(self) -> Path:
        raw = Path(tempfile.mkdtemp(prefix=self._root_prefix, dir="/tmp"))
        root = _own_directory(raw)
        st = root.lstat()
        self._root_identity = (st.st_dev, st.st_ino)  # bind identity at creation
        return root

    def _remove_root_checked(self, root: Path) -> None:
        # Reject unknown / replaced / non-controlled root BEFORE any removal; never blind.
        # dev/ino bound at creation covers ordinary same-uid/same-0700 dir replacement;
        # the same-uid TOCTOU race window is acknowledged, not claimed eliminated.
        item = root.lstat()
        if not stat.S_ISDIR(item.st_mode) or root.is_symlink() or item.st_uid != os.getuid():
            raise _fail("runner: controlled root identity changed")
        if stat.S_IMODE(item.st_mode) != 0o700:
            raise _fail("runner: controlled root mode changed")
        if self._root_identity is not None and (item.st_dev, item.st_ino) != self._root_identity:
            raise _fail("runner: controlled root dev/ino changed (replaced)")
        shutil.rmtree(root)  # ignore_errors default False; failure raises (not swallowed)

    def _write_exact(self, fd: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]

    def _write_mode(self, root: Path, mode: str) -> None:
        target = root / "stub_mode"
        flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY
        fd = os.open(str(target), flags, 0o600)
        try:
            self._write_exact(fd, mode.encode("ascii"))
        finally:
            os.close(fd)

    def _stage_and_verify(
        self, root: Path, data: bytes, page: OcrPageInput
    ) -> tuple[str, ImageHeader]:
        if type(data) is not bytes:
            raise _fail("runner: input must be bytes")
        if len(data) > self._config.max_input_bytes:
            raise _fail("runner: input exceeds size cap")
        target = root / "text.png"
        flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY
        fd = os.open(str(target), flags, 0o600)
        try:
            self._write_exact(fd, data)
        finally:
            os.close(fd)
        rfd = os.open(str(target), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            st = os.fstat(rfd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                raise _fail("runner: staged input identity invalid")
            if st.st_size > self._config.max_input_bytes:
                raise _fail("runner: staged input exceeds size cap")
            chunks: list[bytes] = []
            total = 0
            while True:
                block = os.read(rfd, 65536)
                if not block:
                    break
                total += len(block)
                if total > self._config.max_input_bytes:
                    raise _fail("runner: staged input exceeds size cap")
                chunks.append(block)
            held = b"".join(chunks)
        finally:
            os.close(rfd)
        if held != data:
            raise _fail("runner: staged input differs from the supplied page")
        return verify_input_identity(held, page, allow_any_png=self._allow_any_png)

    # --- fixed entry allowlist: Python (interpreter+script) OR sealed compiled binary ---
    def _verify_entry(self) -> None:
        if self._form == "binary":
            self._verify_binary()
            return
        prefix = self._prefix
        if type(prefix) is not tuple or len(prefix) != 2:
            raise _fail("runner: entry must be a fixed interpreter+script pair")
        interp, script = prefix
        if type(interp) is not str or type(script) is not str:
            raise _fail("runner: entry elements must be str")
        if not os.path.isabs(interp):
            raise _fail("runner: interpreter must be an absolute path")
        # Interpreter may be a symlink (e.g. a venv python); resolve and verify the
        # resolved target is a real regular file (controlled fixed interpreter).
        real_interp = os.path.realpath(interp)
        # Bind to THIS batch's fixed audited interpreter by resolved realpath identity;
        # a plain regular-file check alone would accept any interpreter path.
        if real_interp != self._interpreter_realpath:
            raise _fail("runner: interpreter not the fixed audited interpreter")
        ip = Path(real_interp)
        try:
            iitem = ip.lstat()
        except OSError:
            raise _fail("runner: interpreter missing") from None
        if not stat.S_ISREG(iitem.st_mode) or ip.is_symlink():
            raise _fail("runner: interpreter identity invalid")
        sp = Path(script)
        try:
            sitem = sp.lstat()
        except OSError:
            raise _fail("runner: script missing") from None
        if not stat.S_ISREG(sitem.st_mode) or sp.is_symlink() or sitem.st_uid != os.getuid():
            raise _fail("runner: script identity invalid")
        if stat.S_IMODE(sitem.st_mode) != 0o600:
            raise _fail("runner: script mode must be 0600")
        fd = os.open(str(sp), os.O_RDONLY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_uid != os.getuid()
                or stat.S_IMODE(st.st_mode) != 0o600
            ):
                raise _fail("runner: script fd identity invalid")
            digest = hashlib.sha256()
            total = 0
            while True:
                block = os.read(fd, 65536)
                if not block:
                    break
                total += len(block)
                if total > _MAX_ENTRY_BYTES:
                    raise _fail("runner: script too large")
                digest.update(block)
        finally:
            os.close(fd)
        if digest.hexdigest() != self._entry_sha256:
            raise _fail("runner: script hash not in allowlist")

    def _verify_binary(self) -> None:
        # B entry: a sealed compiled Mach-O. Identity = its own sha256 (not a 0600 script).
        # Rejects symlinks, non-uid ownership, group/other-writable mode, and hash mismatch.
        bp = self._probe_binary
        if bp is None:
            raise _fail("runner: binary entry not configured")
        if Path(bp).is_symlink():
            raise _fail("runner: probe binary must not be a symlink")
        real = os.path.realpath(bp)
        ip = Path(real)
        try:
            item = ip.lstat()
        except OSError:
            raise _fail("runner: probe binary missing") from None
        if not stat.S_ISREG(item.st_mode) or ip.is_symlink():
            raise _fail("runner: probe binary identity invalid")
        if item.st_uid != os.getuid():
            raise _fail("runner: probe binary owner invalid")
        # Fixed 0755 semantics: owner read/write/exec, group/other read/exec only
        # (executable, and never group/other writable).
        if stat.S_IMODE(item.st_mode) & 0o022:
            raise _fail("runner: probe binary mode must not be group/other writable")
        if not (stat.S_IMODE(item.st_mode) & 0o111):
            raise _fail("runner: probe binary must be executable")
        if item.st_size > _MAX_ENTRY_BYTES:
            raise _fail("runner: probe binary too large")
        fd = os.open(str(ip), os.O_RDONLY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            # Re-check identity AFTER opening the fd: catch a same-uid TOCTOU swap
            # where the path resolved to a different object between lstat and open.
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_uid != item.st_uid
                or st.st_dev != item.st_dev
                or st.st_ino != item.st_ino
                or stat.S_IMODE(st.st_mode) != stat.S_IMODE(item.st_mode)
            ):
                raise _fail("runner: probe binary fd identity invalid")
            digest = hashlib.sha256()
            total = 0
            while True:
                block = os.read(fd, 65536)
                if not block:
                    break
                total += len(block)
                if total > _MAX_ENTRY_BYTES:
                    raise _fail("runner: probe binary too large")
                digest.update(block)
        finally:
            os.close(fd)
        if digest.hexdigest() != self._entry_sha256:
            raise _fail("runner: probe binary hash not in allowlist")

    # --- spawn ---
    def _spawn(self, root: Path) -> ProcHandle:
        if self._launches >= self._config.launch_limit:
            raise _fail("runner: launch limit reached")
        self._verify_entry()
        self._launches += 1
        self._ledger.record_stub()
        if self._form == "binary":
            bp = self._probe_binary
            assert bp is not None
            # Sealed binary is launched ONLY inside a generated, hash-bound sandbox
            # profile (no shell, fixed argv). The profile lives inside the controlled
            # root; it is created exclusively (O_EXCL|O_NOFOLLOW, mode 0600) and its
            # sha256 is bound. The identity + content are re-verified immediately
            # BEFORE the spawn, so a replaced profile cannot be used.
            profile_path = self._write_profile(root)
            bound = self._profile_hash(profile_path)
            self._profile_sha256 = bound
            self._verify_profile(profile_path, bound)
            argv = [
                "/usr/bin/sandbox-exec",
                "-f",
                str(profile_path),
                bp,
                *_RECOGNIZE_ARGS,
            ]
        else:
            argv = [self._prefix[0], self._prefix[1], *_RECOGNIZE_ARGS]
        return self._spawner(argv, root, self._child_env(root))

    # --- sandbox profile generation + hash binding (binary entry only) ---
    def _write_profile(self, root: Path) -> Path:
        """Write the approved sandbox profile inside the controlled root.

        Template (as approved): allow default, then deny network and deny
        file-write* EXCEPT the controlled root. Permissions are NOT widened.
        The file is created exclusively (O_EXCL|O_NOFOLLOW) with owner-only mode
        0600, and the resulting identity is verified.
        """
        profile = root / "probe.sb"
        content = (
            b"(version 1)\n"
            b"(allow default)\n"
            b"(deny network*)\n"
            b"(deny file-write*)\n"
            b'(allow file-write* (subpath "' + str(root).encode("utf-8") + b'"))\n'
        )
        # Every OS error exit of this method uses the ESTABLISHED desensitization
        # pattern: a FIXED, value-free message and ``from None``. No path, errno,
        # filename or OS error text ever reaches the external exception surface, and
        # no raw OSError is kept as an implicit cause.
        fd: int | None = None
        close_error = False
        st: os.stat_result | None = None
        try:
            try:
                fd = os.open(
                    str(profile),
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                )
            except OSError:
                raise _fail("runner: sandbox profile create failed") from None
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                raise _fail("runner: sandbox profile chmod failed") from None
            try:
                view = memoryview(content)
                while view:
                    view = view[os.write(fd, view) :]
            except OSError:
                raise _fail("runner: sandbox profile write failed") from None
            try:
                st = os.fstat(fd)
            except OSError:
                raise _fail("runner: sandbox profile stat failed") from None
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    # A close failure must never mask an in-flight error; it is
                    # reported through the same fixed error surface below.
                    close_error = True
        if close_error:
            raise _fail("runner: sandbox profile close failed") from None
        if st is None:
            raise _fail("runner: sandbox profile stat failed") from None
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or stat.S_IMODE(st.st_mode) != 0o600
        ):
            raise _fail("runner: sandbox profile identity invalid")
        return profile

    def _profile_hash(self, profile_path: Path) -> str:
        h = hashlib.sha256()
        h.update(profile_path.read_bytes())
        return h.hexdigest()

    def _verify_profile(self, profile_path: Path, expected_sha: str) -> None:
        """Re-verify the profile identity and content BEFORE the spawn.

        Opens the profile without following symlinks and compares the descriptor
        identity (regular file, owner, mode 0600) and the content hash against the
        bound value. NOTE: this closes the replacement window between the profile
        generation and the spawn; a same-uid TOCTOU window strictly between this
        check and execve() cannot be closed here and is documented as such.

        Every OS error exit (open / read / fstat / close) uses the ESTABLISHED
        desensitization pattern: a FIXED, value-free message and ``from None``. The
        controlled path, the errno, the filename and any OS error text never reach the
        external exception surface, and no raw OSError survives as a cause.
        """
        fd: int | None = None
        close_error = False
        st: os.stat_result | None = None
        h = hashlib.sha256()
        try:
            try:
                fd = os.open(str(profile_path), os.O_RDONLY | os.O_NOFOLLOW)
            except OSError:
                raise _fail("runner: sandbox profile open failed") from None
            try:
                st = os.fstat(fd)
            except OSError:
                raise _fail("runner: sandbox profile stat failed") from None
            try:
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    h.update(chunk)
            except OSError:
                raise _fail("runner: sandbox profile read failed") from None
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    # A close failure must never mask an in-flight error; it is
                    # reported through the same fixed error surface below.
                    close_error = True
        if close_error:
            raise _fail("runner: sandbox profile close failed") from None
        if st is None:
            raise _fail("runner: sandbox profile stat failed") from None
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise _fail("runner: sandbox profile identity invalid")
        if stat.S_IMODE(st.st_mode) != 0o600:
            raise _fail("runner: sandbox profile mode invalid")
        if h.hexdigest() != expected_sha:
            raise _fail("runner: sandbox profile hash mismatch before spawn")

    def _child_env(self, root: Path) -> dict[str, str]:
        return {
            "PATH": "/usr/bin:/bin",
            "LANG": "C",
            "LC_ALL": "C",
            "OCR_PROBE_ROOT": str(root),
            "TMPDIR": str(root / "TMPDIR"),
            "SWIFT_MODULECACHE_PATH": str(root / "SWIFT_MODULECACHE_PATH"),
            "CLANG_MODULE_CACHE_PATH": str(root / "CLANG_MODULE_CACHE_PATH"),
            "XDG_CACHE_HOME": str(root / "XDG_CACHE_HOME"),
        }

    def _real_spawn(self, argv: list[str], root: Path, env: dict[str, str]) -> ProcHandle:
        # Stage-1 zero-real-launch guard: an INDEPENDENT threshold the two code mutations
        # cannot delete. Fires before any subprocess.Popen, so a verified-but-forbidden
        # entry (e.g. test_binary_real_launch_forbidden) never actually launches.
        if self._forbid_real_launch:
            raise RealLaunchForbidden(
                "transport_failure", "runner: real launch forbidden in this configuration"
            )
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except Exception:
            raise _fail("runner: spawn failed") from None
        return _SubprocessHandle(proc)

    # --- census (SINGLE real /bin/ps path; reached only via _real_census which counts) ---
    def _census_ps(self, pgid: int) -> GroupCensus:
        try:
            completed = subprocess.run(
                ["/bin/ps", "-axo", "pid=,pgid=,stat="],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=1,
                check=False,
            )
        except Exception:
            return GroupCensus(complete=False, live=None, error="CENSUS_UNAVAILABLE")
        if completed.returncode != 0 or len(completed.stdout) > 1048576:
            return GroupCensus(complete=False, live=None, error="CENSUS_UNAVAILABLE")
        try:
            text = completed.stdout.decode("utf-8")
        except UnicodeDecodeError:
            return GroupCensus(complete=False, live=None, error="CENSUS_DECODE")
        live: list[int] = []
        for line in text.splitlines():
            parts = line.split()
            if len(parts) != 3:
                return GroupCensus(complete=False, live=None, error="CENSUS_FORMAT")
            try:
                pid = int(parts[0])
                member_pgid = int(parts[1])
            except ValueError:
                return GroupCensus(complete=False, live=None, error="CENSUS_FORMAT")
            if member_pgid == pgid and not parts[2].startswith("Z"):
                live.append(pid)
        return GroupCensus(complete=True, live=live, error=None)

    def _real_census(self, pgid: int) -> GroupCensus:
        # The ONLY path that creates a real /bin/ps; counts helper via the ledger.
        self._ledger.record_helper()
        return self._census_ps(pgid)

    # --- drive loop ---
    def _drive(self, handle: ProcHandle, pgid: int, req: RunnerRequest) -> ControlRecord:
        cfg = self._config
        recognition = min(cfg.recognition_seconds, req.timeout_s)
        stderr_cap = req.max_stderr_bytes
        begun = self._clock()
        stdout = bytearray()
        stderr = bytearray()
        reason: str | None = None
        cancel_at: float | None = None
        term_at: float | None = None
        kill_at: float | None = None
        cancel_status = SignalStatus(False, None)
        term_status = SignalStatus(False, None)
        kill_status = SignalStatus(False, None)
        cancel_census: GroupCensus | None = None
        truncated = False
        max_iters = int(cfg.global_seconds / cfg.poll_seconds) + 16
        iters = 0
        while True:
            iters += 1
            if iters > max_iters:
                if reason is None:
                    reason = "DRIVER_LOOP_GUARD"
                break
            now = self._clock()
            rc = handle.poll()
            exited = rc is not None
            new_out, new_err = handle.read_available()
            for data, is_out in ((new_out, True), (new_err, False)):
                if not data:
                    continue
                target = stdout if is_out else stderr
                cap = cfg.raw_output_bytes if is_out else min(cfg.raw_output_bytes, stderr_cap)
                room = cap - len(target)
                if room <= 0:
                    truncated = True
                    if reason is None:
                        reason = "OUTPUT_LIMIT"
                else:
                    take = data[:room]
                    if len(take) < len(data):
                        truncated = True
                        if reason is None:
                            reason = "OUTPUT_LIMIT"
                    target.extend(take)
            if reason is None:
                if now - begun >= cfg.global_seconds:
                    reason = "GLOBAL_TIME_LIMIT"
                elif now - begun >= recognition:
                    reason = "TIME_LIMIT"
                elif self._root_size_bytes(self._active_root) > cfg.root_bytes:
                    reason = "DISK_LIMIT"
            if reason is not None:
                if cancel_at is None:
                    cancel_at = now
                    cancel_census = self._census(pgid)
                    cancel_status = handle.signal_group(pgid, signal.SIGUSR1)
                elif now - cancel_at >= 0.2 and term_at is None:
                    term_at = now
                    term_status = handle.signal_group(pgid, signal.SIGTERM)
                elif (
                    term_at is not None
                    and now - term_at >= cfg.term_grace_seconds
                    and kill_at is None
                ):
                    kill_at = now
                    kill_status = handle.signal_group(pgid, signal.SIGKILL)
                if (
                    cancel_at is not None
                    and now - cancel_at >= cfg.term_grace_seconds + cfg.drain_seconds + 1
                ):
                    break
            if reason is None and exited and handle.eof():
                break
            self._wait(cfg.poll_seconds)
        leader_wait = self._leader_wait(handle)
        group_census = self._census(pgid)
        return ControlRecord(
            rc=handle.poll(),
            reason=reason,
            stdout=bytes(stdout),
            stderr=bytes(stderr),
            truncated=truncated,
            streams_complete=handle.eof(),
            leader_wait=leader_wait,
            group_census=group_census,
            signal_cancel=cancel_status,
            signal_term=term_status,
            signal_kill=kill_status,
            cancel_census=cancel_census,
        )

    def _root_size_bytes(self, root: Path | None) -> int:
        # Bounded controlled-root size; no symlink follow; stops early past the cap.
        if root is None:
            return 0
        total = 0
        for dirpath, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(dirpath, d))]
            for name in files:
                candidate = os.path.join(dirpath, name)
                if os.path.islink(candidate):
                    continue
                try:
                    total += os.lstat(candidate).st_size
                except OSError:
                    continue
                if total > self._config.root_bytes:
                    return total
        return total

    def _leader_wait(self, handle: ProcHandle) -> str:
        try:
            handle.wait(timeout=2.0)
            return "reaped"
        except subprocess.TimeoutExpired:
            return "timeout"
        except Exception:
            return "error"

    # --- bounded fail-closed cleanup on ALL exit paths (B1) ---
    def _safe_cleanup(self, handle: ProcHandle, root: Path) -> tuple[bool, dict[str, object]]:
        # Bounded fail-closed cleanup: take a full-group census; ONLY if the group is not
        # provably clear (group_clear) do a bounded cancel (USR1 -> TERM -> KILL) with a
        # re-check after each step, reusing the SAME group_clear predicate at every level
        # (unknown / error is never "clear"). Leader exit is confirmed by a bounded wait,
        # RE-TAKEN after the final signal/census (not poll) so a leader that only exits due
        # to TERM/KILL is still reaped. Cleanup is "done" ONLY when the leader is reaped AND
        # the final census is provably clear; otherwise NOT done (never claimed) and the
        # controlled root is PRESERVED (path recorded) for a possibly-still-live process.
        diag: dict[str, object] = {}
        reaped = False
        root_kept = False
        try:
            pid = handle.pid
            leader_reaped = self._bounded_wait(handle)
            census = self._census(pid)
            cancel_signals: list[str] = []
            final = census
            if not _group_clear(census):
                handle.signal_group(pid, signal.SIGUSR1)
                cancel_signals.append("USR1")
                self._wait(0.2)
                c1 = self._census(pid)
                final = c1
                if not _group_clear(c1):
                    handle.signal_group(pid, signal.SIGTERM)
                    cancel_signals.append("TERM")
                    self._wait(self._config.term_grace_seconds)
                    c2 = self._census(pid)
                    final = c2
                    if not _group_clear(c2):
                        handle.signal_group(pid, signal.SIGKILL)
                        cancel_signals.append("KILL")
                        self._wait(self._config.drain_seconds)
                        final = self._census(pid)
            # Re-confirm leader exit AFTER the final signal/census (bounded wait, not poll).
            leader_reaped = self._bounded_wait(handle)
            diag = {
                "leader_reaped": leader_reaped,
                "cancel_signals": cancel_signals,
                "census_live": final.live,
                "census_error": final.error,
                "census_complete": final.complete,
            }
            if leader_reaped and _group_clear(final):
                reaped = True
            else:
                reaped = False
                root_kept = True
        except BaseException:
            diag = {"error": "cleanup-exception"}
            reaped = False
            root_kept = True
        finally:
            try:
                handle.close()
            except BaseException:
                diag["close_error"] = True
                reaped = False
                root_kept = True
            if root_kept:
                diag["root_kept"] = str(root)  # preserve for user handling; do NOT delete
            else:
                try:
                    self._remove_root_checked(root)
                except BaseException:
                    diag["root_remove_error"] = True
                    reaped = False
        self.last_cleanup = diag
        return reaped, diag

    def _bounded_wait(self, handle: ProcHandle) -> bool:
        try:
            handle.wait(timeout=2.0)
            return True
        except Exception:
            return False

    def _check_root(self, root: Path) -> None:
        if self._root_size_bytes(root) > self._config.root_bytes:
            raise _fail("runner: controlled root disk exceeded")

    # --- terminal checks (fail-closed) ---
    def _check_terminal(self, control: ControlRecord) -> None:
        if control.reason is not None:
            raise _fail("runner: not completed cleanly")
        if control.rc is None or control.rc != 0:
            raise _fail("runner: non-zero exit status")
        if control.truncated:
            raise _fail("runner: output exceeded limit")
        if not control.streams_complete:
            raise _fail("runner: output stream incomplete")
        if not control.reaped:
            raise _fail("runner: cleanup unproven")

    def _parse_raw(self, stdout: bytes) -> Mapping[str, object]:
        try:
            text = stdout.decode("utf-8")
        except UnicodeDecodeError:
            raise _fail("runner: stdout is not valid utf-8") from None
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, RecursionError):
            raise _fail("runner: stdout is not valid json") from None
        if not isinstance(parsed, dict):
            raise _fail("runner: payload is not a mapping")
        return parsed

    def _require_probe_pass(self, raw: Mapping[str, object]) -> None:
        if raw.get("status") != "PASS":
            raise _fail("runner: probe status not pass")
        perform = raw.get("perform_count")
        if perform is not None and (
            type(perform) is not int or perform > self._config.perform_limit
        ):
            raise _fail("runner: perform count exceeds limit")

    def _serialize(self, mapping: Mapping[str, object], req: RunnerRequest) -> bytes:
        try:
            data = json.dumps(mapping, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError):
            raise _fail("runner: normalized payload not serializable") from None
        if len(data) > self._config.normalized_output_bytes:
            raise _fail("runner: normalized output exceeded limit")
        if len(data) > req.max_stdout_bytes:
            raise _fail("runner: normalized output exceeds request cap")
        return data


def _descendants(live: list[int], leader_pid: int) -> list[int]:
    return [pid for pid in live if pid != leader_pid]


def _group_clear(census: GroupCensus) -> bool:
    # Unified "provably clear" predicate reused at every cleanup escalation level:
    # complete AND no live members AND no error. Unknown (not complete / live None) and
    # error are NEVER treated as clear.
    return census.complete and census.live == [] and census.error is None


__all__ = [
    "RunnerConfig",
    "VisionProbeRunner",
    "RealLaunchForbidden",
    "ProcessLedger",
    "ProcHandle",
    "SignalStatus",
    "GroupCensus",
    "ControlRecord",
    "CensusFn",
    "SpawnFn",
    "InputSource",
]
