"""Explicit actor evidence plus controlled-roster snapshots; denied by default.

No production identity/roster loader is provided. Injected sources are trusted
process dependencies, never HTTP claims. observed_at equality prevents accidental
reuse by this adapter; it cannot attest source truth or prevent source rollback.
Every authorize re-reads sources. Revocation and sending have no atomic fence.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from src.application.wps_confirmation_record import (
    AuthorizationDecision,
    AuthorizationDenial,
    AuthorizationGrant,
    AuthorizationQuery,
    ConfirmationAction,
    ConfirmationActor,
    ConfirmationDomain,
    DenialCode,
    PresentedRole,
)

__all__ = [
    "ActorEvidence",
    "RosterGrant",
    "RosterSnapshot",
    "ActorEvidenceSource",
    "RosterSource",
    "LocalRosterActorProvider",
]


def _text(value: object, maximum: int | None = None) -> str:
    if not isinstance(value, str):
        raise TypeError("text must be str")
    if not value or (maximum is not None and len(value) > maximum):
        raise ValueError("text length is invalid")
    return value


def _utc(value: object) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError("time must be datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("time must be aware")
    return value.astimezone(UTC)


def _scope(value: object) -> frozenset[str]:
    if not isinstance(value, frozenset):
        raise TypeError("scope must be frozenset")
    if not value:
        raise ValueError("scope must not be empty")
    for item in value:
        _text(item)
    return value


def _digest(value: object) -> str:
    text = _text(value)
    if len(text) != 64 or any(c not in "0123456789abcdef" for c in text):
        raise ValueError("digest must be lowercase hex64")
    return text


def _actor(value: object) -> ConfirmationActor:
    if not isinstance(value, ConfirmationActor):
        raise TypeError("actor must be ConfirmationActor")
    # Rebuild instead of trusting frozen objects or holding the source's alias.
    return ConfirmationActor(
        _text(value.actor_id, 64),
        _text(value.actor_source, 32),
        _utc(value.authenticated_at),
    )


@dataclass(frozen=True, slots=True)
class ActorEvidence:
    actor: ConfirmationActor
    company_id: str
    observed_at: datetime
    valid_until: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "actor", _actor(self.actor))
        _text(self.company_id, 256)
        observed = _utc(self.observed_at)
        until = _utc(self.valid_until)
        if until <= observed:
            raise ValueError("evidence window must be nonempty")
        object.__setattr__(self, "observed_at", observed)
        object.__setattr__(self, "valid_until", until)


@dataclass(frozen=True, slots=True)
class RosterGrant:
    company_id: str
    actor_id: str
    actor_source: str
    action: ConfirmationAction
    domain: ConfirmationDomain
    subject_digest: str
    scope: frozenset[str]
    enabled: bool
    not_before: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        _text(self.company_id, 256)
        _text(self.actor_id, 64)
        _text(self.actor_source, 32)
        if not isinstance(self.action, ConfirmationAction):
            raise TypeError("action must be ConfirmationAction")
        if self.action is ConfirmationAction.VERIFY_CONFIRM:
            raise ValueError("roster actions are record/revoke only")
        if not isinstance(self.domain, ConfirmationDomain):
            raise TypeError("domain must be ConfirmationDomain")
        _digest(self.subject_digest)
        _scope(self.scope)
        if type(self.enabled) is not bool:
            raise TypeError("enabled must be bool")
        start, end = _utc(self.not_before), _utc(self.expires_at)
        if start >= end:
            raise ValueError("grant window must be nonempty")
        object.__setattr__(self, "not_before", start)
        object.__setattr__(self, "expires_at", end)


def _copy_grant(value: object) -> RosterGrant:
    if not isinstance(value, RosterGrant):
        raise TypeError("grant must be RosterGrant")
    return RosterGrant(
        value.company_id,
        value.actor_id,
        value.actor_source,
        value.action,
        value.domain,
        value.subject_digest,
        value.scope,
        value.enabled,
        value.not_before,
        value.expires_at,
    )


def _key(grant: RosterGrant) -> tuple[str, str, str, ConfirmationAction, ConfirmationDomain, str]:
    return (
        grant.company_id,
        grant.actor_id,
        grant.actor_source,
        grant.action,
        grant.domain,
        grant.subject_digest,
    )


@dataclass(frozen=True, slots=True)
class RosterSnapshot:
    revision: str
    observed_at: datetime
    grants: tuple[RosterGrant, ...]

    def __post_init__(self) -> None:
        _text(self.revision, 256)
        observed = _utc(self.observed_at)
        if not isinstance(self.grants, tuple):
            raise TypeError("grants must be tuple")
        grants = tuple(_copy_grant(item) for item in self.grants)
        keys = [_key(item) for item in grants]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate roster authorization key")
        object.__setattr__(self, "observed_at", observed)
        object.__setattr__(self, "grants", grants)


class ActorEvidenceSource(Protocol):
    def resolve(self, *, query: AuthorizationQuery) -> ActorEvidence | None: ...


class RosterSource(Protocol):
    def read(self, *, now: datetime) -> RosterSnapshot | None: ...


def _query(value: object) -> AuthorizationQuery:
    if not isinstance(value, AuthorizationQuery):
        raise TypeError("query must be AuthorizationQuery")
    # Fixed check order is part of the public failure contract.
    if not isinstance(value.action, ConfirmationAction):
        raise TypeError("invalid action")
    if not isinstance(value.domain, ConfirmationDomain):
        raise TypeError("invalid domain")
    digest = _digest(value.subject_digest)
    scope = _scope(value.scope)
    presented = None if value.presented is None else _actor(value.presented)
    if value.action is ConfirmationAction.VERIFY_CONFIRM:
        if presented is None:
            raise ValueError("verify requires a presented actor")
        if not isinstance(value.presented_role, PresentedRole):
            raise TypeError("verify requires a presented role")
    elif presented is not None or value.presented_role is not None:
        raise ValueError("record/revoke cannot present a historical actor")
    now = _utc(value.now)
    return AuthorizationQuery(
        value.action, value.domain, digest, scope, presented, value.presented_role, now
    )


def _deny(code: DenialCode, detail: str) -> AuthorizationDenial:
    return AuthorizationDenial(code, detail)


class LocalRosterActorProvider:
    def __init__(
        self,
        *,
        company_id: str,
        identity_source: ActorEvidenceSource | None = None,
        roster_source: RosterSource | None = None,
    ) -> None:
        self._company_id = _text(company_id, 256)
        self._identity_source = identity_source
        self._roster_source = roster_source

    def authorize(self, query: AuthorizationQuery) -> AuthorizationDecision:
        try:
            checked = _query(query)
        except Exception:
            return _deny(DenialCode.QUERY_SHAPE_INVALID, "ACTOR_QUERY_INVALID")
        identity_source, roster_source = self._identity_source, self._roster_source
        if identity_source is None or roster_source is None:
            return _deny(DenialCode.PROVIDER_UNAVAILABLE, "ACTOR_SOURCE_UNAVAILABLE")
        try:
            evidence = identity_source.resolve(query=checked)
        except Exception:
            return _deny(DenialCode.PROVIDER_RAISED, "ACTOR_SOURCE_FAILED")
        if evidence is None:
            return _deny(DenialCode.PROVIDER_UNAVAILABLE, "ACTOR_SOURCE_UNAVAILABLE")
        try:
            if not isinstance(evidence, ActorEvidence):
                raise TypeError("invalid evidence")
            evidence = ActorEvidence(
                evidence.actor, evidence.company_id, evidence.observed_at, evidence.valid_until
            )
            if (
                evidence.company_id != self._company_id
                or evidence.observed_at != checked.now
                or checked.now >= evidence.valid_until
                or evidence.actor.authenticated_at > checked.now
                or (checked.presented is not None and evidence.actor != checked.presented)
            ):
                raise ValueError("evidence does not match")
        except Exception:
            return _deny(DenialCode.PROVIDER_DENIED, "ACTOR_EVIDENCE_REJECTED")
        try:
            snapshot = roster_source.read(now=checked.now)
        except Exception:
            return _deny(DenialCode.PROVIDER_RAISED, "ROSTER_SOURCE_FAILED")
        if snapshot is None:
            return _deny(DenialCode.PROVIDER_UNAVAILABLE, "ACTOR_SOURCE_UNAVAILABLE")
        try:
            if not isinstance(snapshot, RosterSnapshot):
                raise TypeError("invalid roster")
            snapshot = RosterSnapshot(snapshot.revision, snapshot.observed_at, snapshot.grants)
            if snapshot.observed_at != checked.now:
                raise ValueError("stale roster")
        except Exception:
            return _deny(DenialCode.PROVIDER_DENIED, "ROSTER_REJECTED")
        roster_action = checked.action
        if checked.action is ConfirmationAction.VERIFY_CONFIRM:
            roster_action = (
                ConfirmationAction.RECORD_CONFIRM
                if checked.presented_role is PresentedRole.CONFIRMED_BY
                else ConfirmationAction.REVOKE_CONFIRM
            )
        expected = (
            self._company_id,
            evidence.actor.actor_id,
            evidence.actor.actor_source,
            roster_action,
            checked.domain,
            checked.subject_digest,
        )
        for grant in snapshot.grants:
            if _key(grant) != expected:
                continue
            if (
                not grant.enabled
                or checked.now < grant.not_before
                or checked.now >= grant.expires_at
                or not grant.scope.issuperset(checked.scope)
            ):
                break
            return AuthorizationGrant(evidence.actor, checked.action, checked.scope)
        return _deny(DenialCode.PROVIDER_DENIED, "ROSTER_PERMISSION_DENIED")
