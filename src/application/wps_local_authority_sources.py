"""Concrete local sources for the existing provider, with explicit trusted injection.

RECORD/REVOKE can commit an authentication observation before permission is checked.
VERIFY only reads the historical actor, never the current browser's session.
No HTTP routing, production configuration, initialization, clock or network here.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from src.application.wps_confirmation_record import (
    AuthorizationQuery,
    ConfirmationAction,
    ConfirmationActor,
)
from src.application.wps_local_roster_actor import (
    ActorEvidence,
    LocalRosterActorProvider,
    RosterSnapshot,
)
from src.application.wps_login import (
    APP_ID,
    COMPANY_ID,
    LoginConfig,
    LoginFailure,
    LoginService,
    LoginView,
)
from src.infrastructure.wps_authentication_archive import SQLiteAuthenticationArchive
from src.infrastructure.wps_roster_sqlite_store import (
    AuthorityStoreUnavailable,
    Namespace,
    SQLiteRosterStore,
    _text,
    _utc,
)

__all__ = [
    "AuthoritySourcesConfig",
    "LoginActorEvidenceSource",
    "SQLiteRosterSource",
    "build_local_confirmation_provider",
]
_SOURCE = "wps365-local-verified"


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class AuthoritySourcesConfig:
    company_id: str
    app_id: str
    origin: str
    redirect_uri: str

    def __post_init__(self) -> None:
        if self.company_id != COMPANY_ID or self.app_id != APP_ID:
            raise ValueError("authority namespace not supported")
        LoginConfig(redirect_uri=self.redirect_uri, origin=self.origin)

    @property
    def namespace(self) -> Namespace:
        return (self.app_id, self.company_id, self.origin, self.redirect_uri)


def _timestamp(value: object) -> datetime:
    if (
        isinstance(value, bool)
        or not isinstance(value, (float, int))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError("invalid authentication time")
    return datetime.fromtimestamp(value, UTC)


class LoginActorEvidenceSource:
    def __init__(
        self,
        *,
        archive: SQLiteAuthenticationArchive,
        config: AuthoritySourcesConfig,
        login_service: LoginService | None = None,
        session_id: str | None = None,
    ) -> None:
        if not isinstance(config, AuthoritySourcesConfig) or not isinstance(
            archive, SQLiteAuthenticationArchive
        ):
            raise TypeError("invalid authority dependencies")
        if archive.namespace != config.namespace:
            raise ValueError("authority namespace mismatch")
        if login_service is not None and not isinstance(login_service, LoginService):
            raise TypeError("login service must be LoginService")
        if (login_service is None) != (session_id is None):
            raise ValueError("session and service must be paired")
        if session_id is not None:
            _text(session_id, 4096)
        if login_service is not None and (
            login_service.config.origin != config.origin
            or login_service.config.redirect_uri != config.redirect_uri
        ):
            raise ValueError("login namespace mismatch")
        self._archive, self._config = archive, config
        self._service, self._sid = login_service, session_id

    def __repr__(self) -> str:
        return "LoginActorEvidenceSource(<private>)"

    def resolve(self, *, query: AuthorizationQuery) -> ActorEvidence | None:
        if not isinstance(query, AuthorizationQuery):
            raise TypeError("query must be AuthorizationQuery")
        checked = AuthorizationQuery(
            query.action,
            query.domain,
            query.subject_digest,
            query.scope,
            query.presented,
            query.presented_role,
            query.now,
        )
        moment = _utc(checked.now)
        if checked.action is ConfirmationAction.VERIFY_CONFIRM:
            actor = checked.presented
            if actor is None:
                return None
            item = self._archive.lookup(actor=actor, now=moment)
            if item is None:
                return None
            return ActorEvidence(item.actor, self._config.company_id, moment, item.retain_until)
        if self._service is None or self._sid is None:
            return None
        try:
            view = self._service.me(self._sid)
        except LoginFailure:
            return None
        except Exception:
            raise AuthorityStoreUnavailable() from None
        try:
            if (
                not isinstance(view, LoginView)
                or view.identity.company_id != self._config.company_id
            ):
                return None
            actor = ConfirmationActor(
                _text(view.identity.user_id, 64), _SOURCE, _timestamp(view.authenticated_at)
            )
            end = _timestamp(view.expires_at)
            until = min(end, actor.authenticated_at + timedelta(days=7))
            if not actor.authenticated_at <= moment < until:
                return None
        except (TypeError, ValueError, OverflowError, OSError, AttributeError):
            return None
        self._archive._remember(actor=actor, login_expires_at=end, now=moment)
        return ActorEvidence(actor, self._config.company_id, moment, until)


class SQLiteRosterSource:
    def __init__(self, *, store: SQLiteRosterStore, config: AuthoritySourcesConfig) -> None:
        if not isinstance(store, SQLiteRosterStore) or not isinstance(
            config, AuthoritySourcesConfig
        ):
            raise TypeError("invalid roster dependencies")
        if store.namespace != config.namespace:
            raise ValueError("authority namespace mismatch")
        self._store = store

    def read(self, *, now: datetime) -> RosterSnapshot:
        return self._store.read(now=now)


def build_local_confirmation_provider(
    *,
    config: AuthoritySourcesConfig,
    roster_store: SQLiteRosterStore,
    archive: SQLiteAuthenticationArchive,
    login_service: LoginService | None = None,
    session_id: str | None = None,
) -> LocalRosterActorProvider:
    if not isinstance(config, AuthoritySourcesConfig):
        raise TypeError("invalid config")
    roster = SQLiteRosterSource(store=roster_store, config=config)
    identity = LoginActorEvidenceSource(
        archive=archive, config=config, login_service=login_service, session_id=session_id
    )
    if roster_store.path == archive.path:
        raise ValueError("authority stores must be separate")
    return LocalRosterActorProvider(
        company_id=config.company_id, identity_source=identity, roster_source=roster
    )
