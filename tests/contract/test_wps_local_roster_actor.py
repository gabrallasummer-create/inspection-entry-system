"""Offline-only evidence/roster fixtures, never production authority or real users."""

import ast
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_wps_confirmation_gate as gate_fixture
import test_wps_confirmation_record as record_fixture
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

import src.application.wps_local_roster_actor as module
from src.adapters.wps.confirmation_record import (
    WpsConfirmationRecord,
    create_wps_confirmation_tables,
)
from src.application.wps_confirmation_context import confirmation_subject_digest
from src.application.wps_confirmation_gate import RecordConfirmationGate
from src.application.wps_confirmation_record import (
    AuthorizationDenial,
    AuthorizationGrant,
    AuthorizationQuery,
    ConfirmationActor,
    DenialCode,
    FailureCode,
    record_confirmation,
    revoke_confirmation,
    verify_confirmation,
)
from src.application.wps_confirmation_record import (
    ConfirmationAction as Action,
)
from src.application.wps_confirmation_record import (
    ConfirmationDomain as Domain,
)
from src.application.wps_confirmation_record import (
    PresentedRole as Role,
)
from src.application.wps_local_roster_actor import (
    ActorEvidence,
    LocalRosterActorProvider,
    RosterGrant,
    RosterSnapshot,
)

NOW = datetime(2026, 10, 19, 8, tzinfo=UTC)
HOUR = timedelta(hours=1)
COMPANY = "offline-company"
DIGEST = "d" * 64
SCOPE = frozenset({"write_back"})
ACTOR = ConfirmationActor("offline-reviewer", "offline-fixture", NOW - HOUR)


def query(action=Action.RECORD_CONFIRM, domain=Domain.MODEL_RISK, role=None):
    if action is Action.VERIFY_CONFIRM and role is None:
        role = Role.CONFIRMED_BY
    return AuthorizationQuery(
        action,
        domain,
        DIGEST,
        SCOPE,
        ACTOR if action is Action.VERIFY_CONFIRM else None,
        role,
        NOW,
    )


def grant(**changes):
    values = dict(
        company_id=COMPANY,
        actor_id=ACTOR.actor_id,
        actor_source=ACTOR.actor_source,
        action=Action.RECORD_CONFIRM,
        domain=Domain.MODEL_RISK,
        subject_digest=DIGEST,
        scope=SCOPE | {"extra"},
        enabled=True,
        not_before=NOW - HOUR,
        expires_at=NOW + HOUR,
    )
    values.update(changes)
    return RosterGrant(**values)


class Identity:
    """Explicit offline evidence; historical evidence is the same fixed actor."""

    def __init__(self):
        self.calls = []
        self.evidence = ActorEvidence(ACTOR, COMPANY, NOW, NOW + HOUR)
        self.error = None

    def resolve(self, *, query):
        self.calls.append(query)
        if self.error is not None:
            raise self.error
        return self.evidence


class Roster:
    def __init__(self):
        self.calls = []
        self.snapshot = RosterSnapshot("r1", NOW, (grant(),))
        self.error = None

    def read(self, *, now):
        self.calls.append(now)
        if self.error is not None:
            raise self.error
        return self.snapshot


@pytest.fixture
def sources():
    identity, roster = Identity(), Roster()
    provider = LocalRosterActorProvider(
        company_id=COMPANY, identity_source=identity, roster_source=roster
    )
    return identity, roster, provider


def assert_denied(result, code=DenialCode.PROVIDER_DENIED, detail=None):
    assert isinstance(result, AuthorizationDenial)
    assert result.code is code
    if detail is not None:
        assert result.detail == detail


@pytest.mark.parametrize(
    "action,role",
    [
        (Action.RECORD_CONFIRM, None),
        (Action.REVOKE_CONFIRM, None),
        (Action.VERIFY_CONFIRM, Role.CONFIRMED_BY),
        (Action.VERIFY_CONFIRM, Role.REVOKED_BY),
    ],
)
@pytest.mark.parametrize("present", ["neither", "identity", "roster"])
def test_default_or_partial_configuration_denies_without_any_source_call(action, role, present):
    i, r = Identity(), Roster()
    provider = LocalRosterActorProvider(
        company_id=COMPANY,
        identity_source=i if present == "identity" else None,
        roster_source=r if present == "roster" else None,
    )
    assert_denied(
        provider.authorize(query(action, role=role)),
        DenialCode.PROVIDER_UNAVAILABLE,
        "ACTOR_SOURCE_UNAVAILABLE",
    )
    assert i.calls == [] and r.calls == []


@pytest.mark.parametrize("domain", list(Domain))
@pytest.mark.parametrize(
    "action,role,roster_action",
    [
        (Action.RECORD_CONFIRM, None, Action.RECORD_CONFIRM),
        (Action.REVOKE_CONFIRM, None, Action.REVOKE_CONFIRM),
        (Action.VERIFY_CONFIRM, Role.CONFIRMED_BY, Action.RECORD_CONFIRM),
        (Action.VERIFY_CONFIRM, Role.REVOKED_BY, Action.REVOKE_CONFIRM),
    ],
)
def test_authorized_matrix_preserves_actor_action_and_minimal_scope(
    sources, domain, action, role, roster_action
):
    i, r, provider = sources
    r.snapshot = RosterSnapshot("matrix", NOW, (grant(action=roster_action, domain=domain),))
    q = query(action, domain, role)
    result = provider.authorize(q)
    assert isinstance(result, AuthorizationGrant)
    assert result.actor == ACTOR
    assert result.authorized_action is action
    assert result.authorized_scope == q.scope == SCOPE
    assert len(i.calls) == len(r.calls) == 1
    assert q.now == NOW and q.presented == (ACTOR if role else None)


@pytest.mark.parametrize(
    "changes",
    [
        {"company_id": "other-company"},
        {"actor_id": "other-reviewer"},
        {"actor_source": "other-source"},
        {"subject_digest": "e" * 64},
        {"domain": Domain.DUPLICATE_CANDIDATE},
        {"action": Action.REVOKE_CONFIRM},
        {"scope": frozenset({"unrelated"})},
        {"enabled": False},
        {"not_before": NOW + timedelta(seconds=1)},
        {"expires_at": NOW},
    ],
)
def test_mismatched_or_inactive_grant_is_uniformly_denied(sources, changes):
    _, r, provider = sources
    r.snapshot = RosterSnapshot("changed", NOW, (grant(**changes),))
    assert_denied(provider.authorize(query()), detail="ROSTER_PERMISSION_DENIED")


@pytest.mark.parametrize(
    "changes",
    [
        {"company_id": "other-company"},
        {"observed_at": NOW - timedelta(seconds=1)},
        {"actor": ConfirmationActor("offline-reviewer", "offline-fixture", NOW + HOUR)},
    ],
)
def test_bad_identity_never_reads_roster(sources, changes):
    i, r, provider = sources
    i.evidence = replace(i.evidence, **changes)
    assert_denied(provider.authorize(query()), detail="ACTOR_EVIDENCE_REJECTED")
    assert len(i.calls) == 1 and r.calls == []


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize(
    "actor",
    [
        ConfirmationActor("other", "offline-fixture", NOW - HOUR),
        ConfirmationActor("offline-reviewer", "other-source", NOW - HOUR),
        ConfirmationActor("offline-reviewer", "offline-fixture", NOW - timedelta(minutes=1)),
    ],
)
def test_verify_requires_exact_historical_actor_not_new_login(sources, role, actor):
    i, r, provider = sources
    i.evidence = replace(i.evidence, actor=actor)
    assert_denied(
        provider.authorize(query(Action.VERIFY_CONFIRM, role=role)),
        detail="ACTOR_EVIDENCE_REJECTED",
    )
    assert r.calls == []


@pytest.mark.parametrize("source", ["identity", "roster"])
@pytest.mark.parametrize("bad", [None, True, "administrator", "logged-in", object()])
def test_missing_and_wrong_source_results_never_grant(sources, source, bad):
    i, r, provider = sources
    if source == "identity":
        i.evidence = bad
    else:
        r.snapshot = bad
    result = provider.authorize(query())
    assert_denied(
        result, DenialCode.PROVIDER_UNAVAILABLE if bad is None else DenialCode.PROVIDER_DENIED
    )
    if source == "identity":
        assert r.calls == []


@pytest.mark.parametrize(
    "source,detail", [("identity", "ACTOR_SOURCE_FAILED"), ("roster", "ROSTER_SOURCE_FAILED")]
)
def test_source_exception_is_sanitized(sources, source, detail):
    i, r, provider = sources
    target = i if source == "identity" else r
    target.error = RuntimeError("secret-token fake-user hidden-path")
    result = provider.authorize(query())
    assert_denied(result, DenialCode.PROVIDER_RAISED, detail)
    assert "secret" not in repr(result) and "fake-user" not in repr(result)


def test_base_exception_is_not_swallowed(sources):
    i, _, provider = sources
    i.error = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        provider.authorize(query())


@pytest.mark.parametrize(
    "field,value",
    [
        ("action", "record_confirm"),
        ("domain", "model_risk"),
        ("subject_digest", "A" * 64),
        ("scope", frozenset()),
        ("scope", frozenset({None})),
        ("presented", "user"),
        ("presented_role", Role.REVOKED_BY),
        ("now", NOW.replace(tzinfo=None)),
        ("now", None),
    ],
)
def test_mutated_query_is_rejected_before_source_access(sources, field, value):
    i, r, provider = sources
    q = query()
    object.__setattr__(q, field, value)
    assert_denied(provider.authorize(q), DenialCode.QUERY_SHAPE_INVALID, "ACTOR_QUERY_INVALID")
    assert i.calls == [] and r.calls == []


@pytest.mark.parametrize("bad", [None, {}, True, "current-owner"])
def test_wrong_query_type_is_refused(sources, bad):
    i, r, provider = sources
    assert_denied(provider.authorize(bad), DenialCode.QUERY_SHAPE_INVALID, "ACTOR_QUERY_INVALID")
    assert i.calls == [] and r.calls == []


@pytest.mark.parametrize(
    "role,presented", [(None, ACTOR), ("confirmed_by", ACTOR), (Role.CONFIRMED_BY, None)]
)
def test_mutated_verify_query_shape_is_refused(sources, role, presented):
    i, r, provider = sources
    q = query(Action.VERIFY_CONFIRM)
    object.__setattr__(q, "presented_role", role)
    object.__setattr__(q, "presented", presented)
    assert_denied(provider.authorize(q), DenialCode.QUERY_SHAPE_INVALID)
    assert i.calls == [] and r.calls == []


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("company_id", None, TypeError),
        ("company_id", "", ValueError),
        ("company_id", "x" * 257, ValueError),
        ("actor_id", "x" * 65, ValueError),
        ("actor_source", "x" * 33, ValueError),
        ("actor_id", False, TypeError),
        ("action", "record_confirm", TypeError),
        ("action", Action.VERIFY_CONFIRM, ValueError),
        ("domain", "MODEL_RISK", TypeError),
        ("subject_digest", "*", ValueError),
        ("subject_digest", "A" * 64, ValueError),
        ("subject_digest", None, TypeError),
        ("scope", {"write_back"}, TypeError),
        ("scope", frozenset(), ValueError),
        ("scope", frozenset({1}), TypeError),
        ("scope", frozenset({""}), ValueError),
        ("enabled", 1, TypeError),
        ("not_before", True, TypeError),
        ("not_before", NOW.replace(tzinfo=None), ValueError),
        ("expires_at", NOW - HOUR, ValueError),
    ],
)
def test_grant_constructor_rejects_invalid_fields(field, value, error):
    with pytest.raises(error):
        grant(**{field: value})


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("actor", "actor", TypeError),
        ("company_id", True, TypeError),
        ("company_id", "", ValueError),
        ("observed_at", None, TypeError),
        ("observed_at", NOW.replace(tzinfo=None), ValueError),
        ("valid_until", NOW, ValueError),
    ],
)
def test_evidence_constructor_rejects_invalid_fields(field, value, error):
    e = ActorEvidence(ACTOR, COMPANY, NOW, NOW + HOUR)
    with pytest.raises(error):
        replace(e, **{field: value})


@pytest.mark.parametrize(
    "revision,observed,grants,error",
    [
        (None, NOW, (), TypeError),
        ("", NOW, (), ValueError),
        ("x" * 257, NOW, (), ValueError),
        ("v1", None, (), TypeError),
        ("v1", NOW, [], TypeError),
        ("v1", NOW, ("invalid",), TypeError),
    ],
)
def test_snapshot_constructor_rejects_invalid_fields(revision, observed, grants, error):
    with pytest.raises(error):
        RosterSnapshot(revision, observed, grants)


def test_duplicate_authorization_key_refuses_whole_snapshot():
    with pytest.raises(ValueError, match="duplicate"):
        RosterSnapshot("duplicates", NOW, (grant(), grant(enabled=False)))
    assert RosterSnapshot("empty", NOW, ()).grants == ()


@pytest.mark.parametrize("which", ["evidence", "actor", "grant", "snapshot", "duplicate"])
def test_mutated_source_values_are_revalidated_and_safely_denied(sources, which):
    i, r, provider = sources
    if which == "evidence":
        object.__setattr__(i.evidence, "valid_until", NOW)
    elif which == "actor":
        object.__setattr__(i.evidence.actor, "actor_id", "x" * 65)
    elif which == "grant":
        object.__setattr__(r.snapshot.grants[0], "enabled", 1)
    elif which == "duplicate":
        object.__setattr__(r.snapshot, "grants", (grant(), grant(enabled=False)))
    else:
        object.__setattr__(r.snapshot, "revision", "")
    assert_denied(provider.authorize(query()))


@pytest.mark.parametrize("event", ["disable", "delete", "expire", "subject", "identity"])
def test_same_provider_reloads_and_revocation_takes_effect(sources, event):
    i, r, provider = sources
    assert isinstance(provider.authorize(query()), AuthorizationGrant)
    if event == "identity":
        i.evidence = None
    else:
        next_grants = {
            "disable": (grant(enabled=False),),
            "delete": (),
            "expire": (grant(expires_at=NOW),),
            "subject": (grant(subject_digest="e" * 64),),
        }
        r.snapshot = RosterSnapshot("revision-2", NOW, next_grants[event])
    assert_denied(
        provider.authorize(query()),
        DenialCode.PROVIDER_UNAVAILABLE if event == "identity" else DenialCode.PROVIDER_DENIED,
    )
    assert len(i.calls) == 2
    assert len(r.calls) == (1 if event == "identity" else 2)


def test_explicit_authorize_three_calls_are_three_reads(sources):
    i, r, provider = sources
    for _ in range(3):
        assert isinstance(provider.authorize(query()), AuthorizationGrant)
    assert len(i.calls) == len(r.calls) == 3


def test_stale_snapshot_refused_and_not_replaced_with_prior_good(sources):
    _, r, provider = sources
    assert isinstance(provider.authorize(query()), AuthorizationGrant)
    r.snapshot = RosterSnapshot("old", NOW - HOUR, (grant(),))
    assert_denied(provider.authorize(query()), detail="ROSTER_REJECTED")


def test_no_revision_rollback_protection_is_claimed(sources):
    _, r, provider = sources
    r.snapshot = RosterSnapshot("v2-disabled", NOW, (grant(enabled=False),))
    assert_denied(provider.authorize(query()))
    r.snapshot = RosterSnapshot("v1-rollback-from-trusted-source", NOW, (grant(),))
    assert isinstance(provider.authorize(query()), AuthorizationGrant)


def test_exact_time_edges_and_timezone_canonicalization(sources):
    i, r, provider = sources
    tz = timezone(timedelta(hours=8))
    i.evidence = ActorEvidence(ACTOR, COMPANY, NOW.astimezone(tz), NOW + HOUR)
    r.snapshot = RosterSnapshot("edge", NOW, (grant(not_before=NOW),))
    assert isinstance(provider.authorize(query()), AuthorizationGrant)
    assert i.evidence.observed_at.tzinfo is UTC
    r.snapshot = RosterSnapshot("end", NOW, (grant(expires_at=NOW),))
    assert_denied(provider.authorize(query()), detail="ROSTER_PERMISSION_DENIED")
    # A frozen object can be bypassed: runtime evidence checks must still reject it.
    object.__setattr__(i.evidence, "valid_until", NOW)
    assert_denied(provider.authorize(query()), detail="ACTOR_EVIDENCE_REJECTED")


@pytest.mark.parametrize("name", ["用户甲", "x" * 64, "é", "e\u0301", " spaced "])
def test_opaque_actor_is_preserved_without_normalization(sources, name):
    i, r, provider = sources
    actor = ConfirmationActor(name, "s" * 32, NOW - HOUR)
    i.evidence = replace(i.evidence, actor=actor)
    r.snapshot = RosterSnapshot("opaque", NOW, (grant(actor_id=name, actor_source="s" * 32),))
    result = provider.authorize(query())
    assert isinstance(result, AuthorizationGrant) and result.actor == actor
    assert result.actor.actor_id == name
    r.snapshot = RosterSnapshot(
        "not-equal",
        NOW,
        (grant(actor_id=name + "x" if len(name) < 64 else "y" * 64, actor_source="s" * 32),),
    )
    assert_denied(provider.authorize(query()))


@pytest.mark.parametrize(
    "value,error", [(None, TypeError), (True, TypeError), ("", ValueError), ("x" * 257, ValueError)]
)
def test_provider_company_constructor_is_strict(value, error):
    with pytest.raises(error):
        LocalRosterActorProvider(company_id=value)


def test_public_surface_and_frozen_objects(sources):
    assert set(module.__all__) == {
        "ActorEvidence",
        "RosterGrant",
        "RosterSnapshot",
        "ActorEvidenceSource",
        "RosterSource",
        "LocalRosterActorProvider",
    }
    i, r, _ = sources
    for obj, field in [
        (i.evidence, "company_id"),
        (r.snapshot, "revision"),
        (r.snapshot.grants[0], "enabled"),
    ]:
        with pytest.raises(FrozenInstanceError):
            setattr(obj, field, None)
    source = Path(module.__file__).read_text()
    tree = ast.parse(source)
    imports = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert all(
        n in {"dataclasses", "datetime", "typing", "src.application.wps_confirmation_record"}
        for n in imports
    )
    assert not any(isinstance(n, ast.Import) for n in ast.walk(tree))


@pytest.fixture
def records(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'offline-roster.sqlite'}")
    create_wps_confirmation_tables(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield engine, session
    engine.dispose()


def combination_sources(binding):
    identity, roster = Identity(), Roster()
    roster.snapshot = RosterSnapshot(
        "combo",
        NOW,
        tuple(
            grant(
                action=action,
                domain=binding.domain,
                subject_digest=confirmation_subject_digest(binding.subject),
                scope=binding.scope,
            )
            for action in [Action.RECORD_CONFIRM, Action.REVOKE_CONFIRM]
        ),
    )
    provider = LocalRosterActorProvider(
        company_id=COMPANY, identity_source=identity, roster_source=roster
    )
    return identity, roster, provider


def record(session, binding, provider, rid="confirmation-1"):
    return record_confirmation(
        session=session,
        provider=provider,
        binding=binding,
        record_id=rid,
        expires_at=NOW + HOUR,
        now=NOW,
    )


@pytest.mark.parametrize("domain", list(Domain))
def test_default_record_revoke_and_verify_have_no_write_side_effects(records, domain):
    engine, session = records
    binding = (
        record_fixture.make_binding()
        if domain is Domain.MODEL_RISK
        else record_fixture.candidate_binding()
    )
    provider = LocalRosterActorProvider(company_id=COMPANY)
    statements = []
    event.listen(
        engine, "before_cursor_execute", lambda c, cu, st, pa, ctx, many: statements.append(st)
    )
    flush = Mock(wraps=session.flush)
    session.flush = flush
    assert not record(session, binding, provider).written
    result = revoke_confirmation(
        session=session,
        provider=provider,
        binding=binding,
        record_id="revocation-1",
        revokes_record_id="confirmation-1",
        expires_at=NOW + HOUR,
        now=NOW,
    )
    assert not result.written and result.code is DenialCode.PROVIDER_UNAVAILABLE
    verified = verify_confirmation(session=session, provider=provider, binding=binding, now=NOW)
    assert not verified.satisfied and verified.confirmation_ref == ""
    assert flush.call_count == 0
    assert not session.new
    assert all(st.lstrip().upper().startswith("SELECT") for st in statements)


@pytest.mark.parametrize(
    "revokes,expected_reads,expected_code",
    [
        ("none", 1, None),
        ("future", 1, None),
        ("two-active", 2, FailureCode.CONFIRM_REVOKED),
    ],
)
def test_real_record_verify_revocation_reads_follow_early_return(
    records, revokes, expected_reads, expected_code
):
    _, session = records
    binding = record_fixture.make_binding()
    i, r, provider = combination_sources(binding)
    assert record(session, binding, provider).written
    session.commit()
    if revokes != "none":
        for index in range(2 if revokes == "two-active" else 1):
            when = NOW if revokes == "two-active" else NOW + timedelta(minutes=1)
            i.evidence = replace(i.evidence, observed_at=when)
            r.snapshot = replace(r.snapshot, observed_at=when)
            result = revoke_confirmation(
                session=session,
                provider=provider,
                binding=binding,
                record_id=f"revocation-{index}",
                revokes_record_id="confirmation-1",
                expires_at=NOW + HOUR,
                now=when,
            )
            assert result.written, result
            session.commit()
    i.evidence = replace(i.evidence, observed_at=NOW)
    r.snapshot = replace(r.snapshot, observed_at=NOW)
    i.calls.clear()
    r.calls.clear()
    result = verify_confirmation(session=session, provider=provider, binding=binding, now=NOW)
    assert result.satisfied == (expected_code is None)
    assert result.code is expected_code
    assert result.confirmation_ref == ("confirmation-1" if expected_code is None else "")
    assert len(i.calls) == len(r.calls) == expected_reads
    assert [q.presented_role for q in i.calls] == [Role.CONFIRMED_BY] + (
        [Role.REVOKED_BY] if expected_reads == 2 else []
    )
    rows_before = list(session.execute(select(WpsConfirmationRecord.record_id)).scalars())
    r.snapshot = RosterSnapshot("removed-permission", NOW, ())
    denied = verify_confirmation(session=session, provider=provider, binding=binding, now=NOW)
    assert not denied.satisfied and denied.confirmation_ref == ""
    assert list(session.execute(select(WpsConfirmationRecord.record_id)).scalars()) == rows_before


def test_existing_gate_accepts_only_explicit_offline_provider_and_rechecks_roster(tmp_path):
    env = gate_fixture.Env(tmp_path)
    try:
        q = env.query()
        binding = env.binding(q)
        i, r, provider = combination_sources(binding)
        # Existing environment fixtures use a different fixed clock; use it explicitly.
        now = gate_fixture.NOW
        actor = ConfirmationActor(ACTOR.actor_id, ACTOR.actor_source, now - HOUR)
        i.evidence = ActorEvidence(actor, COMPANY, now, now + HOUR)
        r.snapshot = RosterSnapshot(
            "gate",
            now,
            tuple(
                replace(g, not_before=now - HOUR, expires_at=now + HOUR) for g in r.snapshot.grants
            ),
        )
        created = record_confirmation(
            session=env.session,
            provider=provider,
            binding=binding,
            record_id="offline-gate-record",
            expires_at=now + HOUR,
            now=now,
        )
        assert created.written
        env.session.commit()
        gate = RecordConfirmationGate(
            session=env.session,
            policy=gate_fixture.composition.POLICY,
            confirmation_policy_version="confirm-record-v1",
            provider=provider,
        )
        assert gate.verify(query=q, now=now).satisfied
        r.snapshot = RosterSnapshot("disabled", now, ())
        result = gate.verify(query=q, now=now)
        assert not result.satisfied and result.confirmation_ref == ""
        default_gate = RecordConfirmationGate(
            session=env.session,
            policy=gate_fixture.composition.POLICY,
            confirmation_policy_version="confirm-record-v1",
            provider=LocalRosterActorProvider(company_id=COMPANY),
        )
        assert not default_gate.verify(query=q, now=now).satisfied
    finally:
        env.session.close()
        env.engine.dispose()
