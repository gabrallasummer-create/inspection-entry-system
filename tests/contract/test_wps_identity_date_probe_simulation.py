"""No network: one-attempt state-machine tests with an actual durable sentinel."""

import pytest

from src.adapters.wps.identity_date_probe_candidate import MARKER
from src.adapters.wps.identity_date_probe_simulation import (
    SendMode,
    SimulationOutcome,
    SyntheticRow,
    SyntheticTable,
    run_simulation,
)


def private(tmp_path):
    directory = tmp_path / "ledger"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    return directory


@pytest.mark.parametrize("mode", [SendMode.ACKNOWLEDGED, SendMode.TIMEOUT_AFTER_APPLY])
def test_attempt_precedes_append_and_replay_only_reconciles(tmp_path, mode):
    directory = private(tmp_path)
    table = SyntheticTable(send_mode=mode)
    assert run_simulation(table, directory) is SimulationOutcome.OBSERVED_EXACT
    assert table.send_attempts == 1
    assert run_simulation(table, directory) is SimulationOutcome.OBSERVED_EXACT
    assert table.send_attempts == 1


def test_uncertain_before_apply_is_never_retried(tmp_path):
    directory = private(tmp_path)
    table = SyntheticTable(send_mode=SendMode.TIMEOUT_BEFORE_APPLY)
    assert run_simulation(table, directory) is SimulationOutcome.RECONCILE_ONLY
    table.send_mode = SendMode.ACKNOWLEDGED
    assert run_simulation(table, directory) is SimulationOutcome.RECONCILE_ONLY
    assert table.send_attempts == 1


def test_preexisting_marker_without_ledger_stops(tmp_path):
    directory = private(tmp_path)
    table = SyntheticTable(rows=[SyntheticRow(marker=(MARKER, MARKER))])
    assert run_simulation(table, directory) is SimulationOutcome.STOP
    assert table.send_attempts == 0
    assert not list(directory.iterdir())


def test_existing_ledger_and_duplicate_marker_never_retry(tmp_path):
    directory = private(tmp_path)
    table = SyntheticTable()
    run_simulation(table, directory)
    table.rows.append(table.rows[0])
    assert run_simulation(table, directory) is SimulationOutcome.RECONCILE_ONLY
    assert table.send_attempts == 1


def test_failed_scan_target_and_read_fail_closed(tmp_path):
    directory = private(tmp_path)
    table = SyntheticTable(target_matches_fixture=False)
    assert run_simulation(table, directory) is SimulationOutcome.STOP
    table.target_matches_fixture = True
    table.scan_succeeds = False
    assert run_simulation(table, directory) is SimulationOutcome.STOP
    assert not list(directory.iterdir())
    table.scan_succeeds = True
    table.read_succeeds = False
    assert run_simulation(table, directory) is SimulationOutcome.RECONCILE_ONLY
    table.read_succeeds = True
    assert run_simulation(table, directory) is SimulationOutcome.OBSERVED_EXACT
    assert table.send_attempts == 1


def test_damaged_sentinel_never_appends(tmp_path):
    directory = private(tmp_path)
    (directory / ".x20-identity-date-probe-v1.attempt").write_text("partial")
    table = SyntheticTable()
    assert run_simulation(table, directory) is SimulationOutcome.STOP
    assert table.send_attempts == 0


def test_altered_observed_values_never_claim_exact(tmp_path):
    directory = private(tmp_path)
    table = SyntheticTable()
    run_simulation(table, directory)
    table.rows[0] = SyntheticRow(("x", "x"), ("123", "123"), (MARKER, MARKER))
    assert run_simulation(table, directory) is SimulationOutcome.OBSERVED_OTHER
    assert table.send_attempts == 1


def test_sentinel_is_durable_before_simulated_append(tmp_path, monkeypatch):
    directory = private(tmp_path)
    append = SyntheticTable.append_fixed

    def checked_append(table):
        record = directory / ".x20-identity-date-probe-v1.attempt"
        assert record.is_file()
        assert record.stat().st_size > 0
        append(table)

    monkeypatch.setattr(SyntheticTable, "append_fixed", checked_append)
    table = SyntheticTable()
    assert run_simulation(table, directory) is SimulationOutcome.OBSERVED_EXACT
    assert table.send_attempts == 1
