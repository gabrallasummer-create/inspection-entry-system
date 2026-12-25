"""Only temporary local authority databases and synthetic audit labels."""

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts.wps_local_authority_admin import _load_grants, main
from src.application.wps_confirmation_record import ConfirmationAction as Action
from src.application.wps_confirmation_record import ConfirmationActor
from src.application.wps_confirmation_record import ConfirmationDomain as Domain
from src.application.wps_local_roster_actor import RosterGrant
from src.infrastructure import wps_authentication_archive as archive_module
from src.infrastructure.wps_authentication_archive import SQLiteAuthenticationArchive
from src.infrastructure.wps_roster_sqlite_store import (
    AuthorityStoreUnavailable,
    SQLiteRosterStore,
    _stamp,
)

NOW = datetime(2026, 10, 19, 8, tzinfo=UTC)
NS = ("synthetic-app", "synthetic-company", "https://example.test", "https://example.test/cb")
ACTOR = ConfirmationActor("synthetic-user", "wps365-local-verified", NOW)


def grant(**overrides):
    args = dict(
        company_id=NS[1],
        actor_id=ACTOR.actor_id,
        actor_source=ACTOR.actor_source,
        action=Action.RECORD_CONFIRM,
        domain=Domain.MODEL_RISK,
        subject_digest="a" * 64,
        scope=frozenset({"write_back"}),
        enabled=True,
        not_before=NOW,
        expires_at=NOW + timedelta(days=8),
    )
    args.update(overrides)
    return RosterGrant(**args)


@pytest.fixture
def stores(tmp_path):
    tmp_path.chmod(0o700)
    roster = SQLiteRosterStore.initialize_new(tmp_path / "roster.db", NS)
    archive = SQLiteAuthenticationArchive.initialize_new(tmp_path / "archive.db", NS)
    return roster, archive


def publish(roster, revision=0, grants=None, now=NOW):
    return roster.publish(
        expected_revision=revision,
        new_grants=(grant(),) if grants is None else grants,
        operator_label="synthetic-maintainer-label",
        reason="synthetic-review",
        published_at=now,
    )


def observe(archive, now=NOW, actor=ACTOR, expiry=None):
    archive._remember(actor=actor, login_expires_at=expiry or NOW + timedelta(minutes=30), now=now)


def test_initialization_reopen_no_overwrite_and_no_constructor_io(stores, monkeypatch):
    r, a = stores
    assert r.read(now=NOW).grants == ()
    assert r.read(now=NOW).revision == "0"
    assert a.lookup(actor=ACTOR, now=NOW) is None
    for store in (r, a):
        assert store.path.stat().st_mode & 0o777 == 0o600
        assert type(store).open_existing(store.path, NS).namespace == NS
        before = store.path.read_bytes()
        with pytest.raises(AuthorityStoreUnavailable):
            type(store).initialize_new(store.path, NS)
        assert store.path.read_bytes() == before
    connect = Mock(side_effect=AssertionError("constructor IO"))
    monkeypatch.setattr(sqlite3, "connect", connect)
    SQLiteRosterStore(r.path, NS)
    SQLiteAuthenticationArchive(a.path, NS)
    assert connect.call_count == 0


@pytest.mark.parametrize("store_kind", [0, 1])
@pytest.mark.parametrize(
    "fault",
    [
        "version",
        "application",
        "extra-table",
        "namespace",
        "missing-meta",
        "mode",
        "symlink",
        "missing",
        "hardlink",
        "directory",
    ],
)
def test_bad_store_is_rejected_without_repair(stores, tmp_path, store_kind, fault):
    store = stores[store_kind]
    if fault in {"version", "application", "extra-table", "namespace", "missing-meta"}:
        with sqlite3.connect(store.path) as c:
            if fault == "version":
                c.execute("PRAGMA user_version=99")
            elif fault == "application":
                c.execute("PRAGMA application_id=7")
            elif fault == "extra-table":
                c.execute("CREATE TABLE extra(x)")
            elif fault == "namespace":
                c.execute("UPDATE metadata SET namespace='wrong'")
            else:
                c.execute("DELETE FROM metadata")
    elif fault == "mode":
        store.path.chmod(0o644)
    elif fault == "symlink":
        other = tmp_path / "held"
        store.path.rename(other)
        store.path.symlink_to(other)
    elif fault == "hardlink":
        os.link(store.path, tmp_path / "alias")
    elif fault == "directory":
        store.path.unlink()
        store.path.mkdir()
    else:
        store.path.unlink()
    before = store.path.read_bytes() if store.path.is_file() else None
    with pytest.raises(AuthorityStoreUnavailable) as error:
        type(store).open_existing(store.path, NS)
    assert str(error.value) == "LOCAL_AUTHORITY_UNAVAILABLE" and error.value.__cause__ is None
    if before is not None:
        assert store.path.read_bytes() == before


@pytest.mark.parametrize(
    "value,err", [(True, TypeError), (1.0, TypeError), (-1, ValueError), (2**63 - 1, ValueError)]
)
def test_revision_guard_is_before_write(stores, value, err):
    r, _ = stores
    before = r.path.read_bytes()
    with pytest.raises(err):
        publish(r, value)
    assert r.path.read_bytes() == before


def test_publish_empty_revision_rechecks_and_read_only_sql(stores, monkeypatch):
    r, _ = stores
    assert publish(r) == 1
    original = r._connect
    statements = []

    def connect(write):
        assert write is False
        c = original(write)
        c.set_trace_callback(statements.append)
        return c

    monkeypatch.setattr(r, "_connect", connect)
    for offset in (1, 2):
        snap = r.read(now=NOW + timedelta(seconds=offset))
        assert snap.observed_at == NOW + timedelta(seconds=offset)
        assert snap.grants == (grant(),)
    assert statements and all(
        x.split()[0].upper() in {"SELECT", "PRAGMA", "BEGIN", "ROLLBACK"} for x in statements
    )
    monkeypatch.setattr(r, "_connect", original)
    assert publish(r, 1, (), NOW + timedelta(seconds=3)) == 2
    assert r.read(now=NOW + timedelta(seconds=3)).grants == ()
    with sqlite3.connect(r.path) as c:
        assert c.execute("SELECT count(*) FROM revision").fetchone() == (2,)
        assert c.execute("SELECT count(*) FROM grant WHERE revision=1").fetchone() == (1,)


@pytest.mark.parametrize(
    "fault",
    [
        "duplicate",
        "company",
        "rollback-time",
        "stale-cas",
        "bad-digest",
        "bad-time",
        "bad-scope",
        "bad-link",
        "future-publish",
    ],
)
def test_invalid_or_corrupt_revision_fails_closed(stores, fault):
    r, _ = stores
    publish(r)
    if fault == "duplicate":
        with pytest.raises(ValueError):
            publish(r, 1, (grant(), grant()))
    elif fault == "company":
        with pytest.raises(ValueError):
            publish(r, 1, (grant(company_id="other"),))
    elif fault == "rollback-time":
        with pytest.raises(AuthorityStoreUnavailable):
            publish(r, 1, (), NOW - timedelta(seconds=1))
    elif fault == "stale-cas":
        with pytest.raises(AuthorityStoreUnavailable):
            publish(r, 0, ())
    else:
        with sqlite3.connect(r.path) as c:
            if fault == "bad-digest":
                c.execute("UPDATE revision SET content_digest='bad'")
            elif fault == "bad-time":
                c.execute("UPDATE grant SET not_before='2026-10-19T08:00:00Z'")
            elif fault == "bad-scope":
                c.execute("UPDATE grant SET scope_json=?", ('["z","a"]',))
            elif fault == "bad-link":
                c.execute("UPDATE revision SET previous_revision=99")
        with pytest.raises(AuthorityStoreUnavailable):
            r.read(now=NOW - timedelta(seconds=1) if fault == "future-publish" else NOW)


def test_publish_mid_write_failure_rolls_back_and_concurrent_cas(stores, monkeypatch):
    r, _ = stores

    class Broken(sqlite3.Connection):
        def executemany(self, *args, **kwargs):
            raise sqlite3.OperationalError("synthetic-after-revision-insert")

    original = r._connect
    monkeypatch.setattr(
        r, "_connect", lambda write: sqlite3.connect(r.path, isolation_level=None, factory=Broken)
    )
    with pytest.raises(AuthorityStoreUnavailable):
        publish(r)
    monkeypatch.setattr(r, "_connect", original)
    assert r.read(now=NOW).revision == "0"
    with sqlite3.connect(r.path) as c:
        assert c.execute("SELECT count(*) FROM revision").fetchone() == (0,)

    def attempt(_):
        try:
            return publish(SQLiteRosterStore(r.path, NS))
        except AuthorityStoreUnavailable:
            return "denied"

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert results.count(1) == 1 and results.count("denied") == 1
    assert r.read(now=NOW).revision == "1"


def test_archive_idempotence_conflict_capacity_and_time_rollback(stores, monkeypatch):
    _, a = stores
    observe(a)
    observe(a, NOW + timedelta(seconds=4))
    item = a.lookup(actor=ACTOR, now=NOW + timedelta(hours=1))
    assert item.observed_at == NOW and item.retain_until == NOW + timedelta(days=7)
    with sqlite3.connect(a.path) as c:
        assert c.execute("SELECT count(*) FROM observation").fetchone() == (1,)
    with pytest.raises(AuthorityStoreUnavailable):
        observe(a, expiry=NOW + timedelta(minutes=29))
    monkeypatch.setattr(archive_module, "_CAPACITY", 1)
    observe(a, NOW + timedelta(seconds=5))
    other = ConfirmationActor("other", "wps365-local-verified", NOW)
    with pytest.raises(AuthorityStoreUnavailable):
        observe(a, actor=other)
    with pytest.raises(AuthorityStoreUnavailable):
        observe(
            a,
            NOW - timedelta(microseconds=1),
            actor=ConfirmationActor("other", "wps365-local-verified", NOW - timedelta(seconds=10)),
        )


@pytest.mark.parametrize(
    "column,value",
    [
        ("material_digest", "wrong"),
        ("login_expires_at", "wrong"),
        ("observed_at", "wrong"),
        ("retain_until", "wrong"),
        ("authenticated_at", "wrong"),
    ],
)
def test_archive_corruption_is_not_missing(stores, column, value):
    _, a = stores
    observe(a)
    with sqlite3.connect(a.path) as c:
        c.execute(f"UPDATE observation SET {column}=?", (value,))
    # A changed key is a missing exact tuple, not evidence that another row is clean.
    if column == "authenticated_at":
        assert a.lookup(actor=ACTOR, now=NOW) is None
    else:
        with pytest.raises(AuthorityStoreUnavailable):
            a.lookup(actor=ACTOR, now=NOW)


def test_archive_boundary_missing_historical_no_writes_and_independent_process(stores, monkeypatch):
    _, a = stores
    observe(a)
    assert a.lookup(actor=ACTOR, now=NOW + timedelta(days=7)) is None
    assert a.lookup(actor=ACTOR, now=NOW - timedelta(microseconds=1)) is None
    assert (
        a.lookup(
            actor=ConfirmationActor(ACTOR.actor_id, ACTOR.actor_source, NOW + timedelta(seconds=1)),
            now=NOW,
        )
        is None
    )
    statements = []
    original = a._connect

    def connect(write):
        assert not write
        c = original(write)
        c.set_trace_callback(statements.append)
        return c

    monkeypatch.setattr(a, "_connect", connect)
    assert a.lookup(actor=ACTOR, now=NOW + timedelta(days=1)).actor == ACTOR
    assert statements and all(
        x.split()[0].upper() in {"SELECT", "PRAGMA", "BEGIN", "ROLLBACK"} for x in statements
    )
    code = """import sys,json
from pathlib import Path
from datetime import datetime,UTC,timedelta
sys.path.insert(0,sys.argv[1])
from src.infrastructure.wps_authentication_archive import SQLiteAuthenticationArchive
from src.application.wps_confirmation_record import ConfirmationActor
a=SQLiteAuthenticationArchive.open_existing(Path(sys.argv[2]),tuple(json.loads(sys.argv[3])))
n=datetime(2026,10,19,8,tzinfo=UTC)
r=a.lookup(actor=ConfirmationActor('synthetic-user','wps365-local-verified',n),now=n+timedelta(days=1))
print(r.actor.actor_id)"""
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            code,
            str(Path(__file__).resolve().parents[2]),
            str(a.path),
            json.dumps(NS),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0 and result.stdout.strip() == ACTOR.actor_id


def test_archive_insert_failure_rolls_back(stores, monkeypatch):
    _, a = stores

    class Broken(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql.startswith("UPDATE metadata"):
                raise sqlite3.OperationalError("synthetic-commit-fail")
            return super().execute(sql, *args, **kwargs)

    monkeypatch.setattr(
        a, "_connect", lambda write: sqlite3.connect(a.path, isolation_level=None, factory=Broken)
    )
    with pytest.raises(AuthorityStoreUnavailable):
        observe(a)
    with sqlite3.connect(a.path) as c:
        assert c.execute("SELECT count(*) FROM observation").fetchone() == (0,)
        assert c.execute("SELECT last_observed_at FROM metadata").fetchone() == (None,)


@pytest.mark.parametrize(
    "raw",
    [
        "{}",
        '[{"a":1,"a":2}]',
        "[NaN]",
        "[Infinity]",
        '[{"unknown":true}]',
        "[null]",
        '"x"',
        " " * (1024 * 1024 + 1),
    ],
)
def test_cli_rejects_bad_json_before_open(tmp_path, raw, monkeypatch):
    p = tmp_path / "grants.json"
    p.write_text(raw)
    with pytest.raises((ValueError, TypeError, KeyError)):
        _load_grants(p)


def test_cli_initialize_publish_check_and_no_auth_observation_command(tmp_path, capsys):
    from src.application.wps_login import APP_ID, COMPANY_ID

    tmp_path.chmod(0o700)
    r = tmp_path / "r"
    a = tmp_path / "a"
    origin = "https://example.test"
    flags = [
        "--roster",
        str(r),
        "--archive",
        str(a),
        "--company-id",
        COMPANY_ID,
        "--app-id",
        APP_ID,
        "--origin",
        origin,
        "--redirect-uri",
        origin + "/auth/wps/callback",
    ]
    assert main(["init-roster", *flags]) == 0
    assert main(["init-archive", *flags]) == 0
    assert main(["check", *flags]) == 0
    before = r.read_bytes()
    assert main(["init-roster", *flags]) == 1
    assert r.read_bytes() == before
    p = tmp_path / "empty.json"
    p.write_text("[]")
    assert (
        main(
            [
                "publish-roster",
                *flags,
                "--grants",
                str(p),
                "--expected-revision",
                "0",
                "--operator-label",
                "synthetic-operator",
                "--reason",
                "synthetic-empty-revoke",
                "--published-at",
                _stamp(NOW),
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "content_digest" in output and "synthetic-operator" not in output
    with pytest.raises(SystemExit):
        main(["remember-authentication", *flags])
    with sqlite3.connect(a) as c:
        assert c.execute("SELECT count(*) FROM observation").fetchone() == (0,)


def test_future_expected_revision_is_not_allowed_to_skip_cas(stores):
    r, _ = stores
    publish(r)
    before = r.path.read_bytes()
    with pytest.raises(AuthorityStoreUnavailable):
        publish(r, 2, ())
    assert r.path.read_bytes() == before
    assert r.read(now=NOW).revision == "1"


def test_cold_import_and_constructor_do_not_open_databases_or_files(tmp_path):
    project = str(Path(__file__).resolve().parents[2])
    # Normal loader reads are necessary. Stubs detect actual business function calls,
    # not all interpreter/import machinery IO. Dependency-loader reads are allowed
    # only while the new module anchor is an AST import line. This proves this window only.
    code = """import sys,sqlite3,builtins,ast
from pathlib import Path
sys.path.insert(0,sys.argv[1])
root=Path(sys.argv[1])
names=['src/infrastructure/wps_roster_sqlite_store.py','src/infrastructure/wps_authentication_archive.py','src/application/wps_local_authority_sources.py','scripts/wps_local_authority_admin.py']
imports={}
for name in names:
    path=root/name
    tree=ast.parse(path.read_text())
    imports[str(path.resolve())]={
        line for n in ast.walk(tree)
        if isinstance(n,(ast.Import,ast.ImportFrom))
        for line in range(n.lineno,n.end_lineno+1)
    }
original=builtins.open
allowed_loader_reads=[]
def guarded(*a,**k):
    frame=sys._getframe(1)
    while frame:
        filename=str(Path(frame.f_code.co_filename).absolute())
        if filename in imports:
            if frame.f_code.co_name=='<module>' and frame.f_lineno in imports[filename]:
                allowed_loader_reads.append(str(a[0]) if a else '')
            else:
                raise AssertionError('new-module business file IO')
        frame=frame.f_back
    return original(*a,**k)
def forbidden(*a,**k): raise AssertionError('database connection during import')
sqlite3.connect=forbidden
builtins.open=guarded
import src.application.wps_local_authority_sources
import scripts.wps_local_authority_admin
print('COLD_IMPORT_OK')
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, project], capture_output=True, text=True
    )
    assert result.returncode == 0 and result.stdout.strip() == "COLD_IMPORT_OK"


def test_parent_permissions_and_schema_mixing_are_rejected(tmp_path):
    tmp_path.chmod(0o755)
    with pytest.raises(AuthorityStoreUnavailable):
        SQLiteRosterStore.initialize_new(tmp_path / "denied", NS)
    assert not (tmp_path / "denied").exists()
    tmp_path.chmod(0o700)
    r = SQLiteRosterStore.initialize_new(tmp_path / "r", NS)
    with pytest.raises(AuthorityStoreUnavailable):
        SQLiteAuthenticationArchive.open_existing(r.path, NS)


def test_cleanup_always_attempts_close_even_after_rollback_error(stores, monkeypatch):
    r, _ = stores
    calls = []

    class Broken(sqlite3.Connection):
        def rollback(self):
            calls.append("rollback")
            raise sqlite3.OperationalError("synthetic-rollback-error")

        def close(self):
            calls.append("close")
            return super().close()

    monkeypatch.setattr(
        r, "_connect", lambda write: sqlite3.connect(r.path, isolation_level=None, factory=Broken)
    )
    with pytest.raises(AuthorityStoreUnavailable):
        r.read(now=NOW)
    assert calls == ["rollback", "close"]
