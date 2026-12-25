"""HTTP actions through real offline login/roster/archive/records; temporary DB only."""

import asyncio
import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
import test_wps_confirmation_composition as comp
import test_wps_confirmation_gate as gf
from conftest import TEST_BROWSER_ORIGIN, TEST_LOGIN_ORIGIN, make_test_login_service
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.requests import Request

from src.adapters.wps.confirmation_record import (
    WpsConfirmationRecord,
    create_wps_confirmation_tables,
)
from src.adapters.wps.ports import SyncStatus
from src.adapters.wps.sync_log import create_wps_sync_tables
from src.api.errors import ApiError
from src.api.main import create_app
from src.api.wps_confirmations import _proposal
from src.api.wps_login import SESSION_COOKIE
from src.application import wps_confirmation_http as application
from src.application.wps_confirmation_context import (
    ConfirmationSubject,
    confirmation_subject_digest,
)
from src.application.wps_confirmation_gate import (
    GateQuery,
    RecordConfirmationGate,
    resolve_confirmation_binding,
)
from src.application.wps_confirmation_http import (
    ConfirmationHttpRuntime,
    ConfirmationTarget,
    validate_proposal,
)
from src.application.wps_confirmation_record import ConfirmationAction as Action
from src.application.wps_confirmation_record import (
    ConfirmationBinding,
    ConfirmationDomain,
    FailureCode,
)
from src.application.wps_local_authority_sources import (
    AuthoritySourcesConfig,
    build_local_confirmation_provider,
)
from src.application.wps_local_roster_actor import RosterGrant
from src.application.wps_login import APP_ID, COMPANY_ID
from src.infrastructure.db.judgment_tables import JudgmentRun
from src.infrastructure.wps_authentication_archive import SQLiteAuthenticationArchive
from src.infrastructure.wps_roster_sqlite_store import SQLiteRosterStore

NOW = datetime(2026, 10, 19, 8, tzinfo=UTC)
SOURCE = "wps365-local-verified"
BASE = f"/api/v1/batches/{comp.BATCH}/judgment-runs/{comp.RUN}"


class World:
    def __init__(self, tmp_path, app_settings, factory):
        self.factory, self.settings = factory, app_settings
        self.engine = factory.kw["bind"]
        create_wps_confirmation_tables(self.engine)
        create_wps_sync_tables(self.engine)
        row = comp._batch_row()
        row.owner_user_id = "A"
        with factory() as session:
            session.add_all(
                [
                    row,
                    comp._run_row(snapshot=comp.SNAPSHOT_RISK),
                    comp._record_row(digest=comp.DIGEST_RISK),
                ]
            )
            session.commit()
        self.clock = [NOW]
        self.login = make_test_login_service("A", clock=lambda: self.clock[0].timestamp())
        private = tmp_path / "private"
        private.mkdir(mode=0o700)
        self.config = AuthoritySourcesConfig(
            company_id=COMPANY_ID,
            app_id=APP_ID,
            origin=TEST_LOGIN_ORIGIN,
            redirect_uri=TEST_LOGIN_ORIGIN + "/auth/wps/callback",
        )
        self.roster = SQLiteRosterStore.initialize_new(private / "roster", self.config.namespace)
        self.archive = SQLiteAuthenticationArchive.initialize_new(
            private / "archive", self.config.namespace
        )
        self.target = ConfirmationTarget(
            "target", "kdocs", "principal-1", "file-1", "sheet-1", "append", "map-v1", "d1"
        )
        self.runtime = ConfirmationHttpRuntime(
            (self.target,),
            comp.POLICY,
            "confirm-record-v1",
            self.config,
            self.roster,
            self.archive,
            lambda: self.clock[0],
        )
        self.app = create_app(
            app_settings, login_service=self.login, confirmation_runtime=self.runtime
        )
        self.client = TestClient(
            self.app, base_url=TEST_LOGIN_ORIGIN, raise_server_exceptions=False
        )
        self.client.__enter__()
        started = self.login.start()
        from urllib.parse import parse_qs, urlsplit

        state = parse_qs(urlsplit(started.url).query)["state"][0]
        self.sid = self.login.finish(
            state=state, binding=started.binding, code="synthetic"
        ).session_id
        self.client.cookies.set(SESSION_COOKIE, self.sid)
        self.csrf = self.login.me(self.sid).csrf_token
        self.client.headers.update({"Origin": TEST_BROWSER_ORIGIN, "X-CSRF-Token": self.csrf})
        self.statements = []

        def listen(conn, cursor, statement, parameters, context, executemany):
            self.statements.append(statement)

        self.listener = listen
        event.listen(self.engine, "before_cursor_execute", listen)
        self.publish()

    def data(self, **kw):
        result = dict(
            target_key="target",
            record_key="p:1",
            expected_input_digest=comp.DIGEST_RISK,
            values=dict(comp.VALUES),
            event_id="http-confirm",
            ttl_seconds=600,
        )
        result.update(kw)
        return result

    def query(self, **kw):
        data = self.data(**kw)
        subject = ConfirmationSubject(
            "kdocs",
            self.target.principal_id,
            comp.BATCH,
            self.target.file_id,
            self.target.sheet_id,
            comp.RUN,
            data["expected_input_digest"],
            data["record_key"],
            "append",
            "d1",
            "map-v1",
            application.build_payload_digest(
                application.build_payload_snapshot(data["values"]).encode(), "map-v1"
            ),
        )
        return GateQuery(subject, ConfirmationDomain.MODEL_RISK, None, subject.input_digest)

    def binding(self, **kw):
        with self.factory() as session:
            b = resolve_confirmation_binding(
                session=session,
                query=self.query(**kw),
                policy=comp.POLICY,
                confirmation_policy_version="confirm-record-v1",
            )
        assert isinstance(b, ConfirmationBinding), b
        return b

    def publish(self, grants=None):
        b = self.binding()
        if grants is None:
            grants = tuple(
                RosterGrant(
                    COMPANY_ID,
                    "A",
                    SOURCE,
                    action,
                    b.domain,
                    confirmation_subject_digest(b.subject),
                    b.scope,
                    True,
                    NOW,
                    NOW + timedelta(days=2),
                )
                for action in [Action.RECORD_CONFIRM, Action.REVOKE_CONFIRM]
            )
        revision = int(self.roster.read(now=self.clock[0]).revision)
        self.roster.publish(
            expected_revision=revision,
            new_grants=grants,
            operator_label="synthetic-maintainer",
            reason="synthetic-only",
            published_at=self.clock[0],
        )

    def post(self, data=None, suffix="/confirmations", **kw):
        return self.client.post(BASE + suffix, json=self.data() if data is None else data, **kw)

    def rows(self):
        with self.factory() as s:
            return tuple(
                s.execute(
                    select(WpsConfirmationRecord.record_id, WpsConfirmationRecord.event_kind)
                ).all()
            )

    def provider(self):
        return build_local_confirmation_provider(
            config=self.config, roster_store=self.roster, archive=self.archive
        )

    def gate(self, s):
        return RecordConfirmationGate(
            session=s,
            policy=comp.POLICY,
            confirmation_policy_version="confirm-record-v1",
            provider=self.provider(),
        )

    def close(self):
        event.remove(self.engine, "before_cursor_execute", self.listener)
        self.client.__exit__(None, None, None)


@pytest.fixture
def world(tmp_path, app_settings, demo_factory):
    w = World(tmp_path, app_settings, demo_factory)
    try:
        yield w
    finally:
        w.close()


def test_record_revoke_real_history_and_no_http_send(world):
    r = world.post()
    assert r.status_code == 201, r.text
    assert set(r.json()) == {"event_id", "event_kind", "record_digest", "recorded_at", "expires_at"}
    assert r.headers["cache-control"] == "no-store"
    with world.factory() as s:
        row = s.execute(select(WpsConfirmationRecord)).scalar_one()
        assert row.actor_id == "A" and row.actor_source == SOURCE
        assert row.authenticated_at == NOW.replace(tzinfo=None)
        assert world.gate(s).verify(query=world.query(), now=NOW).satisfied
    assert world.post().status_code == 409
    assert len(world.rows()) == 1
    r = world.post(
        world.data(event_id="http-revoke"), suffix="/confirmations/http-confirm/revocations"
    )
    assert r.status_code == 201, r.text
    with world.factory() as s:
        v = world.gate(s).verify(query=world.query(), now=NOW)
        assert not v.satisfied and v.code is FailureCode.CONFIRM_REVOKED
        assert s.execute(text("SELECT count(*) FROM wps_sync_operation")).scalar() == 0
    assert [kind for _, kind in world.rows()] == ["confirm", "revoke"]


def test_http_record_real_gate_consumed_by_existing_mock_service(world, tmp_path, monkeypatch):
    monkeypatch.setattr(gf, "NOW", NOW)
    assert world.post().status_code == 201
    e = gf.Env(tmp_path)
    try:
        # HTTP and gate share business data; target/repository use this temporary fixture.
        with world.factory() as gate_session:
            gate = world.gate(gate_session)
            # Align immutable query identity to the HTTP proposal; synthetic grant is NOT used.
            e.request = lambda **kw: replace(gf.Env.request(e), **kw)
            result = e.service(gate=gate).new_sync(e.request())
            assert result.status is SyncStatus.CONFIRMED_WRITTEN, result
    finally:
        e.close()


@pytest.mark.parametrize(
    "fault,status,code",
    [
        ("no-cookie", 401, "SESSION_REQUIRED"),
        ("origin-missing", 403, "ORIGIN_NOT_ALLOWED"),
        ("origin-wrong", 403, "ORIGIN_NOT_ALLOWED"),
        ("origin-multi", 403, "ORIGIN_NOT_ALLOWED"),
        ("csrf-missing", 403, "CSRF_REJECTED"),
        ("csrf-wrong", 403, "CSRF_REJECTED"),
        ("csrf-multi", 403, "CSRF_REJECTED"),
        ("csrf-nonascii", 403, "CSRF_REJECTED"),
        ("logout", 401, "SESSION_REQUIRED"),
        ("expired", 401, "SESSION_REQUIRED"),
    ],
)
def test_auth_guard_denials_write_nothing(world, fault, status, code):
    headers = {"Origin": TEST_BROWSER_ORIGIN, "X-CSRF-Token": world.csrf}
    if fault == "no-cookie":
        world.client.cookies.clear()
    elif fault == "origin-missing":
        headers.pop("Origin")
    elif fault == "origin-wrong":
        headers["Origin"] = "https://evil.test"
    elif fault == "origin-multi":
        headers = [
            ("Origin", TEST_BROWSER_ORIGIN),
            ("Origin", TEST_BROWSER_ORIGIN),
            ("X-CSRF-Token", world.csrf),
        ]
    elif fault == "csrf-missing":
        headers.pop("X-CSRF-Token")
    elif fault == "csrf-wrong":
        headers["X-CSRF-Token"] = "wrong"
    elif fault == "csrf-multi":
        headers = [
            ("Origin", TEST_BROWSER_ORIGIN),
            ("X-CSRF-Token", world.csrf),
            ("X-CSRF-Token", world.csrf),
        ]
    elif fault == "csrf-nonascii":
        headers["X-CSRF-Token"] = b"\xff"
    elif fault == "logout":
        world.login.logout(world.sid, world.csrf, TEST_LOGIN_ORIGIN)
    else:
        world.clock[0] += timedelta(hours=1)
    world.client.headers.clear()
    r = world.post(headers=headers)
    assert (r.status_code, r.json()["code"]) == (status, code), r.text
    assert world.rows() == ()


@pytest.mark.parametrize("owner", ["B", None, "missing"])
def test_owner_precedes_business_access(world, owner):
    with world.factory() as s:
        if owner == "missing":
            s.execute(text("DELETE FROM scan_batch"))
        else:
            s.execute(text("UPDATE scan_batch SET owner_user_id=:v"), {"v": owner})
        s.commit()
    world.statements.clear()
    r = world.post()
    assert r.status_code == 404 and r.json()["code"] == "BATCH_NOT_FOUND"
    assert not any(
        "judgment_run" in st or "wps_confirmation_record" in st for st in world.statements
    )
    assert world.rows() == ()


@pytest.mark.parametrize(
    "field,value",
    [
        ("event_id", ""),
        ("event_id", "x" * 65),
        ("event_id", True),
        ("record_key", "x" * 129),
        ("ttl_seconds", True),
        ("ttl_seconds", 0),
        ("ttl_seconds", 3601),
        ("ttl_seconds", 1.0),
        ("expected_input_digest", "A" * 64),
        ("expected_input_digest", "a" * 63),
        ("values", {}),
        ("values", {"x": 3}),
        ("values", {"x": {}}),
        ("values", {"": "x"}),
        ("values", {"é" * 129: "x"}),
        ("values", {"x": "y" * 16385}),
        ("values", {str(i): "x" for i in range(101)}),
        ("values", {str(i): "x" * 16384 for i in range(17)}),
        ("actor", "B"),
        ("grants", []),
        ("human_confirmed", True),
        ("payload_digest", "a" * 64),
        ("scope", ["MODEL_STATE"]),
        ("confirmation_ref", "fake"),
    ],
)
def test_strict_body(world, field, value):
    r = world.post(world.data(**{field: value}))
    assert r.status_code == 422 and r.json()["code"] == "CONFIRMATION_REQUEST_INVALID", r.text
    assert world.rows() == ()


@pytest.mark.parametrize(
    "body",
    [b'{"event_id":"a","event_id":"b"}', b'{"x":NaN}', b"[]", b"null", b"\xff", b"{", rb'"\ud800"'],
)
def test_raw_invalid_json_is_fixed_422(world, body):
    r = world.client.post(BASE + "/confirmations", content=body)
    assert r.status_code == 422 and r.json()["code"] == "CONFIRMATION_REQUEST_INVALID"
    assert "event_id" not in r.json().get("message", "") and world.rows() == ()


@pytest.mark.parametrize(
    "chunks,kind",
    [
        ([b"x" * 1048577], "large"),
        ([b"x" * 524288, b"x" * 524288, b"z", b"NEVER"], "large"),
        ([], "disconnect"),
    ],
)
def test_stream_boundaries_stop_reading(chunks, kind):
    messages = (
        [{"type": "http.request", "body": v, "more_body": True} for v in chunks]
        if chunks
        else [{"type": "http.disconnect"}]
    )
    seen = []

    async def receive():
        seen.append(len(seen))
        return messages.pop(0)

    request = Request({"type": "http", "method": "POST", "path": "/"}, receive)
    with pytest.raises(ApiError) as exc:
        asyncio.run(_proposal(request))
    assert exc.value.status == (413 if kind == "large" else 422)
    assert len(seen) == (1 if len(chunks) <= 1 else 3)
    if len(chunks) > 1:
        assert len(messages) == 1


@pytest.mark.parametrize(
    "fault",
    ["digest", "record", "target", "not-current", "blocked", "empty", "clean", "unavailable"],
)
def test_source_context_and_target_refuse(world, fault):
    body = world.data()
    if fault == "digest":
        body["expected_input_digest"] = "c" * 64
    elif fault == "record":
        body["record_key"] = "p:other"
    elif fault == "target":
        body["target_key"] = "unknown"
    else:
        with world.factory() as s:
            run = s.get(JudgmentRun, comp.RUN)
            if fault == "not-current":
                run.is_current = False
            elif fault == "blocked":
                run.status = "blocked"
            elif fault == "empty":
                run.record_count = 0
            elif fault == "clean":
                run.input_snapshot = comp.SNAPSHOT_CLEAN
                run.input_digest = comp.DIGEST_CLEAN
                body["expected_input_digest"] = comp.DIGEST_CLEAN
            else:
                run.input_snapshot = ""
                run.input_digest = comp.DIGEST_RISK
            s.commit()
    r = world.post(body)
    assert r.status_code == 409 and r.json()["code"] == "CONFIRMATION_BINDING_REJECTED", r.text
    assert world.rows() == ()


@pytest.mark.parametrize("fault", ["empty", "scope", "expired", "missing", "corrupt"])
def test_roster_denials_and_independent_observation(world, fault):
    b = world.binding()
    if fault == "empty":
        world.publish(())
    elif fault == "scope":
        world.publish(
            (
                RosterGrant(
                    COMPANY_ID,
                    "A",
                    SOURCE,
                    Action.RECORD_CONFIRM,
                    b.domain,
                    confirmation_subject_digest(b.subject),
                    frozenset({"other"}),
                    True,
                    NOW,
                    NOW + timedelta(hours=1),
                ),
            )
        )
    elif fault == "expired":
        world.clock[0] = NOW + timedelta(days=3)
    elif fault == "missing":
        world.roster.path.unlink()
    else:
        import sqlite3

        with sqlite3.connect(world.roster.path) as c:
            c.execute("UPDATE metadata SET namespace='broken'")
    r = world.post()
    expected = 401 if fault == "expired" else 503 if fault in {"missing", "corrupt"} else 403
    assert r.status_code == expected, r.text
    assert world.rows() == ()
    if fault != "expired":
        import sqlite3

        with sqlite3.connect(world.archive.path) as c:
            assert c.execute("SELECT count(*) FROM observation").fetchone() == (1,)


def test_final_provider_identity_cannot_swap_after_owner_check(world, monkeypatch):
    original = world.login.me
    first = original(world.sid)
    other = replace(first, identity=replace(first.identity, user_id="B"))
    b = world.binding()
    world.publish(
        tuple(
            RosterGrant(
                COMPANY_ID,
                uid,
                SOURCE,
                action,
                b.domain,
                confirmation_subject_digest(b.subject),
                b.scope,
                True,
                NOW,
                NOW + timedelta(days=1),
            )
            for uid in ["A", "B"]
            for action in [Action.RECORD_CONFIRM, Action.REVOKE_CONFIRM]
        )
    )
    calls = []

    def swapping(sid):
        calls.append(sid)
        return first if len(calls) == 1 else other

    monkeypatch.setattr(world.login, "me", swapping)
    r = world.post()
    assert len(calls) == 2
    assert r.status_code == 401 and r.json()["code"] == "SESSION_REQUIRED", r.text
    assert world.rows() == ()


@pytest.mark.parametrize("fault", ["missing", "mismatch", "not-confirm", "overlong"])
def test_revoke_target_errors_without_leaking_rows(world, fault):
    assert world.post().status_code == 201
    target = (
        "missing" if fault == "missing" else "x" * 65 if fault == "overlong" else "http-confirm"
    )
    body = world.data(event_id="revoked")
    if fault == "mismatch":
        body["values"] = {"different": "proposal"}
        world.publish(())
    if fault == "not-confirm":
        assert (
            world.post(
                world.data(event_id="prior-revoke"),
                suffix="/confirmations/http-confirm/revocations",
            ).status_code
            == 201
        )
        target = "prior-revoke"
    r = world.post(body, suffix=f"/confirmations/{target}/revocations")
    assert r.status_code in (
        {422} if fault == "overlong" else {403} if fault == "mismatch" else {409}
    ), r.text


def test_runtime_and_payload_defensive_shapes(world, monkeypatch):
    monkeypatch.setattr(
        application.SQLiteRosterStore, "read", Mock(side_effect=AssertionError("unexpected IO"))
    )
    assert replace(world.runtime).target_map["target"] == world.target
    with pytest.raises(TypeError):
        world.runtime.target_map["new"] = world.target
    with pytest.raises(ValueError):
        replace(world.runtime, targets=(world.target, world.target))
    with pytest.raises(TypeError):
        replace(world.runtime, targets=[world.target])
    with pytest.raises(ValueError):
        replace(world.target, op_kind="APPEND")
    with pytest.raises(ValueError):
        replace(world.runtime, confirmation_policy_version="")
    raw = world.data()
    checked = validate_proposal(raw)
    raw["values"]["new"] = "changed"
    assert "new" not in checked["values"]
    world.app.state.confirmation_runtime = None
    r = world.post()
    assert r.status_code == 503 and r.json()["code"] == "CONFIRMATION_UNCONFIGURED"


@pytest.mark.parametrize("committed", [False, True])
def test_commit_failure_does_not_report_success_or_retry(world, monkeypatch, committed):
    original = Session.commit
    calls = []

    def broken(s):
        calls.append(s)
        if committed:
            original(s)
        raise SQLAlchemyError("SECRET database path")

    monkeypatch.setattr(Session, "commit", broken)
    r = world.post()
    assert r.status_code == 500 and r.json()["code"] == "CONFIRMATION_PERSIST_FAILED", r.text
    assert len(calls) == 1 and "SECRET" not in r.text
    assert len(world.rows()) == (1 if committed else 0)


def test_verify_uses_old_actor_not_current_session_and_target_change_invalidates(
    world, monkeypatch
):
    assert world.post().status_code == 201
    monkeypatch.setattr(
        world.login, "me", Mock(side_effect=AssertionError("current session used by VERIFY"))
    )
    with world.factory() as s:
        assert world.gate(s).verify(query=world.query(), now=NOW).satisfied
        different = replace(world.query().subject, file_ref="other-target")
        result = world.gate(s).verify(
            query=GateQuery(different, ConfirmationDomain.MODEL_RISK, None, different.input_digest),
            now=NOW,
        )
        assert not result.satisfied
    namespace = replace(
        world.config,
        origin="https://127.0.0.1:9000",
        redirect_uri="https://127.0.0.1:9000/auth/wps/callback",
    )
    with pytest.raises(ValueError):
        replace(world.runtime, config=namespace)
    assert "origin" not in ConfirmationSubject.__dataclass_fields__


def test_no_runtime_or_login_cannot_enable_actions(app_settings):
    with TestClient(create_app(app_settings), base_url=TEST_LOGIN_ORIGIN) as c:
        r = c.post(BASE + "/confirmations", json={}, headers={"Origin": TEST_BROWSER_ORIGIN})
        assert r.status_code == 503 and r.json()["code"] == "AUTH_UNCONFIGURED"


def test_gate_type_guard_remains_and_http_errors_have_no_raw_detail(world, monkeypatch):
    with pytest.raises(ValueError):
        replace(world.query(), expected_input_digest="b" * 64)
    with pytest.raises(TypeError):
        resolve_confirmation_binding(
            session=Mock(), query=None, policy=comp.POLICY, confirmation_policy_version="p"
        )
    for code in [None, "unknown"]:
        result = Mock(code=code)
        e = application._result_error(result)
        assert e.status == 500 and e.code == "CONFIRMATION_INTERNAL_ERROR"

    def broken(**kw):
        raise SQLAlchemyError("SECRET SQL parameters")

    monkeypatch.setattr(application, "resolve_confirmation_binding", broken)
    r = world.post()
    assert r.status_code == 500 and "SECRET" not in r.text


@pytest.mark.parametrize("fault", ["remove-record", "remove-revoke", "disabled"])
def test_actions_have_separate_current_permissions(world, fault):
    assert world.post().status_code == 201
    b = world.binding()
    keep = Action.REVOKE_CONFIRM if fault == "remove-record" else Action.RECORD_CONFIRM
    world.publish(
        (
            RosterGrant(
                COMPANY_ID,
                "A",
                SOURCE,
                keep,
                b.domain,
                confirmation_subject_digest(b.subject),
                b.scope,
                fault != "disabled",
                NOW,
                NOW + timedelta(days=1),
            ),
        )
    )
    confirm = world.post(world.data(event_id="confirm-two"))
    revoke = world.post(
        world.data(event_id="revoke-two"), suffix="/confirmations/http-confirm/revocations"
    )
    assert (confirm.status_code, revoke.status_code) == (
        (403, 201)
        if fault == "remove-record"
        else (201, 403)
        if fault == "remove-revoke"
        else (403, 403)
    )


def test_revoke_cross_payload_authorized_but_wrong_binding_is_same_fixed_target_error(world):
    assert world.post().status_code == 201
    changed = {"proposal": "different"}
    binding = world.binding(values=changed)
    world.publish(
        (
            RosterGrant(
                COMPANY_ID,
                "A",
                SOURCE,
                Action.REVOKE_CONFIRM,
                binding.domain,
                confirmation_subject_digest(binding.subject),
                binding.scope,
                True,
                NOW,
                NOW + timedelta(days=1),
            ),
        )
    )
    r = world.post(
        world.data(event_id="other", values=changed),
        suffix="/confirmations/http-confirm/revocations",
    )
    assert (r.status_code, r.json()["code"]) == (409, "REVOCATION_TARGET_REJECTED")
    assert len(world.rows()) == 1


@pytest.mark.parametrize("fault", ["read", "provider", "close", "rollback"])
def test_io_failures_fixed_codes_and_close_always_attempted(world, monkeypatch, fault):
    import src.application.wps_confirmation_gate as module
    from src.application.wps_run_source import RunSourceReadError

    closed = []
    original_close = Session.close

    def closing(s):
        closed.append(s)
        original_close(s)
        if fault == "close":
            raise SQLAlchemyError("SECRET CLOSE")

    # Ownership closes too; inject failure only for the business session (second one).
    created = []

    def factory():
        s = Session(world.engine, expire_on_commit=False)
        created.append(s)
        if len(created) > 1:
            s.close = lambda: closing(s)
            if fault == "rollback":
                s.rollback = lambda: (_ for _ in ()).throw(SQLAlchemyError("SECRET ROLLBACK"))
        return s

    monkeypatch.setattr(world.app.state.resources, "session_factory", factory)
    if fault == "read":
        monkeypatch.setattr(
            module, "load_run_for_confirmation", Mock(side_effect=RunSourceReadError("SECRET READ"))
        )
    elif fault == "provider":
        monkeypatch.setattr(
            application,
            "build_local_confirmation_provider",
            lambda **kw: Mock(authorize=Mock(side_effect=OSError("SECRET PROVIDER"))),
        )
    elif fault == "rollback":
        world.publish(())
    r = world.post()
    assert r.status_code == (503 if fault in {"read", "provider"} else 500), r.text
    assert "SECRET" not in r.text and len(closed) == 1
    assert len(created) == 2
    if fault != "close":
        assert world.rows() == ()


def test_success_and_denial_own_transactions_and_run_in_one_worker_thread(world, monkeypatch):
    import threading

    made = []

    class Tracked(Session):
        def __init__(self):
            super().__init__(world.engine, expire_on_commit=False)
            self.events = [("create", threading.get_ident())]
            made.append(self)

        def execute(self, *args, **kw):
            self.events.append(("execute", threading.get_ident()))
            return super().execute(*args, **kw)

        def commit(self):
            self.events.append(("commit", threading.get_ident()))
            return super().commit()

        def rollback(self):
            self.events.append(("rollback", threading.get_ident()))
            return super().rollback()

        def close(self):
            self.events.append(("close", threading.get_ident()))
            return super().close()

    monkeypatch.setattr(world.app.state.resources, "session_factory", Tracked)
    assert world.post().status_code == 201
    business = made[-1]
    assert Counter(name for name, _ in business.events)["commit"] == 1
    assert Counter(name for name, _ in business.events)["close"] == 1
    assert "rollback" not in [name for name, _ in business.events]
    assert len({tid for _, tid in business.events}) == 1
    world.publish(())
    assert world.post(world.data(event_id="second")).status_code == 403
    business = made[-1]
    counts = Counter(name for name, _ in business.events)
    assert counts["rollback"] == 1 and counts["close"] == 1 and counts["commit"] == 0


def test_provider_session_expires_after_middleware_is_401(world, monkeypatch):
    from src.application.wps_login import LoginFailure

    view = world.login.me(world.sid)
    calls = []

    def after_auth(sid):
        calls.append(sid)
        if len(calls) == 1:
            return view
        raise LoginFailure("SESSION_REQUIRED")

    monkeypatch.setattr(world.login, "me", after_auth)
    r = world.post()
    assert r.status_code == 401 and r.json()["code"] == "SESSION_REQUIRED"
    assert world.rows() == ()


def test_logging_uses_single_safe_whitelist_and_never_secrets(world, monkeypatch):
    log = []
    monkeypatch.setattr(application.logger, "info", lambda value, *args, **kw: log.append(value))
    body = world.data(values={"secret-cell": "SECRET_VALUE"}, event_id="id\nwith-control")
    assert world.post(body).status_code == 403
    action = [json.loads(v) for v in log if v.startswith("{")]
    assert len(action) == 1 and tuple(action[0]) == application.LOG_FIELDS
    assert action[0]["event_id"] == "id\nwith-control" and action[0]["trace_id"]
    assert (
        "SECRET_VALUE" not in str(log) and world.sid not in str(log) and world.csrf not in str(log)
    )
    assert all("\n" not in v for v in log)


@pytest.mark.parametrize(
    "field,value",
    [
        ("file_id", "other"),
        ("sheet_id", "other"),
        ("mapping_version", "other"),
        ("operation_discriminator", "other"),
        ("principal_id", "other"),
    ],
)
def test_target_fixed_values_are_part_of_confirmation_identity(world, field, value):
    assert world.post().status_code == 201
    old = world.query()
    changed = replace(old.subject, **{{"file_id": "file_ref"}.get(field, field): value})
    with world.factory() as session:
        r = world.gate(session).verify(
            query=GateQuery(changed, old.domain, None, changed.input_digest), now=NOW
        )
        assert not r.satisfied


def test_current_pointer_multiple_rows_reject_and_shared_gate_remains_compatible(world):
    with world.factory() as s:
        s.add(comp._run_row(run_id="other-run", snapshot=comp.SNAPSHOT_RISK))
        s.commit()
        # Existing gate has no P0 uniqueness guarantee; HTTP adds pointer preflight only.
        assert isinstance(
            resolve_confirmation_binding(
                session=s,
                query=world.query(),
                policy=comp.POLICY,
                confirmation_policy_version="confirm-record-v1",
            ),
            ConfirmationBinding,
        )
    r = world.post()
    assert r.status_code == 409 and world.rows() == ()


def test_configuration_checks_do_not_initialize_stores(world, monkeypatch):
    import sqlite3

    monkeypatch.setattr(sqlite3, "connect", Mock(side_effect=AssertionError("constructor IO")))
    copied = replace(world.runtime)
    assert copied.config == world.config
    with pytest.raises(TypeError):
        replace(world.runtime, archive=world.roster)
    with pytest.raises(ValueError):
        create_app(world.settings, login_service=None, confirmation_runtime=world.runtime)
    with pytest.raises(TypeError):
        replace(world.runtime, policy=None)


def test_policy_change_does_not_make_old_record_valid(world):
    assert world.post().status_code == 201
    with world.factory() as s:
        altered = RecordConfirmationGate(
            session=s,
            policy=comp.POLICY,
            confirmation_policy_version="new-confirm-version",
            provider=world.provider(),
        )
        assert not altered.verify(query=world.query(), now=NOW).satisfied


def test_unknown_result_code_and_unexpected_exception_are_separate_fixed_500(world, monkeypatch):
    from src.application.wps_confirmation_record import RecordResult

    monkeypatch.setattr(
        application,
        "record_confirmation",
        lambda **kw: RecordResult(False, "", "", FailureCode.CONFIRM_ROW_CORRUPT, "SECRET detail"),
    )
    r = world.post()
    assert r.status_code == 500 and r.json()["code"] == "CONFIRMATION_INTERNAL_ERROR"

    def broken(**kw):
        raise RuntimeError("SECRET unexpected")

    monkeypatch.setattr(application, "record_confirmation", broken)
    r = world.post()
    assert r.status_code == 500 and r.json()["code"] == "INTERNAL_ERROR" and "SECRET" not in r.text


def test_clean_context_cannot_be_confirmed_even_with_authorized_subject(world):
    scope = world.binding().scope
    query = world.query(expected_input_digest=comp.DIGEST_CLEAN)
    world.publish(
        (
            RosterGrant(
                COMPANY_ID,
                "A",
                SOURCE,
                Action.RECORD_CONFIRM,
                query.domain,
                confirmation_subject_digest(query.subject),
                scope,
                True,
                NOW,
                NOW + timedelta(days=1),
            ),
        )
    )
    with world.factory() as s:
        row = s.get(JudgmentRun, comp.RUN)
        row.input_snapshot = comp.SNAPSHOT_CLEAN
        row.input_digest = comp.DIGEST_CLEAN
        s.commit()
    r = world.post(world.data(expected_input_digest=comp.DIGEST_CLEAN))
    assert (r.status_code, r.json()["code"]) == (409, "CONFIRMATION_BINDING_REJECTED")
    assert world.rows() == ()


def test_changed_payload_cannot_reuse_original_subject_permission(world):
    data = world.data(values={"new-proposal": "must need a different grant"})
    r = world.post(data)
    assert (r.status_code, r.json()["code"]) == (403, "CONFIRMATION_DENIED")
    assert world.rows() == ()


@pytest.mark.parametrize("fault", ["missing-scope", "source-throw", "pointer-throw"])
def test_configuration_and_read_failure_hard_boundaries(world, monkeypatch, fault):
    from src.application.wps_write_request_binding import PointerReadError

    if fault == "pointer-throw":
        monkeypatch.setattr(
            application.DatabaseRunPointer,
            "current_runs",
            Mock(side_effect=PointerReadError("SECRET")),
        )
    elif fault == "source-throw":
        monkeypatch.setattr(world.archive, "_remember", Mock(side_effect=OSError("SECRET")))
    else:
        world.app.state.confirmation_runtime = replace(
            world.runtime, policy=replace(comp.POLICY, scopes=frozenset())
        )
    r = world.post()
    assert r.status_code == (409 if fault == "missing-scope" else 503), r.text
    assert "SECRET" not in r.text and world.rows() == ()


def test_expired_record_and_removed_verify_grant_refuse_without_current_me(world):
    assert world.post().status_code == 201
    with world.factory() as s:
        assert (
            not world.gate(s)
            .verify(query=world.query(), now=NOW + timedelta(seconds=600))
            .satisfied
        )
    world.publish(())
    with world.factory() as s:
        assert not world.gate(s).verify(query=world.query(), now=NOW).satisfied
