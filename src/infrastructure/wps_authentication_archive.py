"""Append-only local authentication observations; not WPS-signed proofs.

The trusted application may append before roster authorization. This commit is
independent of business-session rollback. File owners can forge or roll back data.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from src.application.wps_confirmation_record import ConfirmationActor
from src.infrastructure.wps_roster_sqlite_store import (
    AuthorityStoreUnavailable,
    _Database,
    _digest,
    _json,
    _parse,
    _stamp,
    _utc,
)

_RETENTION = timedelta(days=7)
_CAPACITY = 10000
_COLUMNS = (
    "company_id, actor_id, actor_source, authenticated_at, login_"
    "expires_at, observed_at, retain_until, material_digest"
)


@dataclass(frozen=True, slots=True, repr=False)
class _Observation:
    actor: ConfirmationActor
    login_expires_at: datetime
    observed_at: datetime
    retain_until: datetime


class SQLiteAuthenticationArchive(_Database):
    _application_id = 1464877890
    _schema = {
        "metadata": (
            "CREATE TABLE metadata (id INTEGER PRIMARY KEY CHECK(id=1), n"
            "amespace TEXT NOT NULL, last_observed_at TEXT)"
        ),
        "observation": (
            "CREATE TABLE observation (company_id TEXT NOT NULL, actor_id"
            " TEXT NOT NULL, actor_source TEXT NOT NULL, authenticated_at"
            " TEXT NOT NULL, login_expires_at TEXT NOT NULL, observed_at "
            "TEXT NOT NULL, retain_until TEXT NOT NULL, material_digest T"
            "EXT NOT NULL, PRIMARY KEY(company_id, actor_id, actor_source"
            ", authenticated_at))"
        ),
    }

    def _initial_metadata(self, c: sqlite3.Connection) -> None:
        c.execute("INSERT INTO metadata VALUES (1, ?, NULL)", (_json(self.namespace),))

    def _metadata(self, c: sqlite3.Connection) -> datetime | None:
        rows = c.execute("SELECT id, namespace, last_observed_at FROM metadata").fetchall()
        if len(rows) != 1 or rows[0][0] != 1 or rows[0][1] != _json(self.namespace):
            raise AuthorityStoreUnavailable()
        return None if rows[0][2] is None else _parse(rows[0][2])

    def _key(self, actor: ConfirmationActor) -> tuple[str, str, str, str]:
        if not isinstance(actor, ConfirmationActor):
            raise TypeError("actor must be ConfirmationActor")
        checked = ConfirmationActor(actor.actor_id, actor.actor_source, actor.authenticated_at)
        return (
            self.namespace[1],
            checked.actor_id,
            checked.actor_source,
            _stamp(checked.authenticated_at),
        )

    def _row(self, row: tuple[Any, ...], last: datetime | None) -> _Observation:
        company, name, source, auth, expiry, observed, until, digest = row
        if company != self.namespace[1] or digest != _digest([self.namespace, list(row[:-1])]):
            raise AuthorityStoreUnavailable()
        actor = ConfirmationActor(name, source, _parse(auth))
        end, seen, retain = _parse(expiry), _parse(observed), _parse(until)
        if (
            last is None
            or not actor.authenticated_at <= seen <= last
            or seen >= end
            or retain != actor.authenticated_at + _RETENTION
            or seen >= retain
        ):
            raise AuthorityStoreUnavailable()
        return _Observation(actor, end, seen, retain)

    def _remember(
        self,
        *,
        actor: ConfirmationActor,
        login_expires_at: datetime,
        now: datetime,
    ) -> None:
        key = self._key(actor)
        end, seen = _utc(login_expires_at), _utc(now)
        retain = actor.authenticated_at + _RETENTION
        if not actor.authenticated_at <= seen < min(end, retain):
            raise ValueError("invalid observation window")
        with self._transaction(write=True) as c:
            last = self._metadata(c)
            if last is not None and seen < last:
                raise AuthorityStoreUnavailable()
            row = c.execute(
                f"SELECT {_COLUMNS} FROM observation "
                "WHERE company_id=? AND actor_id=? AND actor_source=? "
                "AND authenticated_at=?",
                key,
            ).fetchone()
            if row is not None:
                old = self._row(row, last)
                if (
                    old.actor != actor
                    or old.login_expires_at != end
                    or old.retain_until != retain
                    or old.observed_at > seen
                ):
                    raise AuthorityStoreUnavailable()
                return
            if c.execute("SELECT count(*) FROM observation").fetchone()[0] >= _CAPACITY:
                raise AuthorityStoreUnavailable()
            values = (*key, _stamp(end), _stamp(seen), _stamp(retain))
            digest = _digest([self.namespace, list(values)])
            c.execute("INSERT INTO observation VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (*values, digest))
            c.execute("UPDATE metadata SET last_observed_at=? WHERE id=1", (_stamp(seen),))

    def lookup(self, *, actor: ConfirmationActor, now: datetime) -> _Observation | None:
        key, moment = self._key(actor), _utc(now)
        with self._transaction(write=False) as c:
            last = self._metadata(c)
            row = c.execute(
                f"SELECT {_COLUMNS} FROM observation "
                "WHERE company_id=? AND actor_id=? AND actor_source=? "
                "AND authenticated_at=?",
                key,
            ).fetchone()
            if row is None:
                return None
            item = self._row(row, last)
            if (
                item.actor != actor
                or item.observed_at > moment
                or actor.authenticated_at > moment
                or moment >= item.retain_until
            ):
                return None
            return item
