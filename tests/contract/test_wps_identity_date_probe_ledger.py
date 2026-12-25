"""Offline sentinel contract, including failures and real cross-process races."""

import os
import stat
import subprocess
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from src.adapters.wps import identity_date_probe_ledger as ledger


def _private(tmp_path):
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    return directory


def test_prepare_once_then_reconcile_without_send_authority(tmp_path):
    directory = _private(tmp_path)
    first = ledger.prepare_attempt(directory)
    assert first.state is ledger.AttemptState.PREPARED_OFFLINE
    assert not first.production_authorized
    file = directory / ledger.ATTEMPT_NAME
    recorded = file.read_bytes()
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    for _ in range(3):
        result = ledger.prepare_attempt(directory)
        assert result.state is ledger.AttemptState.RECONCILE_ONLY
        assert not result.production_authorized
        assert file.read_bytes() == recorded
    with pytest.raises(FrozenInstanceError):
        first.production_authorized = True


@pytest.mark.parametrize("contents", [b"", b"partial", b"{}\n", b"corrupt"])
def test_existing_incomplete_or_corrupt_record_stops_and_is_never_overwritten(tmp_path, contents):
    directory = _private(tmp_path)
    file = directory / ledger.ATTEMPT_NAME
    file.write_bytes(contents)
    file.chmod(0o600)
    assert ledger.prepare_attempt(directory).state is ledger.AttemptState.STOP_UNTRUSTED
    assert file.read_bytes() == contents


@pytest.mark.parametrize("kind", ["directory", "fifo", "symlink", "hardlink", "bad_mode"])
def test_nonstandard_existing_record_stops_without_touching_target(tmp_path, kind):
    directory = _private(tmp_path)
    target = tmp_path / "target"
    target.write_bytes(b"protected")
    file = directory / ledger.ATTEMPT_NAME
    if kind == "directory":
        file.mkdir()
    elif kind == "fifo":
        os.mkfifo(file)
    elif kind == "symlink":
        file.symlink_to(target)
    elif kind == "hardlink":
        os.link(target, file)
    else:
        file.write_bytes(ledger._RECORD)
        file.chmod(0o644)
    assert ledger.prepare_attempt(directory).state is ledger.AttemptState.STOP_UNTRUSTED
    assert target.read_bytes() == b"protected"
    assert file.exists() or file.is_symlink()


def test_directory_must_be_owner_only_and_not_symlink(tmp_path):
    directory = _private(tmp_path)
    directory.chmod(0o755)
    assert ledger.prepare_attempt(directory).state is ledger.AttemptState.STOP_UNTRUSTED
    assert not (directory / ledger.ATTEMPT_NAME).exists()
    directory.chmod(0o700)
    alias = tmp_path / "alias"
    alias.symlink_to(directory, target_is_directory=True)
    assert ledger.prepare_attempt(alias).state is ledger.AttemptState.STOP_UNTRUSTED
    assert not (directory / ledger.ATTEMPT_NAME).exists()


@pytest.mark.parametrize("fail_on", [1, 2])
def test_fsync_failure_never_returns_prepared_and_never_reissues(tmp_path, monkeypatch, fail_on):
    directory = _private(tmp_path)
    fsync = os.fsync
    calls = []

    def failing(fd):
        calls.append(fd)
        if len(calls) == fail_on:
            raise OSError("synthetic sync failure")
        fsync(fd)

    monkeypatch.setattr(ledger.os, "fsync", failing)
    assert ledger.prepare_attempt(directory).state is ledger.AttemptState.STOP_UNTRUSTED
    assert (directory / ledger.ATTEMPT_NAME).exists()
    monkeypatch.setattr(ledger.os, "fsync", fsync)
    assert ledger.prepare_attempt(directory).state is ledger.AttemptState.RECONCILE_ONLY


def test_partial_write_stops_and_preserves_crash_evidence(tmp_path, monkeypatch):
    directory = _private(tmp_path)
    original = os.write
    calls = []

    def partial_then_fail(fd, data):
        calls.append(fd)
        if len(calls) == 1:
            return original(fd, data[:4])
        raise OSError("synthetic crash")

    monkeypatch.setattr(ledger.os, "write", partial_then_fail)
    assert ledger.prepare_attempt(directory).state is ledger.AttemptState.STOP_UNTRUSTED
    file = directory / ledger.ATTEMPT_NAME
    partial = file.read_bytes()
    assert len(partial) == 4
    monkeypatch.setattr(ledger.os, "write", original)
    assert ledger.prepare_attempt(directory).state is ledger.AttemptState.STOP_UNTRUSTED
    assert file.read_bytes() == partial


def test_replaced_record_fails_identity_recheck(tmp_path, monkeypatch):
    directory = _private(tmp_path)
    original = ledger._check_contents
    calls = []

    def replace_after_check(directory_fd, fd):
        result = original(directory_fd, fd)
        calls.append(1)
        if len(calls) == 1:
            path = directory / ledger.ATTEMPT_NAME
            path.rename(directory / "original-record")
            path.write_bytes(ledger._RECORD)
            path.chmod(0o600)
        return result

    monkeypatch.setattr(ledger, "_check_contents", replace_after_check)
    assert ledger.prepare_attempt(directory).state is ledger.AttemptState.STOP_UNTRUSTED
    assert (directory / "original-record").exists()
    assert (directory / ledger.ATTEMPT_NAME).exists()


def test_directory_replacement_stops_before_record_creation(tmp_path, monkeypatch):
    directory = _private(tmp_path)
    original = ledger._same_directory
    calls = []

    def replace_before_check(path, fd):
        if not calls:
            calls.append(1)
            path.rename(tmp_path / "old-dir")
            path.mkdir(mode=0o700)
        return original(path, fd)

    monkeypatch.setattr(ledger, "_same_directory", replace_before_check)
    assert ledger.prepare_attempt(directory).state is ledger.AttemptState.STOP_UNTRUSTED
    assert not (directory / ledger.ATTEMPT_NAME).exists()
    assert not (tmp_path / "old-dir" / ledger.ATTEMPT_NAME).exists()


def test_cross_process_race_has_only_one_new_preparation(tmp_path):
    directory = _private(tmp_path)
    repo = str(Path(__file__).resolve().parents[2])
    code = (
        "import sys\n"
        "sys.path.insert(0,sys.argv[2])\n"
        "from pathlib import Path\n"
        "from src.adapters.wps.identity_date_probe_ledger import prepare_attempt\n"
        "print(prepare_attempt(Path(sys.argv[1])).state.value)\n"
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(directory), repo],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(8)
    ]
    results = []
    try:
        for process in procs:
            out, err = process.communicate(timeout=10)
            assert process.returncode == 0, err
            results.append(out.strip())
    finally:
        for process in procs:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
    assert results.count("PREPARED_OFFLINE") == 1
    assert set(results) <= {"PREPARED_OFFLINE", "RECONCILE_ONLY", "STOP_UNTRUSTED"}
    assert ledger.prepare_attempt(directory).state is ledger.AttemptState.RECONCILE_ONLY


def test_file_then_directory_are_synced_before_prepared(tmp_path, monkeypatch):
    directory = _private(tmp_path)
    fsync = os.fsync
    seen = []

    def observe(fd):
        seen.append(stat.S_IFMT(os.fstat(fd).st_mode))
        fsync(fd)

    monkeypatch.setattr(ledger.os, "fsync", observe)
    assert ledger.prepare_attempt(directory).state is ledger.AttemptState.PREPARED_OFFLINE
    assert seen == [stat.S_IFREG, stat.S_IFDIR]


@pytest.mark.parametrize("closed_kind", [stat.S_IFREG, stat.S_IFDIR])
def test_close_failure_never_returns_prepared_and_next_run_never_reissues(
    tmp_path, monkeypatch, closed_kind
):
    directory = _private(tmp_path)
    close = os.close
    failed = []

    def close_then_fail(fd):
        kind = stat.S_IFMT(os.fstat(fd).st_mode)
        close(fd)
        if kind == closed_kind and not failed:
            failed.append(kind)
            raise OSError("synthetic close failure")

    monkeypatch.setattr(ledger.os, "close", close_then_fail)
    assert ledger.prepare_attempt(directory).state is ledger.AttemptState.STOP_UNTRUSTED
    assert failed == [closed_kind]
    monkeypatch.setattr(ledger.os, "close", close)
    assert ledger.prepare_attempt(directory).state is ledger.AttemptState.RECONCILE_ONLY
