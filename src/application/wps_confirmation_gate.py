"""Consumption-time confirmation verification, default denied.

Record/revoke remain explicit caller-owned human actions. This module only reads.
Policies and the actor provider are assembly dependencies, never request claims.
Each call reads G1 and the record store anew; there is no atomic send/revoke fence.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.application.wps_confirmation_context import (
    ConfirmationPolicy,
    ConfirmationSubject,
    ContextUnavailable,
    build_confirmation_context,
)
from src.application.wps_confirmation_record import (
    ActorProvider,
    BindingRejected,
    CandidateBinding,
    ConfirmationBinding,
    ConfirmationDomain,
    DenialCode,
    FailureCode,
    UnverifiedActorProvider,
    VerificationResult,
    build_confirmation_binding,
    verify_confirmation,
)
from src.application.wps_run_source import (
    RunSourceReadError,
    RunSourceRejection,
    load_run_for_confirmation,
)


@dataclass(frozen=True, slots=True)
class GateQuery:
    subject: ConfirmationSubject
    domain: ConfirmationDomain
    candidate: CandidateBinding | None
    expected_input_digest: str

    def __post_init__(self) -> None:
        if not isinstance(self.subject, ConfirmationSubject):
            raise TypeError("subject must be ConfirmationSubject")
        if not isinstance(self.domain, ConfirmationDomain):
            raise TypeError("domain must be ConfirmationDomain")
        if not isinstance(self.expected_input_digest, str):
            raise TypeError("expected_input_digest must be str")
        if self.expected_input_digest != self.subject.input_digest:
            raise ValueError("expected digest differs from subject")
        if self.domain is ConfirmationDomain.MODEL_RISK:
            if self.candidate is not None:
                raise ValueError("model query must not carry candidate")
        elif not isinstance(self.candidate, CandidateBinding):
            raise TypeError("candidate query requires CandidateBinding")


class ConfirmationGate(Protocol):
    def verify(self, *, query: GateQuery, now: datetime) -> VerificationResult: ...


def _denied(code: FailureCode | DenialCode, detail: str) -> VerificationResult:
    return VerificationResult(False, "", code, detail)


class DeniedConfirmationGate:
    def verify(self, *, query: GateQuery, now: datetime) -> VerificationResult:
        return _denied(DenialCode.PROVIDER_UNAVAILABLE, "CONFIRMATION_REQUIRED")


class RecordConfirmationGate:
    def __init__(
        self,
        *,
        session: Session,
        policy: ConfirmationPolicy,
        confirmation_policy_version: str,
        provider: ActorProvider | None = None,
    ) -> None:
        self._session = session
        self._policy = policy
        self._confirmation_policy_version = confirmation_policy_version
        self._provider = provider if provider is not None else UnverifiedActorProvider()

    def verify(self, *, query: GateQuery, now: datetime) -> VerificationResult:
        if not isinstance(query, GateQuery):
            raise TypeError("query must be GateQuery")
        try:
            binding = resolve_confirmation_binding(
                session=self._session,
                query=query,
                policy=self._policy,
                confirmation_policy_version=self._confirmation_policy_version,
            )
            if isinstance(binding, VerificationResult):
                return binding
            return verify_confirmation(
                session=self._session, provider=self._provider, binding=binding, now=now
            )
        except (RunSourceReadError, SQLAlchemyError):
            return _denied(FailureCode.CONFIRM_ROW_CORRUPT, "CONFIRMATION_LOOKUP_FAILED")


def resolve_confirmation_binding(
    *,
    session: Session,
    query: GateQuery,
    policy: ConfirmationPolicy,
    confirmation_policy_version: str,
) -> ConfirmationBinding | VerificationResult:
    """Rebuild the same current-source binding used by the consumption gate.

    This is a read, not an atomic fence or authorization decision. Preserve the
    gate's fixed rejection mapping; no caller-provided risks or scopes are used.
    """
    if not isinstance(query, GateQuery):
        raise TypeError("query must be GateQuery")
    subject = query.subject
    try:
        facts = load_run_for_confirmation(
            session,
            batch_id=subject.batch_id,
            judgment_run_id=subject.judgment_run_id,
            record_key=subject.record_key,
            expected_input_digest=query.expected_input_digest,
        )
        if isinstance(facts, RunSourceRejection) or not facts.is_current:
            return _denied(FailureCode.CONFIRM_BINDING_MISMATCH, "SOURCE_UNAVAILABLE")
        context = build_confirmation_context(
            subject=subject, input_snapshot=facts.input_snapshot, policy=policy
        )
        if isinstance(context, ContextUnavailable):
            return _denied(FailureCode.CONFIRM_BINDING_MISMATCH, "CONTEXT_UNAVAILABLE")
        risks = (
            tuple(sorted({reason for _, _, reason in context.matched}))
            if query.domain is ConfirmationDomain.MODEL_RISK
            else ()
        )
        if query.domain is ConfirmationDomain.MODEL_RISK and not risks:
            return _denied(FailureCode.RISK_REASONS_INVALID, "RISK_CONTEXT_EMPTY")
        binding = build_confirmation_binding(
            subject=subject,
            domain=query.domain,
            scope=frozenset(str(item) for item in context.scope),
            confirmation_policy_version=confirmation_policy_version,
            risk_reasons=risks,
            candidate=query.candidate,
        )
        if isinstance(binding, BindingRejected):
            return _denied(FailureCode.CONFIRM_BINDING_MISMATCH, "BINDING_UNAVAILABLE")
        return binding
    except (RunSourceReadError, SQLAlchemyError):
        return _denied(FailureCode.CONFIRM_ROW_CORRUPT, "CONFIRMATION_LOOKUP_FAILED")
