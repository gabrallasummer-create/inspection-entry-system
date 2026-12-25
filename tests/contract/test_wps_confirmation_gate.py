"""Offline gate/record/service composition. FixtureGate is a test-only explicit grant.

Frozen-source G1/snapshot helpers are reused, never their passing results. Real record
success tests use temporary SQLite and a deliberately injected identity provider.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
import test_wps_confirmation_composition as composition
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session

from src.adapters.wps.confirmation_record import create_wps_confirmation_tables
from src.adapters.wps.idempotency import build_payload_digest, build_payload_snapshot
from src.adapters.wps.mock_adapter import MockSheetAdapter, MockTargetConfig
from src.adapters.wps.ports import SyncStatus
from src.adapters.wps.sync_log import WpsSyncOperation, create_wps_sync_tables
from src.application.wps_confirmation_context import (
    ConfirmationScope,
    ConfirmationSubject,
    build_confirmation_context,
)
from src.application.wps_confirmation_gate import (
    GateQuery,
    RecordConfirmationGate,
)
from src.application.wps_confirmation_record import (
    AuthorizationGrant,
    CandidateBinding,
    ConfirmationActor,
    ConfirmationBinding,
    ConfirmationDomain,
    FailureCode,
    VerificationResult,
    build_confirmation_binding,
    record_confirmation,
    revoke_confirmation,
)
from src.application.wps_run_source import RunSourceUsageError
from src.application.wps_sync_service import CandidateSpec, RunPointer, SyncRequest, WpsSyncService
from src.infrastructure.db.base import Base

NOW = datetime(2026, 10, 17, 9, 0, tzinfo=UTC)


class FixtureGate:
    """Explicit service-level authorization double, never a production identity provider."""

    def __init__(self, hook=None, reference="ref-1"):
        self.reference = reference
        self.calls = []
        self.hook = hook

    def verify(self, *, query, now):
        self.calls.append(query)
        if self.hook is not None:
            result = self.hook(query, len(self.calls))
            if result is not None:
                return result
        return VerificationResult(True, self.reference, None, "explicit-test-gate")


class Provider:
    """Identity grant exclusively for this temporary offline fixture."""

    def authorize(self, query):
        actor = query.presented or ConfirmationActor(
            "offline-reviewer", "offline-fixture", query.now - timedelta(minutes=5)
        )
        return AuthorizationGrant(actor, query.action, query.scope)


class Env:
    def __init__(self, tmp_path, *, clean=False):
        self.engine = create_engine(f"sqlite:///{tmp_path / 'gate.sqlite'}")
        Base.metadata.create_all(self.engine)
        create_wps_sync_tables(self.engine)
        create_wps_confirmation_tables(self.engine)
        self.session = Session(self.engine, expire_on_commit=False)
        self.snapshot = composition.SNAPSHOT_CLEAN if clean else composition.SNAPSHOT_RISK
        self.digest = composition.digest_of(self.snapshot)
        self.session.add_all(
            [
                composition._batch_row(),
                composition._run_row(snapshot=self.snapshot),
                composition._record_row(digest=self.digest),
            ]
        )
        self.session.commit()
        self.adapter = MockSheetAdapter(
            MockTargetConfig(
                platform="kdocs",
                sheet_kind="ksheet_v1",
                file_id="file-1",
                sheet_id="sheet-1",
                columns=tuple(sorted(composition.VALUES)),
                mapping_version="map-v1",
            ),
            tmp_path / "target.json",
        )
        self.provider = Provider()
        self.gate = RecordConfirmationGate(
            session=self.session,
            policy=composition.POLICY,
            confirmation_policy_version="confirm-record-v1",
            provider=self.provider,
        )
        self.counts = Counter()

    def request(self, **kw):
        r = SyncRequest(
            batch_id=composition.BATCH,
            platform="kdocs",
            principal_id="principal-1",
            file_id="file-1",
            file_token=None,
            sheet_id="sheet-1",
            record_key="p:1",
            op_kind="append",
            operation_discriminator="d1",
            values=dict(composition.VALUES),
            mapping_version="map-v1",
            candidate=CandidateSpec(composition.BATCH_COLUMN, composition.PACKAGE_COLUMN),
            requires_human_confirmation=True,
        )
        return replace(r, **kw)

    def query(self, request=None, domain=ConfirmationDomain.MODEL_RISK):
        r = request or self.request()
        payload = build_payload_snapshot(dict(r.values))
        subject = ConfirmationSubject(
            r.platform,
            r.principal_id,
            r.batch_id,
            r.file_id,
            r.sheet_id,
            composition.RUN,
            self.digest,
            r.record_key,
            r.op_kind,
            r.operation_discriminator,
            r.mapping_version,
            build_payload_digest(payload.encode(), r.mapping_version),
        )
        candidate = None
        if domain is ConfirmationDomain.DUPLICATE_CANDIDATE:
            candidate = CandidateBinding(
                r.values[r.candidate.batch_column],
                r.values[r.candidate.package_column],
                build_payload_snapshot(
                    {
                        "batch_column": r.candidate.batch_column,
                        "package_column": r.candidate.package_column,
                    }
                ),
                "wps-candidate-columns-v1",
            )
        return GateQuery(subject, domain, candidate, subject.input_digest)

    def binding(self, query):
        context = build_confirmation_context(
            subject=query.subject, input_snapshot=self.snapshot, policy=composition.POLICY
        )
        risks = tuple(sorted({reason for _, _, reason in context.matched}))
        b = build_confirmation_binding(
            subject=query.subject,
            domain=query.domain,
            scope=frozenset(str(v) for v in context.scope),
            confirmation_policy_version="confirm-record-v1",
            risk_reasons=risks if query.domain is ConfirmationDomain.MODEL_RISK else (),
            candidate=query.candidate,
        )
        assert isinstance(b, ConfirmationBinding)
        return b

    def confirm(self, query, rid="confirmation-1", expires=None):
        result = record_confirmation(
            session=self.session,
            provider=self.provider,
            binding=self.binding(query),
            record_id=rid,
            expires_at=expires or NOW + timedelta(hours=1),
            now=NOW - timedelta(seconds=5),
        )
        assert result.written, result
        self.session.commit()

    def revoke(self, query, target="confirmation-1"):
        # Another real Session commits the human action independently.
        with Session(self.engine) as writer:
            result = revoke_confirmation(
                session=writer,
                provider=self.provider,
                binding=self.binding(query),
                record_id="revoke-" + target,
                revokes_record_id=target,
                expires_at=NOW + timedelta(hours=1),
                now=NOW,
            )
            assert result.written, result
            writer.commit()

    def service(self, gate=None):
        env = self

        class Pointer:
            def current_runs(self, batch):
                return (RunPointer(composition.RUN, env.digest, "ok", 1, True),)

        service = WpsSyncService(
            session=self.session,
            adapter=self.adapter,
            run_pointer=Pointer(),
            probe=self.adapter,
            clock=lambda: NOW,
            confirmation_gate=gate,
        )
        original = service._repo.mark_sent

        def mark(*args, **kw):
            self.counts["mark_sent"] += 1
            return original(*args, **kw)

        service._repo.mark_sent = mark
        return service

    def close(self):
        self.session.close()
        self.engine.dispose()


@pytest.fixture
def env(tmp_path):
    result = Env(tmp_path)
    try:
        yield result
    finally:
        result.close()


def denied():
    return VerificationResult(False, "", FailureCode.CONFIRM_REVOKED, "private-detail")


@pytest.mark.parametrize("human,ref", [(False, ""), (True, ""), (False, "fake"), (True, "fake")])
def test_default_gate_rejects_all_self_assertions(env, human, ref):
    r = env.service().new_sync(env.request(human_confirmed=human, confirmation_ref=ref))
    assert r.status is SyncStatus.BLOCKED_NOT_CONFIRMED
    assert r.receipt is None and not r.db_state_unconfirmed
    assert r.diagnostics == ("CONFIRMATION_REQUIRED", "provider_unavailable")
    assert env.counts["mark_sent"] == env.adapter.write_call_count() == 0
    assert env.session.scalars(select(WpsSyncOperation)).all() == []


def test_real_record_is_consumed_without_rewriting_request(env):
    request = env.request()
    query = env.query(request)
    env.confirm(query)
    service = env.service(env.gate)
    r = service.new_sync(request)
    assert r.status is SyncStatus.CONFIRMED_WRITTEN and r.receipt is not None
    assert r.diagnostics == ()
    assert env.counts["mark_sent"] == env.adapter.write_call_count() == 1
    assert (request.human_confirmed, request.confirmation_ref) == (False, "")
    row = env.session.get(WpsSyncOperation, r.operation_key)
    assert row.human_confirmed and row.confirmation_ref == "confirmation-1"


@pytest.mark.parametrize(
    "field,value",
    [
        ("judgment_run_id", "other-run"),
        ("input_digest", "b" * 64),
        ("payload_digest", "c" * 64),
        ("record_key", "p:2"),
        ("mapping_version", "other-map"),
        ("principal_id", "other-user"),
    ],
)
def test_binding_changes_cannot_reuse_confirmation(env, field, value):
    q = env.query()
    env.confirm(q)
    subject = replace(q.subject, **{field: value})
    changed = replace(q, subject=subject, expected_input_digest=subject.input_digest)
    assert not env.gate.verify(query=changed, now=NOW).satisfied


@pytest.mark.parametrize("change", ["policy", "scope", "reasons"])
def test_policy_and_risk_binding_changes_fail_closed(env, change):
    q = env.query()
    env.confirm(q)
    policy = composition.POLICY
    version = "confirm-record-v1"
    if change == "policy":
        version = "confirm-record-v2"
    if change == "scope":
        policy = replace(policy, scopes=policy.scopes | {ConfirmationScope.MODEL_STATE})
    if change == "reasons":
        policy = replace(policy, risk_review_reasons=frozenset({"unresolved_record"}))
    gate = RecordConfirmationGate(
        session=env.session,
        provider=env.provider,
        policy=policy,
        confirmation_policy_version=version,
    )
    assert not gate.verify(query=q, now=NOW).satisfied


def test_unverified_identity_cannot_consume_valid_record(env):
    q = env.query()
    env.confirm(q)
    gate = RecordConfirmationGate(
        session=env.session,
        policy=composition.POLICY,
        confirmation_policy_version="confirm-record-v1",
    )
    assert not gate.verify(query=q, now=NOW).satisfied


def test_clean_context_does_not_invent_model_risk(tmp_path):
    env = Env(tmp_path, clean=True)
    try:
        r = env.gate.verify(query=env.query(), now=NOW)
        assert not r.satisfied and r.code is FailureCode.RISK_REASONS_INVALID
    finally:
        env.close()


@pytest.mark.parametrize("state", ["expired", "revoked", "corrupt"])
def test_record_state_denies_send(env, state):
    q = env.query()
    env.confirm(q, expires=NOW if state == "expired" else None)
    if state == "revoked":
        env.revoke(q)
    if state == "corrupt":
        with Session(env.engine) as writer:
            writer.execute(text("UPDATE wps_confirmation_record SET actor_id='tampered'"))
            writer.commit()
    r = env.service(env.gate).new_sync(env.request())
    assert r.status is SyncStatus.BLOCKED_NOT_CONFIRMED
    assert env.counts["mark_sent"] == env.adapter.write_call_count() == 0


def test_entire_verify_sql_window_is_select_only(env):
    q = env.query()
    env.confirm(q)
    statements = []

    def watch(conn, cursor, sql, *args):
        statements.append(sql)

    event.listen(env.engine, "before_cursor_execute", watch)
    try:
        assert env.gate.verify(query=q, now=NOW).satisfied
    finally:
        event.remove(env.engine, "before_cursor_execute", watch)
    assert len(statements) >= 3 and all(s.lstrip().upper().startswith("SELECT") for s in statements)


def test_dirty_borrowed_session_is_rejected_before_sql(env):
    from src.infrastructure.db.extraction_tables import ScanBatch

    env.session.add(composition._batch_row("dirty-batch"))
    statements = []

    def watch(conn, cursor, sql, *args):
        statements.append(sql)

    event.listen(env.engine, "before_cursor_execute", watch)
    try:
        with pytest.raises(RunSourceUsageError):
            env.gate.verify(query=env.query(), now=NOW)
    finally:
        event.remove(env.engine, "before_cursor_execute", watch)
    assert statements == [] and any(isinstance(x, ScanBatch) for x in env.session.new)


def test_p15_real_revocation_leaves_claim_untouched(env):
    q = env.query()
    env.confirm(q)
    service = env.service(env.gate)
    original = service._repo.claim
    saved = {}

    def claim(*args, **kw):
        result = original(*args, **kw)
        row = env.session.get(WpsSyncOperation, kw["operation_key"])
        saved.update(token=row.claim_token, attempt=row.attempt_count, lease=row.claim_expires_at)
        env.revoke(q)
        return result

    service._repo.claim = claim
    r = service.new_sync(env.request())
    assert r.status is SyncStatus.NOT_SENT and r.error_code == "BLOCKED_NOT_CONFIRMED"
    assert r.receipt is None and not r.db_state_unconfirmed
    assert r.diagnostics[:2] == ("CONFIRMATION_REQUIRED", "CLAIM_LEFT_CLAIMED")
    row = env.session.get(WpsSyncOperation, r.operation_key)
    assert row.status == "CLAIMED"
    assert (row.claim_token, row.attempt_count, row.claim_expires_at) == (
        saved["token"],
        saved["attempt"],
        saved["lease"],
    )
    assert env.counts["mark_sent"] == env.adapter.write_call_count() == 0


@pytest.mark.parametrize("mode", ["reject", "raise", "replace-ref"])
def test_post_send_changes_preserve_verified_receipt(env, mode):
    def hook(q, n):
        if n == 3:
            if mode == "raise":
                raise RuntimeError("private")
            if mode == "replace-ref":
                return VerificationResult(True, "changed", None, "fixture")
            return denied()

    service = env.service(FixtureGate(hook))
    r = service.new_sync(env.request())
    assert r.status is SyncStatus.CONFIRMED_WRITTEN and r.receipt is not None
    expected = (
        "CONFIRMATION_CHECK_FAILED_AFTER_SEND"
        if mode == "raise"
        else "CONFIRMATION_CHANGED_AFTER_SEND"
    )
    assert expected in r.diagnostics and "private" not in repr(r.diagnostics)
    assert env.adapter.write_call_count() == 1


@pytest.mark.parametrize("after_send", [False, True])
def test_pointer_read_failure_preserves_send_boundary(env, after_send):
    service = env.service(FixtureGate())
    original = service._run_pointer.current_runs

    def current_runs(batch_id):
        if env.adapter.write_call_count() or (
            not after_send and env.session.scalar(select(WpsSyncOperation)) is not None
        ):
            raise RuntimeError("private pointer failure")
        return original(batch_id)

    service._run_pointer.current_runs = current_runs
    report = service.new_sync(env.request())
    assert "private pointer failure" not in repr(report)
    with Session(env.engine) as reader:
        row = reader.get(WpsSyncOperation, report.operation_key)
        if after_send:
            assert report.status is SyncStatus.CONFIRMED_WRITTEN
            assert report.receipt is not None
            assert "RUN_POINTER_CHECK_FAILED_AFTER_SEND" in report.diagnostics
            assert row.status == "CONFIRMED_WRITTEN"
        else:
            assert report.status is SyncStatus.NOT_SENT
            assert report.receipt is None
            assert "RUN_POINTER_CHECK_FAILED" in report.diagnostics
            assert row.status == "CLAIMED"
    assert env.counts["mark_sent"] == env.adapter.write_call_count() == int(after_send)
    if after_send:
        assert service.replay(report.operation_key).receipt == report.receipt
        assert env.adapter.write_call_count() == 1


def test_actual_post_send_revocation_preserves_receipt(env):
    q = env.query()
    env.confirm(q)
    service = env.service(env.gate)
    original = env.adapter.append_rows

    def append(*args, **kw):
        result = original(*args, **kw)
        env.revoke(q)
        return result

    env.adapter.append_rows = append
    r = service.new_sync(env.request())
    assert r.status is SyncStatus.CONFIRMED_WRITTEN and r.receipt is not None
    assert "CONFIRMATION_CHANGED_AFTER_SEND" in r.diagnostics
    assert env.adapter.write_call_count() == 1


def test_l1_and_replay_do_not_consult_new_confirmation(env):
    service = env.service(FixtureGate())
    first = service.new_sync(env.request())
    assert first.status is SyncStatus.CONFIRMED_WRITTEN
    service._confirmation_gate = Mock(side_effect=AssertionError("unexpected gate"))
    same = service.new_sync(env.request())
    replay = service.replay(first.operation_key)
    conflict = service.new_sync(env.request(values={**composition.VALUES, "检测值": "changed"}))
    assert same.status is replay.status is SyncStatus.CONFIRMED_WRITTEN
    assert same.receipt == first.receipt and conflict.status is SyncStatus.PAYLOAD_CONFLICT
    service._confirmation_gate.verify.assert_not_called()
    assert env.adapter.write_call_count() == 1


def test_candidate_domain_cannot_borrow_model_confirmation(env):
    base = env.service()
    first = base.new_sync(env.request(requires_human_confirmation=False))
    assert first.status is SyncStatus.CONFIRMED_WRITTEN
    r2 = env.request(operation_discriminator="second")
    env.confirm(env.query(r2))
    service = env.service(env.gate)
    blocked = service.new_sync(r2)
    assert blocked.status is SyncStatus.BLOCKED_DUPLICATE_CANDIDATE
    assert env.adapter.write_call_count() == 1
    env.confirm(env.query(r2, ConfirmationDomain.DUPLICATE_CANDIDATE), "candidate-1")
    written = service.new_sync(r2)
    assert written.status is SyncStatus.CONFIRMED_WRITTEN
    assert env.adapter.write_call_count() == 2
    row = env.session.get(WpsSyncOperation, written.operation_key)
    assert row.confirmation_ref == "confirmation-1"  # MODEL_RISK first; not a two-domain audit.


@pytest.mark.parametrize("phase", [1, 2])
def test_gate_exceptions_before_send_never_mark_sent(env, phase):
    def hook(q, n):
        if n == phase:
            raise RuntimeError("gate failure")

    with pytest.raises(RuntimeError, match="gate failure"):
        env.service(FixtureGate(hook)).new_sync(env.request())
    assert env.counts["mark_sent"] == env.adapter.write_call_count() == 0


def test_mutable_values_are_snapshotted_at_service_entry(env):
    values = dict(composition.VALUES)

    def hook(q, n):
        values["检测值"] = "999"

    r = env.service(FixtureGate(hook)).new_sync(env.request(values=values))
    assert r.status is SyncStatus.CONFIRMED_WRITTEN
    row = env.session.get(WpsSyncOperation, r.operation_key)
    assert "999" not in row.payload_snapshot and values["检测值"] == "999"


@pytest.mark.parametrize("mode", ["deny", "changed-ref"])
def test_p15_failure_keeps_claim_and_zero_send_increment(env, mode):
    def hook(q, n):
        if n == 2:
            if mode == "changed-ref":
                return VerificationResult(True, "replacement-confirmation", None, "fixture")
            return denied()

    service = env.service(FixtureGate(hook))
    r = service.new_sync(env.request())
    assert r.status is SyncStatus.NOT_SENT
    assert r.error_code == "BLOCKED_NOT_CONFIRMED" and r.receipt is None
    assert not r.db_state_unconfirmed
    assert r.diagnostics[:2] == ("CONFIRMATION_REQUIRED", "CLAIM_LEFT_CLAIMED")
    if mode == "changed-ref":
        assert r.diagnostics[2] == "CONFIRMATION_REFERENCE_CHANGED"
    row = env.session.get(WpsSyncOperation, r.operation_key)
    assert row.status == "CLAIMED" and row.attempt_count == 1 and row.claim_token
    assert env.counts["mark_sent"] == env.adapter.write_call_count() == 0


def test_default_candidate_gate_ignores_nonempty_self_asserted_ref(env):
    service = env.service()
    first = service.new_sync(env.request(requires_human_confirmation=False))
    assert first.status is SyncStatus.CONFIRMED_WRITTEN
    second = service.new_sync(
        env.request(
            requires_human_confirmation=False,
            operation_discriminator="retest",
            human_confirmed=True,
            confirmation_ref="fake",
        )
    )
    assert second.status is SyncStatus.BLOCKED_DUPLICATE_CANDIDATE
    assert second.receipt is None
    assert env.adapter.write_call_count() == 1
    rows = env.session.scalars(select(WpsSyncOperation)).all()
    assert len(rows) == 1 and not rows[0].human_confirmed and rows[0].confirmation_ref is None


def test_lookup_error_is_controlled_and_never_sends(env):
    from sqlalchemy.exc import SQLAlchemyError

    def broken(conn, cursor, statement, *args):
        if "FROM judgment_run" in statement:
            raise SQLAlchemyError("private SQL and bindings")

    event.listen(env.engine, "before_cursor_execute", broken)
    try:
        r = env.service(env.gate).new_sync(env.request())
    finally:
        event.remove(env.engine, "before_cursor_execute", broken)
    assert r.status is SyncStatus.BLOCKED_NOT_CONFIRMED
    assert r.diagnostics == ("CONFIRMATION_REQUIRED", "CONFIRMATION_LOOKUP_FAILED")
    assert env.counts["mark_sent"] == env.adapter.write_call_count() == 0


def test_gate_query_rejects_confused_domain_or_expected_digest(env):
    q = env.query()
    with pytest.raises(ValueError, match="digest"):
        replace(q, expected_input_digest="b" * 64)
    with pytest.raises(TypeError, match="CandidateBinding"):
        replace(q, domain=ConfirmationDomain.DUPLICATE_CANDIDATE)


def test_send_time_uses_fresh_clock_for_expiry(env):
    q = env.query()
    env.confirm(q, expires=NOW + timedelta(seconds=1))
    service = env.service(env.gate)
    ticks = iter([NOW, NOW, NOW + timedelta(seconds=2)])
    service._clock = lambda: next(ticks)
    r = service.new_sync(env.request())
    assert r.status is SyncStatus.NOT_SENT and r.error_code == "BLOCKED_NOT_CONFIRMED"
    assert "confirm_expired" in r.diagnostics
    assert env.counts["mark_sent"] == env.adapter.write_call_count() == 0


def test_in_flight_l1_does_not_call_gate(env):
    gate = FixtureGate(lambda q, n: denied() if n == 2 else None)
    service = env.service(gate)
    first = service.new_sync(env.request())
    assert first.status is SyncStatus.NOT_SENT
    service._confirmation_gate = Mock()
    service._confirmation_gate.verify.side_effect = AssertionError("must not verify")
    retry = service.new_sync(env.request())
    assert retry.status is SyncStatus.CONFLICTED_IN_FLIGHT
    service._confirmation_gate.verify.assert_not_called()
    assert env.counts["mark_sent"] == env.adapter.write_call_count() == 0
