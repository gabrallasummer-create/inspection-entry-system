"""Explicit local roster storage. Host/file owner is trusted; digests are not signatures.

Service reads are read-only snapshots. Publishing commits a whole revision with CAS.
No import/constructor IO, implicit initialization, retry, migration or network.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Self
from urllib.parse import quote

from src.application.wps_confirmation_record import ConfirmationAction, ConfirmationDomain
from src.application.wps_local_roster_actor import RosterGrant, RosterSnapshot

Namespace = tuple[str, str, str, str]
_MAX_REVISION = 2**63 - 1


class AuthorityStoreUnavailable(Exception):
    def __init__(self) -> None:
        super().__init__("LOCAL_AUTHORITY_UNAVAILABLE")


def _text(value: object, maximum: int) -> str:
    if not isinstance(value, str):
        raise TypeError("text must be str")
    if not value or len(value) > maximum:
        raise ValueError("invalid text length")
    return value


def _utc(value: object) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError("time must be datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("time must be aware")
    result = value.astimezone(UTC)
    if result.year < 1970:
        raise ValueError("time before epoch")
    return result


def _stamp(value: datetime) -> str:
    return _utc(value).isoformat(timespec="microseconds")


def _parse(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("invalid stored time")
    parsed = _utc(datetime.fromisoformat(value))
    if _stamp(parsed) != value:
        raise ValueError("noncanonical stored time")
    return parsed


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _digest(value: object) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _namespace(value: object) -> Namespace:
    if not isinstance(value, tuple) or len(value) != 4:
        raise TypeError("namespace must be a four tuple")
    return tuple(_text(x, 4096) for x in value)  # type: ignore[return-value]


class _Database:
    _application_id: ClassVar[int]
    _schema: ClassVar[dict[str, str]]

    def __init__(self, path: Path, namespace: Namespace) -> None:
        if (
            not isinstance(path, Path)
            or not path.is_absolute()
            or ".." in path.parts
            or any(x in str(path) for x in ("?", "#", "\x00"))
        ):
            raise ValueError("invalid authority path")
        self.path = path
        self.namespace = _namespace(namespace)

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<private>)"

    def _filesystem(self, existing: bool) -> None:
        parent = self.path.parent.lstat()
        if (
            not stat.S_ISDIR(parent.st_mode)
            or stat.S_IMODE(parent.st_mode) != 0o700
            or parent.st_uid != os.geteuid()
        ):
            raise AuthorityStoreUnavailable()
        if existing:
            item = self.path.lstat()
            if (
                not stat.S_ISREG(item.st_mode)
                or stat.S_IMODE(item.st_mode) != 0o600
                or item.st_uid != os.geteuid()
                or item.st_nlink != 1
            ):
                raise AuthorityStoreUnavailable()

    def _connect(self, write: bool) -> sqlite3.Connection:
        self._filesystem(True)
        return sqlite3.connect(
            "file:" + quote(str(self.path), safe="/") + ("?mode=rw" if write else "?mode=ro"),
            uri=True,
            timeout=0.1,
            isolation_level=None,
        )

    def _verify(self, c: sqlite3.Connection) -> None:
        if c.execute("PRAGMA application_id").fetchone() != (self._application_id,) or c.execute(
            "PRAGMA user_version"
        ).fetchone() != (1,):
            raise AuthorityStoreUnavailable()
        rows = c.execute(
            "SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall()
        if len(rows) != len(self._schema) or dict(rows) != self._schema:
            raise AuthorityStoreUnavailable()

    @contextmanager
    def _transaction(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        c: sqlite3.Connection | None = None
        failed = False
        try:
            c = self._connect(write)
            c.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            self._verify(c)
            yield c
            if write:
                c.commit()
        except Exception:
            failed = True
        finally:
            if c is not None:
                try:
                    if c.in_transaction:
                        c.rollback()
                except Exception:
                    failed = True
                try:
                    c.close()
                except Exception:
                    failed = True
        if failed:
            raise AuthorityStoreUnavailable() from None

    @classmethod
    def initialize_new(cls, path: Path, namespace: Namespace) -> Self:
        store = cls(path, namespace)
        c: sqlite3.Connection | None = None
        failed = False
        created = False
        try:
            store._filesystem(False)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            created = True
            os.close(fd)
            c = store._connect(True)
            c.execute("BEGIN IMMEDIATE")
            for ddl in store._schema.values():
                c.execute(ddl)
            c.execute(f"PRAGMA application_id={store._application_id}")
            c.execute("PRAGMA user_version=1")
            store._initial_metadata(c)
            c.commit()
        except Exception:
            failed = True
        finally:
            if c is not None:
                try:
                    if c.in_transaction:
                        c.rollback()
                except Exception:
                    failed = True
                try:
                    c.close()
                except Exception:
                    failed = True
        # An incomplete newly created file is left for explicit owner recovery;
        # never unlink a path that another process might have replaced.
        if failed or not created:
            raise AuthorityStoreUnavailable() from None
        return store

    @classmethod
    def open_existing(cls, path: Path, namespace: Namespace) -> Self:
        store = cls(path, namespace)
        with store._transaction(write=False) as c:
            store._metadata(c)
        return store

    def _initial_metadata(self, c: sqlite3.Connection) -> None:
        raise NotImplementedError

    def _metadata(self, c: sqlite3.Connection) -> Any:
        raise NotImplementedError


_GRANT_COLUMNS = (
    "company_id, actor_id, actor_source, action, domain, subject_digest, "
    "scope_json, enabled, not_before, expires_at"
)


def _grant_values(g: RosterGrant) -> tuple[object, ...]:
    return (
        g.company_id,
        g.actor_id,
        g.actor_source,
        g.action.value,
        g.domain.value,
        g.subject_digest,
        _json(sorted(g.scope)),
        int(g.enabled),
        _stamp(g.not_before),
        _stamp(g.expires_at),
    )


def _grant_row(row: tuple[Any, ...]) -> RosterGrant:
    company, actor, source, action, domain, digest, scope, enabled, start, end = row
    if type(enabled) is not int or enabled not in (0, 1) or not isinstance(scope, str):
        raise ValueError("invalid stored grant")
    items = json.loads(scope)
    if (
        not isinstance(items, list)
        or any(not isinstance(x, str) for x in items)
        or _json(sorted(set(items))) != scope
    ):
        raise ValueError("invalid stored scope")
    return RosterGrant(
        company,
        actor,
        source,
        ConfirmationAction(action),
        ConfirmationDomain(domain),
        digest,
        frozenset(items),
        bool(enabled),
        _parse(start),
        _parse(end),
    )


class SQLiteRosterStore(_Database):
    _application_id = 1464877906
    _schema = {
        "metadata": (
            "CREATE TABLE metadata (id INTEGER PRIMARY KEY CHECK(id=1), n"
            "amespace TEXT NOT NULL, current_revision INTEGER NOT NULL)"
        ),
        "revision": (
            "CREATE TABLE revision (revision INTEGER PRIMARY KEY, previou"
            "s_revision INTEGER NOT NULL, published_at TEXT NOT NULL, ope"
            "rator_label TEXT NOT NULL, reason TEXT NOT NULL, content_dig"
            "est TEXT NOT NULL)"
        ),
        "grant": (
            "CREATE TABLE grant (revision INTEGER NOT NULL, company_id TE"
            "XT NOT NULL, actor_id TEXT NOT NULL, actor_source TEXT NOT N"
            "ULL, action TEXT NOT NULL, domain TEXT NOT NULL, subject_dig"
            "est TEXT NOT NULL, scope_json TEXT NOT NULL, enabled INTEGER"
            " NOT NULL, not_before TEXT NOT NULL, expires_at TEXT NOT NUL"
            "L, PRIMARY KEY(revision, company_id, actor_id, actor_source,"
            " action, domain, subject_digest))"
        ),
    }

    def _initial_metadata(self, c: sqlite3.Connection) -> None:
        c.execute("INSERT INTO metadata VALUES (1, ?, 0)", (_json(self.namespace),))

    def _metadata(self, c: sqlite3.Connection) -> int:
        rows = c.execute("SELECT id, namespace, current_revision FROM metadata").fetchall()
        if (
            len(rows) != 1
            or rows[0][0] != 1
            or rows[0][1] != _json(self.namespace)
            or type(rows[0][2]) is not int
            or not 0 <= rows[0][2] <= _MAX_REVISION
        ):
            raise AuthorityStoreUnavailable()
        current: int = rows[0][2]
        return current

    def _current(
        self, c: sqlite3.Connection
    ) -> tuple[int, datetime | None, tuple[RosterGrant, ...]]:
        rev = self._metadata(c)
        if rev == 0:
            if (
                c.execute("SELECT 1 FROM revision LIMIT 1").fetchone()
                or c.execute("SELECT 1 FROM grant LIMIT 1").fetchone()
            ):
                raise AuthorityStoreUnavailable()
            return rev, None, ()
        rows = c.execute("SELECT * FROM revision WHERE revision=?", (rev,)).fetchall()
        if len(rows) != 1:
            raise AuthorityStoreUnavailable()
        number, previous, published, operator, reason, digest = rows[0]
        if type(previous) is not int or previous != rev - 1:
            raise AuthorityStoreUnavailable()
        _text(operator, 256)
        _text(reason, 1024)
        moment = _parse(published)
        if previous:
            prior = c.execute(
                "SELECT published_at FROM revision WHERE revision=?", (previous,)
            ).fetchone()
            if prior is None or _parse(prior[0]) > moment:
                raise AuthorityStoreUnavailable()
        grants = tuple(
            _grant_row(row)
            for row in c.execute(
                f"SELECT {_GRANT_COLUMNS} FROM grant WHERE revision=? "
                "ORDER BY company_id, actor_id, actor_source, action, domain, subject_digest",
                (rev,),
            ).fetchall()
        )
        snapshot = RosterSnapshot(str(rev), moment, grants)
        if len(grants) > 1000 or any(g.company_id != self.namespace[1] for g in grants):
            raise AuthorityStoreUnavailable()
        expected = _digest(
            [
                number,
                previous,
                published,
                operator,
                reason,
                [_grant_values(g) for g in snapshot.grants],
            ]
        )
        if digest != expected:
            raise AuthorityStoreUnavailable()
        return rev, moment, snapshot.grants

    def publish(
        self,
        *,
        expected_revision: int,
        new_grants: tuple[RosterGrant, ...],
        operator_label: str,
        reason: str,
        published_at: datetime,
    ) -> int:
        if type(expected_revision) is not int:
            raise TypeError("revision must be int")
        if not 0 <= expected_revision < _MAX_REVISION:
            raise ValueError("revision out of range")
        moment = _utc(published_at)
        operator, why = _text(operator_label, 256), _text(reason, 1024)
        snapshot = RosterSnapshot("input", moment, new_grants)
        if len(snapshot.grants) > 1000 or any(
            g.company_id != self.namespace[1] for g in snapshot.grants
        ):
            raise ValueError("invalid grant set")
        values = sorted((_grant_values(g) for g in snapshot.grants), key=lambda row: row[:6])
        next_rev = expected_revision + 1
        digest = _digest([next_rev, expected_revision, _stamp(moment), operator, why, values])
        with self._transaction(write=True) as c:
            current, last, _ = self._current(c)
            if current != expected_revision or (last is not None and moment < last):
                raise AuthorityStoreUnavailable()
            c.execute(
                "INSERT INTO revision VALUES (?, ?, ?, ?, ?, ?)",
                (next_rev, current, _stamp(moment), operator, why, digest),
            )
            c.executemany(
                "INSERT INTO grant VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(next_rev, *row) for row in values],
            )
            c.execute("UPDATE metadata SET current_revision=? WHERE id=1", (next_rev,))
        return next_rev

    def read(self, *, now: datetime) -> RosterSnapshot:
        moment = _utc(now)
        with self._transaction(write=False) as c:
            rev, published, grants = self._current(c)
            if published is not None and published > moment:
                raise AuthorityStoreUnavailable()
            return RosterSnapshot(str(rev), moment, grants)
