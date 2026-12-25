"""Caller-owned HTTP action orchestration, no HTTP framework or network here.

Proposed values are not judgment facts. Auxiliary authentication observations may
commit independently even when the business transaction fails. No send/revoke fence.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.adapters.wps.idempotency import build_payload_digest, build_payload_snapshot
from src.application.wps_confirmation_context import (
    ConfirmationPolicy,
    ContextUnavailable,
    build_confirmation_subject,
)
from src.application.wps_confirmation_gate import GateQuery, resolve_confirmation_binding
from src.application.wps_confirmation_record import (
    ActorProvider,
    AuthorizationDecision,
    AuthorizationDenial,
    AuthorizationGrant,
    AuthorizationQuery,
    ConfirmationAction,
    ConfirmationDomain,
    DenialCode,
    FailureCode,
    RecordResult,
    VerificationResult,
    record_confirmation,
    revoke_confirmation,
)
from src.application.wps_local_authority_sources import (
    AuthoritySourcesConfig,
    build_local_confirmation_provider,
)
from src.application.wps_login import COMPANY_ID, LoginFailure, LoginService
from src.application.wps_write_request_binding import DatabaseRunPointer, PointerReadError
from src.infrastructure.observability import logger
from src.infrastructure.wps_authentication_archive import SQLiteAuthenticationArchive
from src.infrastructure.wps_roster_sqlite_store import SQLiteRosterStore

LOG_FIELDS = ("eventtype", "code", "event_id", "trace_id")
_BODY_FIELDS = frozenset(
    {"target_key", "record_key", "expected_input_digest", "values", "event_id", "ttl_seconds"}
)


class ConfirmationHttpError(Exception):
    """Fixed status/code only; never raw provider/SQL details."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status, self.code = status, code


def _text(value: object, maximum: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum:
        raise ValueError("invalid text")
    value.encode("utf-8")
    return value


@dataclass(frozen=True, slots=True)
class ConfirmationTarget:
    target_key: str
    platform: str
    principal_id: str
    file_id: str
    sheet_id: str
    op_kind: str
    mapping_version: str
    operation_discriminator: str

    def __post_init__(self) -> None:
        _text(self.target_key, 128)
        if self.platform != "kdocs" or self.op_kind != "append":
            raise ValueError("unsupported target")
        subject = build_confirmation_subject(
            platform=self.platform,
            principal_id=self.principal_id,
            batch_id="shape",
            file_ref=self.file_id,
            sheet_id=self.sheet_id,
            judgment_run_id="shape",
            input_digest="a" * 64,
            record_key="shape",
            op_kind=self.op_kind,
            operation_discriminator=self.operation_discriminator,
            mapping_version=self.mapping_version,
            payload_digest="b" * 64,
        )
        if isinstance(subject, ContextUnavailable):
            raise ValueError("invalid target identity")


@dataclass(frozen=True, slots=True, repr=False)
class ConfirmationHttpRuntime:
    targets: tuple[ConfirmationTarget, ...]
    policy: ConfirmationPolicy
    confirmation_policy_version: str
    config: AuthoritySourcesConfig
    roster: SQLiteRosterStore
    archive: SQLiteAuthenticationArchive
    clock: Callable[[], datetime]

    def __post_init__(self) -> None:
        if not isinstance(self.targets, tuple) or not self.targets:
            raise TypeError("targets must be nonempty tuple")
        if not all(isinstance(t, ConfirmationTarget) for t in self.targets):
            raise TypeError("invalid targets")
        if len({t.target_key for t in self.targets}) != len(self.targets):
            raise ValueError("duplicate target")
        if not isinstance(self.policy, ConfirmationPolicy):
            raise TypeError("policy required")
        _text(self.confirmation_policy_version, 64)
        if not isinstance(self.config, AuthoritySourcesConfig):
            raise TypeError("config required")
        if not isinstance(self.roster, SQLiteRosterStore) or not isinstance(
            self.archive, SQLiteAuthenticationArchive
        ):
            raise TypeError("stores required")
        if (
            self.roster.namespace != self.config.namespace
            or self.archive.namespace != self.config.namespace
        ):
            raise ValueError("namespace mismatch")
        if self.roster.path == self.archive.path or not callable(self.clock):
            raise ValueError("invalid runtime")

    @property
    def target_map(self) -> Mapping[str, ConfirmationTarget]:
        return MappingProxyType({t.target_key: t for t in self.targets})

    def check_login(self, service: LoginService | None) -> None:
        if not isinstance(service, LoginService):
            raise ValueError("same login service required")
        if (
            service.config.origin != self.config.origin
            or service.config.redirect_uri != self.config.redirect_uri
        ):
            raise ValueError("login namespace mismatch")


def validate_proposal(raw: object) -> dict[str, object]:
    """Strict shapes and sizes; copy before use, preserve exact proposed strings."""
    try:
        if not isinstance(raw, dict) or set(raw) != _BODY_FIELDS:
            raise ValueError("fields")
        key = _text(raw["target_key"], 128)
        record = _text(raw["record_key"], 128)  # existing judgment/confirmation column width
        event_id = _text(raw["event_id"], 64)  # existing confirmation record_id width
        digest = _text(raw["expected_input_digest"], 64)
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("digest")
        ttl = raw["ttl_seconds"]
        if type(ttl) is not int or not 1 <= ttl <= 3600:
            raise ValueError("ttl")
        values = raw["values"]
        if not isinstance(values, dict) or not 1 <= len(values) <= 100:
            raise ValueError("values")
        copied: dict[str, str] = {}
        for k, v in values.items():
            name = _text(k, 256)
            if (
                len(name.encode("utf-8")) > 256
                or not isinstance(v, str)
                or len(v.encode("utf-8")) > 16384
            ):
                raise ValueError("cell")
            copied[name] = v
        if len(build_payload_snapshot(copied).encode("utf-8")) > 262144:
            raise ValueError("payload")
        return dict(
            target_key=key,
            record_key=record,
            expected_input_digest=digest,
            values=copied,
            event_id=event_id,
            ttl_seconds=ttl,
        )
    except (TypeError, ValueError, UnicodeError):
        raise ConfirmationHttpError(422, "CONFIRMATION_REQUEST_INVALID") from None


class _PrincipalBoundProvider:
    def __init__(
        self, delegate: ActorProvider, user_id: str, service: LoginService, sid: str
    ) -> None:
        self._delegate, self._user_id, self._service, self._sid = delegate, user_id, service, sid
        self.identity_mismatch = False

    def authorize(self, query: AuthorizationQuery) -> AuthorizationDecision:
        decision = self._delegate.authorize(query)
        if (
            isinstance(decision, AuthorizationGrant)
            and query.action is not ConfirmationAction.VERIFY_CONFIRM
        ):
            if (
                decision.actor.actor_id != self._user_id
                or decision.actor.actor_source != "wps365-local-verified"
            ):
                self.identity_mismatch = True
                return AuthorizationDenial(DenialCode.PROVIDER_DENIED, "identity mismatch")
        elif (
            isinstance(decision, AuthorizationDenial)
            and decision.code is DenialCode.PROVIDER_UNAVAILABLE
        ):
            try:
                self._service.me(self._sid)
            except LoginFailure:
                self.identity_mismatch = True
        return decision


def _result_error(result: RecordResult) -> ConfirmationHttpError:
    code = result.code
    if code in {
        DenialCode.PROVIDER_DENIED,
        DenialCode.GRANT_ACTION_MISMATCH,
        DenialCode.GRANT_SCOPE_INVALID,
        DenialCode.GRANT_SCOPE_NOT_COVERING,
    }:
        return ConfirmationHttpError(403, "CONFIRMATION_DENIED")
    if isinstance(code, DenialCode):
        return ConfirmationHttpError(503, "CONFIRMATION_AUTHORITY_UNAVAILABLE")
    if code is FailureCode.RECORD_ID_INVALID:
        return ConfirmationHttpError(409, "EVENT_ID_CONFLICT")
    if code in {
        FailureCode.REVOKE_SELF_REFERENCE,
        FailureCode.REVOKE_TARGET_MISSING,
        FailureCode.REVOKE_TARGET_NOT_CONFIRM,
        FailureCode.REVOKE_TARGET_UNUSABLE,
        FailureCode.REVOCATION_BINDING_MISMATCH,
    }:
        return ConfirmationHttpError(409, "REVOCATION_TARGET_REJECTED")
    if code in {
        FailureCode.SUBJECT_SEGMENT_TYPE_INVALID,
        FailureCode.SUBJECT_SEGMENT_INCOMPLETE,
        FailureCode.SUBJECT_SEGMENT_SHAPE_INVALID,
        FailureCode.SUBJECT_REBUILD_MISMATCH,
        FailureCode.DOMAIN_TYPE_INVALID,
        FailureCode.SCOPE_INVALID,
        FailureCode.CONFIRMATION_POLICY_VERSION_INVALID,
        FailureCode.RISK_REASONS_INVALID,
        FailureCode.CANDIDATE_BINDING_INVALID,
        FailureCode.DOMAIN_SHAPE_MISMATCH,
        FailureCode.REVOKES_RECORD_ID_INVALID,
        FailureCode.TIME_VALUE_INVALID,
        FailureCode.TIME_ORDER_VIOLATION,
        FailureCode.CONFIRM_BINDING_MISMATCH,
    }:
        return ConfirmationHttpError(409, "CONFIRMATION_BINDING_REJECTED")
    return ConfirmationHttpError(500, "CONFIRMATION_INTERNAL_ERROR")


class ConfirmationHttpService:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        login_service: LoginService,
        runtime: ConfirmationHttpRuntime,
    ) -> None:
        if not isinstance(runtime, ConfirmationHttpRuntime) or not callable(session_factory):
            raise TypeError("invalid dependencies")
        runtime.check_login(login_service)
        self._factory, self._login, self._runtime = session_factory, login_service, runtime

    def record(
        self,
        *,
        user_id: str,
        company_id: str,
        session_id: str,
        batch_id: str,
        run_id: str,
        proposal: object,
        now: datetime,
        trace_id: str = "",
    ) -> dict[str, str]:
        return self._execute(
            user_id, company_id, session_id, batch_id, run_id, proposal, now, trace_id, None
        )

    def revoke(
        self,
        *,
        user_id: str,
        company_id: str,
        session_id: str,
        batch_id: str,
        run_id: str,
        proposal: object,
        now: datetime,
        confirmation_id: str,
        trace_id: str = "",
    ) -> dict[str, str]:
        try:
            _text(confirmation_id, 64)
        except (ValueError, UnicodeError):
            raise ConfirmationHttpError(422, "CONFIRMATION_REQUEST_INVALID") from None
        return self._execute(
            user_id,
            company_id,
            session_id,
            batch_id,
            run_id,
            proposal,
            now,
            trace_id,
            confirmation_id,
        )

    def _execute(
        self,
        user_id: str,
        company_id: str,
        sid: str,
        batch: str,
        run: str,
        raw: object,
        now: datetime,
        trace: str,
        revoked: str | None,
    ) -> dict[str, str]:
        data = validate_proposal(raw)
        if company_id != COMPANY_ID or not isinstance(user_id, str) or not user_id:
            raise ConfirmationHttpError(401, "SESSION_REQUIRED")
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ConfirmationHttpError(503, "CONFIRMATION_UNCONFIGURED")
        now = now.astimezone(UTC)
        target = self._runtime.target_map.get(str(data["target_key"]))
        if target is None:
            raise ConfirmationHttpError(409, "CONFIRMATION_BINDING_REJECTED")
        # validate_proposal has made a fresh, bounded str->str dict.
        values = data["values"]
        if not isinstance(values, dict):
            raise TypeError("validated values required")
        payload = build_payload_snapshot(values)
        subject = build_confirmation_subject(
            platform=target.platform,
            principal_id=target.principal_id,
            batch_id=batch,
            file_ref=target.file_id,
            sheet_id=target.sheet_id,
            judgment_run_id=run,
            input_digest=str(data["expected_input_digest"]),
            record_key=str(data["record_key"]),
            op_kind=target.op_kind,
            operation_discriminator=target.operation_discriminator,
            mapping_version=target.mapping_version,
            payload_digest=build_payload_digest(payload.encode("utf-8"), target.mapping_version),
        )
        if isinstance(subject, ContextUnavailable):
            raise ConfirmationHttpError(409, "CONFIRMATION_BINDING_REJECTED")
        session = self._factory()
        event_id = str(data["event_id"])
        eventtype = "revoke" if revoked is not None else "confirm"
        code = "CONFIRMATION_INTERNAL_ERROR"
        try:
            try:
                pointers = tuple(DatabaseRunPointer(session).current_runs(batch))
            except PointerReadError:
                raise ConfirmationHttpError(503, "CONFIRMATION_SOURCE_UNAVAILABLE") from None
            if (
                len(pointers) != 1
                or pointers[0].judgment_run_id != run
                or pointers[0].input_digest != subject.input_digest
                or pointers[0].status != "ok"
                or pointers[0].record_count <= 0
            ):
                raise ConfirmationHttpError(409, "CONFIRMATION_BINDING_REJECTED")
            binding = resolve_confirmation_binding(
                session=session,
                query=GateQuery(subject, ConfirmationDomain.MODEL_RISK, None, subject.input_digest),
                policy=self._runtime.policy,
                confirmation_policy_version=self._runtime.confirmation_policy_version,
            )
            if isinstance(binding, VerificationResult):
                if binding.detail == "CONFIRMATION_LOOKUP_FAILED":
                    raise ConfirmationHttpError(503, "CONFIRMATION_SOURCE_UNAVAILABLE")
                raise ConfirmationHttpError(409, "CONFIRMATION_BINDING_REJECTED")
            provider = _PrincipalBoundProvider(
                build_local_confirmation_provider(
                    config=self._runtime.config,
                    roster_store=self._runtime.roster,
                    archive=self._runtime.archive,
                    login_service=self._login,
                    session_id=sid,
                ),
                user_id,
                self._login,
                sid,
            )
            expiry = now + timedelta(seconds=int(str(data["ttl_seconds"])))
            if revoked is None:
                result = record_confirmation(
                    session=session,
                    provider=provider,
                    binding=binding,
                    record_id=event_id,
                    expires_at=expiry,
                    now=now,
                )
            else:
                result = revoke_confirmation(
                    session=session,
                    provider=provider,
                    binding=binding,
                    record_id=event_id,
                    revokes_record_id=revoked,
                    expires_at=expiry,
                    now=now,
                )
            if provider.identity_mismatch:
                raise ConfirmationHttpError(401, "SESSION_REQUIRED")
            if not result.written:
                raise _result_error(result)
            try:
                session.commit()
            except Exception:
                raise ConfirmationHttpError(500, "CONFIRMATION_PERSIST_FAILED") from None
            code = "CREATED"
            return dict(
                event_id=event_id,
                event_kind=eventtype,
                record_digest=result.record_digest,
                recorded_at=now.isoformat(),
                expires_at=expiry.isoformat(),
            )
        except ConfirmationHttpError as exc:
            code = exc.code
            try:
                session.rollback()
            except Exception:
                code = "CONFIRMATION_PERSIST_FAILED"
                raise ConfirmationHttpError(500, code) from None
            raise
        except SQLAlchemyError:
            code = "CONFIRMATION_PERSIST_FAILED"
            with suppress(Exception):
                session.rollback()
            raise ConfirmationHttpError(500, code) from None
        except Exception:
            try:
                session.rollback()
            except Exception:
                code = "CONFIRMATION_PERSIST_FAILED"
                raise ConfirmationHttpError(500, code) from None
            raise
        finally:
            try:
                session.close()
            except Exception:
                code = "CONFIRMATION_PERSIST_FAILED"
                raise ConfirmationHttpError(500, code) from None
            finally:
                # JSON escapes user event IDs; no credential/value/SQL/path in message.
                logger.info(
                    json.dumps(
                        dict(zip(LOG_FIELDS, (eventtype, code, event_id, trace), strict=True)),
                        ensure_ascii=True,
                    )
                )
