"""Explicit, dedicated same-host SQLite login store; no business DB migrations.

No import-time IO, implicit initialization, network, automatic retry or fallback.
The directory owner is trusted. File permissions are not database encryption.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar
from urllib.parse import quote

from src.application.wps_login_store import (
    LoginStoreUnavailable,
    MemoryLoginStore,
    NamespaceConfig,
    StoredSession,
    _digest,
    _number,
    _session_times_valid,
    _State,
)

T = TypeVar("T")
_APPLICATION_ID = 1464877911
_VERSION = 2
_SCHEMA_V1 = {
    "metadata": (
        "CREATE TABLE metadata (id INTEGER PRIMARY KEY CHECK(id=1), "
        "namespace TEXT NOT NULL, last_now REAL NOT NULL)"
    ),
    "state": (
        "CREATE TABLE state (state_hash TEXT PRIMARY KEY, "
        "binding_hash TEXT NOT NULL, expires_at REAL NOT NULL)"
    ),
    "code": "CREATE TABLE code (code_hash TEXT PRIMARY KEY, expires_at REAL NOT NULL)",
    "session": (
        "CREATE TABLE session (sid_hash TEXT PRIMARY KEY, company_id TEXT NOT NULL, "
        "user_id TEXT NOT NULL, csrf_token TEXT NOT NULL, expires_at REAL NOT NULL)"
    ),
}

_SCHEMA_V2 = {
    **_SCHEMA_V1,
    "session": (
        "CREATE TABLE session (sid_hash TEXT PRIMARY KEY, company_id TEXT NOT NULL, "
        "user_id TEXT NOT NULL, csrf_token TEXT NOT NULL, expires_at REAL NOT NULL, "
        "authenticated_at REAL)"
    ),
}
_SCHEMAS = {1: _SCHEMA_V1, 2: _SCHEMA_V2}


def _namespace(config: NamespaceConfig) -> str:
    values: list[str | int] = [
        config.app_id,
        config.company_id,
        config.origin,
        config.redirect_uri,
        config.capacity,
    ]
    # Preserve the legacy namespace bytes when no separate origin was configured.
    if config.browser_origin is not None:
        values.append(config.browser_origin)
    return json.dumps(values, separators=(",", ":"))


def _close(connection: sqlite3.Connection) -> bool:
    """Always attempt close, even if rollback itself fails; never leak DB errors."""
    failed = False
    try:
        if connection.in_transaction:
            connection.rollback()
    except sqlite3.Error:
        failed = True
    try:
        connection.close()
    except sqlite3.Error:
        failed = True
    return failed


class SQLiteLoginStore(MemoryLoginStore):
    def __init__(self, path: Path, namespace: NamespaceConfig) -> None:
        # Validation only: calling the constructor never opens or creates a file.
        if (
            not isinstance(path, Path)
            or not path.is_absolute()
            or any(c in str(path) for c in ("?", "#", "\x00"))
            or not isinstance(namespace, NamespaceConfig)
        ):
            raise LoginStoreUnavailable()
        self.namespace = namespace
        self._path = path

    def __repr__(self) -> str:
        return "SQLiteLoginStore(<private>)"

    def _filesystem(self, *, existing: bool) -> None:
        parent = self._path.parent
        info = parent.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o700
            or info.st_uid != os.geteuid()
        ):
            raise LoginStoreUnavailable()
        if existing:
            item = self._path.lstat()
            if (
                not stat.S_ISREG(item.st_mode)
                or stat.S_IMODE(item.st_mode) != 0o600
                or item.st_uid != os.geteuid()
            ):
                raise LoginStoreUnavailable()

    def _connect(self) -> sqlite3.Connection:
        self._filesystem(existing=True)
        connection = sqlite3.connect(
            "file:" + quote(str(self._path), safe="/") + "?mode=rw",
            uri=True,
            timeout=0.1,
            isolation_level=None,
        )
        return connection

    def _verify(self, c: sqlite3.Connection) -> int:
        version: int = c.execute("PRAGMA user_version").fetchone()[0]
        if (
            c.execute("PRAGMA application_id").fetchone() != (_APPLICATION_ID,)
            or version not in _SCHEMAS
        ):
            raise LoginStoreUnavailable()
        schema = _SCHEMAS[version]
        rows = c.execute(
            "SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall()
        if dict(rows) != schema or len(rows) != len(schema):
            raise LoginStoreUnavailable()
        meta = c.execute("SELECT id, namespace, last_now FROM metadata").fetchall()
        if (
            len(meta) != 1
            or meta[0][0] != 1
            or meta[0][1] != _namespace(self.namespace)
            or not _number(meta[0][2])
        ):
            raise LoginStoreUnavailable()

        return version

    @classmethod
    def initialize_new(cls, path: Path, namespace: NamespaceConfig) -> SQLiteLoginStore:
        store = cls(path, namespace)
        c: sqlite3.Connection | None = None
        failed = False
        try:
            store._filesystem(existing=False)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            c = store._connect()
            c.execute("BEGIN IMMEDIATE")
            for sql in _SCHEMA_V2.values():
                c.execute(sql)
            c.execute(f"PRAGMA application_id={_APPLICATION_ID}")
            c.execute(f"PRAGMA user_version={_VERSION}")
            c.execute("INSERT INTO metadata VALUES (1, ?, 0)", (_namespace(namespace),))
            store._verify(c)
            c.commit()
        except (OSError, sqlite3.Error, LoginStoreUnavailable, ValueError, TypeError):
            failed = True
        finally:
            if c is not None:
                failed = _close(c) or failed
        if failed:
            raise LoginStoreUnavailable() from None
        return store

    @classmethod
    def open_existing(cls, path: Path, namespace: NamespaceConfig) -> SQLiteLoginStore:
        store = cls(path, namespace)
        failed = False
        c: sqlite3.Connection | None = None
        try:
            c = store._connect()
            c.execute("BEGIN IMMEDIATE")
            store._verify(c)
            c.rollback()
        except (OSError, sqlite3.Error, LoginStoreUnavailable, ValueError, TypeError):
            failed = True
        finally:
            if c is not None:
                failed = _close(c) or failed
        if failed:
            raise LoginStoreUnavailable() from None
        return store

    def _load(self, c: sqlite3.Connection) -> _State:
        s = _State(last_now=c.execute("SELECT last_now FROM metadata WHERE id=1").fetchone()[0])
        for key, binding, expiry in c.execute(
            "SELECT state_hash,binding_hash,expires_at FROM state"
        ):
            _digest(key)
            _digest(binding)
            if not _number(expiry):
                raise LoginStoreUnavailable()
            s.states[key] = (binding, expiry)
        for key, expiry in c.execute("SELECT code_hash,expires_at FROM code"):
            _digest(key)
            if not _number(expiry):
                raise LoginStoreUnavailable()
            s.codes[key] = expiry
        # Version is verified under this transaction's BEGIN IMMEDIATE lock.
        version = c.execute("PRAGMA user_version").fetchone()[0]
        columns = "sid_hash,company_id,user_id,csrf_token,expires_at"
        if version == 2:
            columns += ",authenticated_at"
        for row in c.execute("SELECT " + columns + " FROM session"):
            key, company, user, csrf, expiry = row[:5]
            authenticated_at = row[5] if version == 2 else None
            _digest(key)
            if (
                company != self.namespace.company_id
                or not isinstance(user, str)
                or not 0 < len(user) <= 4096
                or not isinstance(csrf, str)
                or not 32 <= len(csrf) <= 256
                or any(
                    ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
                    for ch in csrf
                )
                or not _number(expiry)
            ):
                raise LoginStoreUnavailable()
            session = StoredSession((company, user), csrf, expiry, authenticated_at)
            if not _session_times_valid(session, s.last_now):
                raise LoginStoreUnavailable()
            s.sessions[key] = session
        if any(len(x) > self.namespace.capacity for x in (s.states, s.codes, s.sessions)):
            raise LoginStoreUnavailable()
        return s

    def _save(self, c: sqlite3.Connection, s: _State) -> None:
        # Bounded full snapshot inside the same transaction. No cross-call cache.
        c.execute("UPDATE metadata SET last_now=? WHERE id=1", (s.last_now,))
        c.execute("DELETE FROM state")
        c.executemany("INSERT INTO state VALUES (?,?,?)", [(k, *v) for k, v in s.states.items()])
        c.execute("DELETE FROM code")
        c.executemany("INSERT INTO code VALUES (?,?)", list(s.codes.items()))
        c.execute("DELETE FROM session")
        version = c.execute("PRAGMA user_version").fetchone()[0]
        columns = "sid_hash,company_id,user_id,csrf_token,expires_at"
        if version == 2:
            c.executemany(
                "INSERT INTO session (" + columns + ",authenticated_at) VALUES (?,?,?,?,?,?)",
                [
                    (k, *v.identity, v.csrf_token, v.expires_at, v.authenticated_at)
                    for k, v in s.sessions.items()
                ],
            )
        else:
            # V1 accepts valid new evidence but deliberately cannot persist it.
            c.executemany(
                "INSERT INTO session (" + columns + ") VALUES (?,?,?,?,?)",
                [(k, *v.identity, v.csrf_token, v.expires_at) for k, v in s.sessions.items()],
            )

    def _transaction(self, operation: Callable[[_State], T]) -> T:
        c: sqlite3.Connection | None = None
        failed = False
        try:
            c = self._connect()
            c.execute("BEGIN IMMEDIATE")
            self._verify(c)
            pending = self._load(c)
            result = operation(pending)
            self._save(c, pending)
            c.commit()
            # Return only after cleanup has also succeeded.
        except (OSError, sqlite3.Error, LoginStoreUnavailable, ValueError, TypeError):
            failed = True
        finally:
            if c is not None:
                failed = _close(c) or failed
        if failed:
            raise LoginStoreUnavailable() from None
        return result
