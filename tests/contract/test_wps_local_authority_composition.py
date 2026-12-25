"""Actual existing modules, synthetic identity and temporary SQLite only."""

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
import test_wps_confirmation_gate as gate_fixture
import test_wps_confirmation_record as record_fixture
import test_wps_login_authentication_time as login_fixture
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from src.adapters.wps.confirmation_record import (
    WpsConfirmationRecord,
    create_wps_confirmation_tables,
)
from src.adapters.wps.ports import SyncStatus
from src.application.wps_confirmation_context import confirmation_subject_digest
from src.application.wps_confirmation_gate import RecordConfirmationGate
from src.application.wps_confirmation_record import (
    AuthorizationDenial,
    AuthorizationGrant,
    AuthorizationQuery,
    ConfirmationActor,
    DenialCode,
    FailureCode,
    PresentedRole,
    record_confirmation,
    revoke_confirmation,
)
from src.application.wps_confirmation_record import ConfirmationAction as Action
from src.application.wps_confirmation_record import ConfirmationDomain as Domain
from src.application.wps_local_authority_sources import (
    AuthoritySourcesConfig,
    LoginActorEvidenceSource,
    SQLiteRosterSource,
    build_local_confirmation_provider,
)
from src.application.wps_local_roster_actor import RosterGrant
from src.application.wps_login import (
    APP_ID,
    COMPANY_ID,
    LoginConfig,
    LoginService,
)
from src.application.wps_login_store import MemoryLoginStore, NamespaceConfig
from src.infrastructure.wps_authentication_archive import SQLiteAuthenticationArchive
from src.infrastructure.wps_login_sqlite_store import SQLiteLoginStore
from src.infrastructure.wps_roster_sqlite_store import SQLiteRosterStore

NOW = datetime(2026, 10, 19, 8, tzinfo=UTC)
ORIGIN = "https://inspection.example.test"
SOURCE = "wps365-local-verified"


class Client:
    client_id = APP_ID
    redirect_uri = ORIGIN + "/auth/wps/callback"
    user = "synthetic-user"

    def authorization_url(self, state):
        return "https://example.test/authorize?state=" + state

    def authenticate(self, code):
        from src.adapters.wps.user_oauth import UserIdentity

        return UserIdentity(COMPANY_ID, self.user)


class Env:
    def __init__(self, path, kind="memory", now=NOW):
        path.chmod(0o700)
        self.clock = [now.timestamp()]
        self.config = AuthoritySourcesConfig(
            company_id=COMPANY_ID, app_id=APP_ID, origin=ORIGIN, redirect_uri=Client.redirect_uri
        )
        self.roster = SQLiteRosterStore.initialize_new(path / "roster", self.config.namespace)
        self.archive = SQLiteAuthenticationArchive.initialize_new(
            path / "archive", self.config.namespace
        )
        ns = NamespaceConfig(APP_ID, COMPANY_ID, ORIGIN, Client.redirect_uri, 10)
        if kind == "memory":
            store = MemoryLoginStore(ns)
        elif kind == "v2":
            store = SQLiteLoginStore.initialize_new(path / "login", ns)
        else:
            store = login_fixture.create_v1(path / "login")
        self.client = Client()
        self.service = LoginService(
            LoginConfig(Client.redirect_uri, ORIGIN, 10),
            self.client,
            clock=lambda: self.clock[0],
            store=store,
        )
        self.sid = login_fixture.login(self.service)
        self.actor = ConfirmationActor("synthetic-user", SOURCE, now)
        self.engine = create_engine(f"sqlite:///{path / 'business'}")
        create_wps_confirmation_tables(self.engine)
        self.session = Session(self.engine, expire_on_commit=False)

    def provider(self, historical=False):
        return build_local_confirmation_provider(
            config=self.config,
            roster_store=self.roster,
            archive=self.archive,
            login_service=None if historical else self.service,
            session_id=None if historical else self.sid,
        )

    def query(self, action=Action.RECORD_CONFIRM, now=NOW, actor=None):
        return AuthorizationQuery(
            action,
            Domain.MODEL_RISK,
            "a" * 64,
            frozenset({"write_back"}),
            actor,
            PresentedRole.CONFIRMED_BY if action is Action.VERIFY_CONFIRM else None,
            now,
        )

    def publish(self, binding=None, grants=None, now=NOW):
        if grants is None:
            grants = tuple(
                RosterGrant(
                    COMPANY_ID,
                    self.actor.actor_id,
                    SOURCE,
                    action,
                    binding.domain if binding else Domain.MODEL_RISK,
                    confirmation_subject_digest(binding.subject) if binding else "a" * 64,
                    binding.scope if binding else frozenset({"write_back"}),
                    True,
                    now,
                    now + timedelta(days=8),
                )
                for action in [Action.RECORD_CONFIRM, Action.REVOKE_CONFIRM]
            )
        current = int(self.roster.read(now=now).revision)
        return self.roster.publish(
            expected_revision=current,
            new_grants=grants,
            operator_label="synthetic-maintainer",
            reason="synthetic-reviewed",
            published_at=now,
        )

    def close(self):
        self.session.close()
        self.engine.dispose()


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    try:
        yield e
    finally:
        e.close()


def denied(value, code):
    assert isinstance(value, AuthorizationDenial) and value.code is code


@pytest.mark.parametrize("kind", ["memory", "v1", "v2"])
def test_a4_real_login_and_legacy_missing_material(tmp_path, kind):
    e = Env(tmp_path, kind)
    try:
        e.publish()
        result = e.provider().authorize(e.query())
        if kind == "v1":
            denied(result, DenialCode.PROVIDER_UNAVAILABLE)
            assert e.service.me(e.sid).authenticated_at is None
        else:
            assert isinstance(result, AuthorizationGrant) and result.actor == e.actor
            with sqlite3.connect(e.archive.path) as c:
                row = c.execute("SELECT * FROM observation").fetchone()
                assert row[1:4] == (
                    e.actor.actor_id,
                    SOURCE,
                    NOW.isoformat(timespec="microseconds"),
                )
                assert not any(x in str(row) for x in [e.sid, e.service.me(e.sid).csrf_token])
        assert "session_id" not in repr(e.provider()._identity_source)
    finally:
        e.close()


@pytest.mark.parametrize("value", [None, True, -1, float("nan"), float("inf"), "1000", {}, 1e300])
def test_a4_invalid_material_is_denied_not_filled(env, monkeypatch, value):
    env.publish()
    view = env.service.me(env.sid)
    monkeypatch.setattr(env.service, "me", lambda sid: replace(view, authenticated_at=value))
    denied(env.provider().authorize(env.query()), DenialCode.PROVIDER_UNAVAILABLE)
    with sqlite3.connect(env.archive.path) as c:
        assert c.execute("SELECT count(*) FROM observation").fetchone() == (0,)


@pytest.mark.parametrize("fault", ["company", "wide", "future", "expired", "none-expiry"])
def test_a4_current_identity_constraints(env, monkeypatch, fault):
    env.publish()
    v = env.service.me(env.sid)
    if fault == "company":
        v = replace(v, identity=replace(v.identity, company_id="other"))
    elif fault == "wide":
        v = replace(v, identity=replace(v.identity, user_id="x" * 65))
    elif fault == "future":
        v = replace(v, authenticated_at=env.clock[0] + 1)
    elif fault == "expired":
        v = replace(v, expires_at=env.clock[0])
    else:
        v = replace(v, expires_at=None)
    monkeypatch.setattr(env.service, "me", lambda sid: v)
    denied(env.provider().authorize(env.query()), DenialCode.PROVIDER_UNAVAILABLE)


def test_a5_provider_current_vs_history_whole_actor_and_never_current_me(env, monkeypatch):
    env.publish()
    assert isinstance(env.provider().authorize(env.query()), AuthorizationGrant)
    # A different active browser must never replace the presented historical actor.
    env.client.user = "synthetic-browser-B"
    env.sid = login_fixture.login(env.service)
    spy = Mock(side_effect=AssertionError("VERIFY must not call current me"))
    monkeypatch.setattr(env.service, "me", spy)
    p = env.provider()
    assert isinstance(
        p.authorize(env.query(Action.VERIFY_CONFIRM, actor=env.actor)), AuthorizationGrant
    )
    for changed in [
        replace(env.actor, actor_id="other"),
        replace(env.actor, actor_source="other"),
        replace(env.actor, authenticated_at=NOW - timedelta(microseconds=1)),
        replace(env.actor, authenticated_at=NOW + timedelta(microseconds=1)),
    ]:
        denied(
            p.authorize(env.query(Action.VERIFY_CONFIRM, actor=changed)),
            DenialCode.PROVIDER_UNAVAILABLE,
        )
    assert spy.call_count == 0


@pytest.mark.parametrize("lifecycle", ["expired", "logout", "rotation"])
def test_a6_historical_proof_survives_session_but_not_current_permission(env, lifecycle):
    env.publish()
    assert isinstance(env.provider().authorize(env.query()), AuthorizationGrant)
    if lifecycle == "expired":
        env.clock[0] += 1800
    elif lifecycle == "logout":
        env.service.logout(env.sid, env.service.me(env.sid).csrf_token, ORIGIN)
    else:
        login_fixture.login(env.service, old=env.sid)
    when = datetime.fromtimestamp(env.clock[0], UTC)
    denied(env.provider().authorize(env.query(now=when)), DenialCode.PROVIDER_UNAVAILABLE)
    historical = env.provider(True)
    assert isinstance(
        historical.authorize(env.query(Action.VERIFY_CONFIRM, now=when, actor=env.actor)),
        AuthorizationGrant,
    )
    env.publish(grants=(), now=when)
    denied(
        historical.authorize(env.query(Action.VERIFY_CONFIRM, now=when, actor=env.actor)),
        DenialCode.PROVIDER_DENIED,
    )


@pytest.mark.parametrize("boundary", ["login", "retain"])
def test_a6_minimum_window_endpoints(env, monkeypatch, boundary):
    env.publish()
    v = env.service.me(env.sid)
    end = NOW + timedelta(minutes=30) if boundary == "login" else NOW + timedelta(days=7)
    # Explicit trusted-source boundary fixture only: normal sessions remain 30 minutes.
    if boundary == "retain":
        v = replace(v, expires_at=(NOW + timedelta(days=8)).timestamp())
    monkeypatch.setattr(env.service, "me", lambda sid: v)
    before = end - timedelta(microseconds=1)
    assert isinstance(env.provider().authorize(env.query(now=before)), AuthorizationGrant)
    denied(env.provider().authorize(env.query(now=end)), DenialCode.PROVIDER_UNAVAILABLE)
    if boundary == "retain":
        denied(
            env.provider(True).authorize(
                env.query(Action.VERIFY_CONFIRM, now=end, actor=env.actor)
            ),
            DenialCode.PROVIDER_UNAVAILABLE,
        )


def test_a7_observation_side_effect_is_not_business_confirmation(env):
    binding = record_fixture.make_binding()
    result = record_confirmation(
        session=env.session,
        provider=env.provider(),
        binding=binding,
        record_id="synthetic-denied",
        expires_at=NOW + timedelta(hours=1),
        now=NOW,
    )
    assert not result.written and result.code is DenialCode.PROVIDER_DENIED
    assert env.session.execute(select(WpsConfirmationRecord.record_id)).all() == []
    env.session.rollback()
    assert env.archive.lookup(actor=env.actor, now=NOW) is not None
    env.publish(binding)
    assert record_confirmation(
        session=env.session,
        provider=env.provider(),
        binding=binding,
        record_id="synthetic-rollback",
        expires_at=NOW + timedelta(hours=1),
        now=NOW,
    ).written
    env.session.rollback()
    assert env.session.execute(select(WpsConfirmationRecord.record_id)).all() == []
    assert env.archive.lookup(actor=env.actor, now=NOW) is not None


@pytest.mark.parametrize(
    "fault,code",
    [
        ("missing-row", DenialCode.PROVIDER_UNAVAILABLE),
        ("missing-file", DenialCode.PROVIDER_RAISED),
        ("corrupt", DenialCode.PROVIDER_RAISED),
        ("io", DenialCode.PROVIDER_RAISED),
    ],
)
def test_a5_source_failure_mapping(env, monkeypatch, fault, code):
    env.publish()
    if fault != "missing-row":
        assert isinstance(env.provider().authorize(env.query()), AuthorizationGrant)
    if fault == "missing-file":
        env.archive.path.unlink()
    elif fault == "corrupt":
        with sqlite3.connect(env.archive.path) as c:
            c.execute("UPDATE observation SET material_digest='wrong'")
    elif fault == "io":
        monkeypatch.setattr(
            env.archive, "_connect", Mock(side_effect=sqlite3.OperationalError("SECRET_PATH"))
        )
    result = env.provider(True).authorize(env.query(Action.VERIFY_CONFIRM, actor=env.actor))
    denied(result, code)
    assert "SECRET" not in repr(result)


@pytest.mark.parametrize("reason", ["empty", "scope", "domain", "subject", "disabled", "expiry"])
def test_a9_each_call_rereads_exact_roster(env, reason):
    env.publish()
    p = env.provider()
    assert isinstance(p.authorize(env.query()), AuthorizationGrant)
    grants = env.roster.read(now=NOW).grants
    if reason == "empty":
        grants = ()
    elif reason == "scope":
        grants = tuple(replace(g, scope=frozenset({"other"})) for g in grants)
    elif reason == "domain":
        grants = tuple(replace(g, domain=Domain.DUPLICATE_CANDIDATE) for g in grants)
    elif reason == "subject":
        grants = tuple(replace(g, subject_digest="b" * 64) for g in grants)
    elif reason == "disabled":
        grants = tuple(replace(g, enabled=False) for g in grants)
    else:
        grants = tuple(replace(g, expires_at=NOW + timedelta(seconds=1)) for g in grants)
    env.publish(grants=grants)
    denied(p.authorize(env.query(now=NOW + timedelta(seconds=1))), DenialCode.PROVIDER_DENIED)


@pytest.mark.parametrize("revoked", [False, True])
def test_a5_existing_record_verify_revoke_and_gate_actual_composition(tmp_path, revoked):
    # Reuse frozen real DB/Mock target fixture and its exact source snapshot.
    g = gate_fixture.Env(tmp_path)
    authdir = tmp_path / "authority"
    authdir.mkdir(mode=0o700)
    e = Env(authdir, now=gate_fixture.NOW)
    try:
        binding = g.binding(g.query())
        e.publish(binding, now=gate_fixture.NOW)
        result = record_confirmation(
            session=g.session,
            provider=e.provider(),
            binding=binding,
            record_id="synthetic-record",
            expires_at=gate_fixture.NOW + timedelta(hours=1),
            now=gate_fixture.NOW,
        )
        assert result.written
        g.session.commit()
        gate = RecordConfirmationGate(
            session=g.session,
            policy=gate_fixture.composition.POLICY,
            confirmation_policy_version="confirm-record-v1",
            provider=e.provider(True),
        )
        assert gate.verify(query=g.query(), now=gate_fixture.NOW).satisfied
        if revoked:
            result = revoke_confirmation(
                session=g.session,
                provider=e.provider(),
                binding=binding,
                record_id="synthetic-revoke",
                revokes_record_id="synthetic-record",
                expires_at=gate_fixture.NOW + timedelta(hours=1),
                now=gate_fixture.NOW,
            )
            assert result.written
            g.session.commit()
            verified = gate.verify(query=g.query(), now=gate_fixture.NOW)
            assert not verified.satisfied and verified.code is FailureCode.CONFIRM_REVOKED
            # Remove only revoke permission: never revive the confirmation.
            grants = tuple(
                x
                for x in e.roster.read(now=gate_fixture.NOW).grants
                if x.action is Action.RECORD_CONFIRM
            )
            e.publish(grants=grants, now=gate_fixture.NOW)
            assert not gate.verify(query=g.query(), now=gate_fixture.NOW).satisfied
        else:
            # Existing service consumes real gate, never a permissive replacement.

            g.gate = gate
            service = g.service(gate=gate)
            report = service.new_sync(g.request())
            assert report.status is SyncStatus.CONFIRMED_WRITTEN
    finally:
        e.close()
        g.session.close()
        g.engine.dispose()


def test_constructor_types_namespace_and_no_factory_io(env, monkeypatch):
    monkeypatch.setattr(sqlite3, "connect", Mock(side_effect=AssertionError("factory IO")))
    p = env.provider()
    assert p is not None
    with pytest.raises(TypeError):
        build_local_confirmation_provider(config=None, roster_store=env.roster, archive=env.archive)
    with pytest.raises(ValueError):
        LoginActorEvidenceSource(config=env.config, archive=env.archive, session_id="one-sided")
    bad = replace(
        env.config, origin="https://other.test", redirect_uri="https://other.test/auth/wps/callback"
    )
    with pytest.raises(ValueError):
        SQLiteRosterSource(config=bad, store=env.roster)


def test_a9_roster_read_failure_cannot_reuse_previous_grant(env):
    env.publish()
    p = env.provider()
    assert isinstance(p.authorize(env.query()), AuthorizationGrant)
    with sqlite3.connect(env.roster.path) as c:
        c.execute("UPDATE revision SET content_digest='corrupt'")
    result = p.authorize(env.query())
    denied(result, DenialCode.PROVIDER_RAISED)
    assert result.detail == "ROSTER_SOURCE_FAILED"


def test_unexpected_login_backend_failure_is_sanitized(env, monkeypatch):
    env.publish()
    monkeypatch.setattr(env.service, "me", Mock(side_effect=RuntimeError("SECRET_BACKEND")))
    result = env.provider().authorize(env.query())
    denied(result, DenialCode.PROVIDER_RAISED)
    assert result.detail == "ACTOR_SOURCE_FAILED" and "SECRET" not in repr(result)
