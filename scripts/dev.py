"""Run both local servers and stop owned process groups on exit or child failure."""

import enum
import os
import signal
import socket
import subprocess
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from time import sleep
from types import FrameType

ROOT = Path(__file__).resolve().parents[1]
PORTS = (8000, 5173)

# Catchable termination signals. SIGKILL is deliberately out of scope: neither a
# Python signal handler nor atexit can run once a process is SIGKILLed.
HANDLED_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

SignalHandler = Callable[[int, FrameType | None], None]


class PortStatus(enum.StrEnum):
    """Why a local port may or may not be usable for the dev servers."""

    FREE = "free"
    LISTENER = "listener"
    UNBINDABLE = "unbindable"


def stop_signal(signum: int, frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def install_signal_handlers(
    register: Callable[[int, SignalHandler], object] = signal.signal,
) -> tuple[signal.Signals, ...]:
    """Trap every catchable termination signal so the cleanup branch always runs."""

    for sig in HANDLED_SIGNALS:
        register(sig, stop_signal)
    return HANDLED_SIGNALS


def port_accepts_connection(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    """True when a live server is listening; the only case that must block startup."""

    with socket.socket() as probe:
        probe.settimeout(timeout)
        try:
            probe.connect((host, port))
        except OSError:
            return False
        return True


def port_can_bind(port: int, host: str = "127.0.0.1") -> bool:
    """True when the port can be bound; SO_REUSEADDR tolerates TIME_WAIT leftovers."""

    with socket.socket() as probe:
        try:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((host, port))
        except OSError:
            return False
        return True


def classify_port(
    port: int,
    *,
    accepts_connection: Callable[[int], bool] = port_accepts_connection,
    can_bind: Callable[[int], bool] = port_can_bind,
) -> PortStatus:
    """A live listener outranks bindability, so a real owner is never displaced.

    A freshly stopped server leaves TIME_WAIT sockets behind: they refuse
    connections but remain bindable with SO_REUSEADDR, which is "free", not "in
    use by someone else".
    """

    if accepts_connection(port):
        return PortStatus.LISTENER
    if can_bind(port):
        return PortStatus.FREE
    return PortStatus.UNBINDABLE


def conflict_message(port: int, status: PortStatus) -> str | None:
    if status is PortStatus.LISTENER:
        return (
            f"Port {port} has a live listener; stop its owner before make dev. "
            "Nothing was terminated."
        )
    if status is PortStatus.UNBINDABLE:
        return f"Port {port} cannot be bound right now; wait a moment and retry make dev."
    return None


def main() -> int:
    install_signal_handlers()
    for port in PORTS:
        status = classify_port(port)
        message = conflict_message(port, status)
        if message is not None:
            print(message, file=sys.stderr)
            return 1

    children: list[subprocess.Popen[bytes]] = []
    try:
        children.append(
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "src.api.main:create_app",
                    "--factory",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "8000",
                    "--no-access-log",
                ],
                cwd=ROOT,
                start_new_session=True,
            )
        )
        children.append(
            subprocess.Popen(
                [os.environ.get("NPM", "npm"), "run", "dev", "--", "--host", "127.0.0.1"],
                cwd=ROOT / "web",
                start_new_session=True,
            )
        )
        print("Local preview: http://127.0.0.1:5173 | API: http://127.0.0.1:8000", flush=True)
        while all(child.poll() is None for child in children):
            sleep(0.2)
        print("A development server exited; stopping both servers.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        for child in children:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGTERM)
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()


if __name__ == "__main__":
    raise SystemExit(main())
