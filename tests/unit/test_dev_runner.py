"""Contract tests for the dev runner: signal cleanup and the port precheck.

These tests never touch real sockets: the probes are injected, so they stay
inside the disable-socket test suite and only exercise the decision logic.
"""

import signal

import pytest

from scripts.dev import (
    HANDLED_SIGNALS,
    PortStatus,
    classify_port,
    conflict_message,
    install_signal_handlers,
    stop_signal,
)


def test_every_catchable_termination_signal_is_trapped():
    assert set(HANDLED_SIGNALS) == {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}


def test_install_signal_handlers_registers_all_signals_with_the_cleanup_handler():
    registered: dict[signal.Signals, object] = {}

    def record(signum: int, handler: object) -> None:
        registered[signal.Signals(signum)] = handler

    install_signal_handlers(register=record)

    assert set(registered) == set(HANDLED_SIGNALS)
    assert all(handler is stop_signal for handler in registered.values())


def test_stop_signal_reaches_the_cleanup_branch():
    with pytest.raises(KeyboardInterrupt):
        stop_signal(signal.SIGHUP, None)


@pytest.mark.parametrize(
    ("accepts_connection", "can_bind", "expected"),
    [
        (True, True, PortStatus.LISTENER),
        (True, False, PortStatus.LISTENER),
        (False, True, PortStatus.FREE),
        (False, False, PortStatus.UNBINDABLE),
    ],
)
def test_classify_port_prefers_a_live_listener_over_bindability(
    accepts_connection: bool, can_bind: bool, expected: PortStatus
):
    assert (
        classify_port(
            8000,
            accepts_connection=lambda _port: accepts_connection,
            can_bind=lambda _port: can_bind,
        )
        is expected
    )


def test_restart_after_a_clean_stop_is_not_reported_as_someone_elses_port():
    """TIME_WAIT leftovers refuse connections but stay bindable, so they are free."""

    status = classify_port(
        8000, accepts_connection=lambda _port: False, can_bind=lambda _port: True
    )

    assert status is PortStatus.FREE
    assert conflict_message(8000, status) is None


def test_a_live_listener_is_refused_without_terminating_anything():
    status = classify_port(5173, accepts_connection=lambda _port: True, can_bind=lambda _port: True)

    assert status is PortStatus.LISTENER
    message = conflict_message(5173, status)
    assert message is not None
    assert "live listener" in message
    assert "Nothing was terminated" in message


def test_unbindable_port_reports_a_draining_state_instead_of_blaming_an_owner():
    status = classify_port(
        8000, accepts_connection=lambda _port: False, can_bind=lambda _port: False
    )

    assert status is PortStatus.UNBINDABLE
    message = conflict_message(8000, status)
    assert message is not None
    assert "cannot be bound" in message
