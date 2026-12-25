"""Transactional owner-scoped manual image drafts, isolated from business batches."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from src.application.resource_ownership import validate_owner_user_id
from src.infrastructure.db.manual_scan_tables import (
    ManualScanAudit,
    ManualScanDraft,
    ManualScanField,
)
from src.infrastructure.ocr.manual_png import ManualPngError, inspect_manual_png

_KEY = re.compile(r"[A-Za-z0-9_-]{16,128}\Z")

_MAX_FIELDS = 100
_MAX_REVISIONS = 300


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _field_view(row: ManualScanField) -> dict[str, object]:
    return {
        "field_id": row.id,
        "name": row.name,
        "value": row.value,
        "unit": row.unit,
        "bbox": {"x": row.x, "y": row.y, "width": row.width, "height": row.height},
        "source": "manual",
    }


def _field_input(payload: object, width: int, height: int) -> dict[str, object]:
    if type(payload) is not dict or set(payload) != {"name", "value", "unit", "bbox"}:
        raise ManualScanError("MANUAL_FIELD_INVALID", 422)
    name, value, unit, bbox = (payload[k] for k in ("name", "value", "unit", "bbox"))
    if type(name) is not str or not name.strip() or len(name) > 128:
        raise ManualScanError("MANUAL_FIELD_INVALID", 422)
    for item, limit in ((value, 512), (unit, 32)):
        if item is not None and (type(item) is not str or not item.strip() or len(item) > limit):
            raise ManualScanError("MANUAL_FIELD_INVALID", 422)
    if type(bbox) is not dict or set(bbox) != {"x", "y", "width", "height"}:
        raise ManualScanError("MANUAL_BBOX_INVALID", 422)
    numbers = []
    for key in ("x", "y", "width", "height"):
        v = bbox[key]
        if type(v) not in (int, float):
            raise ManualScanError("MANUAL_BBOX_INVALID", 422)
        try:
            n = float(v)
        except OverflowError:
            raise ManualScanError("MANUAL_BBOX_INVALID", 422) from None
        if not math.isfinite(n):
            raise ManualScanError("MANUAL_BBOX_INVALID", 422)
        numbers.append(n)
    x, y, w, h = numbers
    if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > width or y + h > height:
        raise ManualScanError("MANUAL_BBOX_INVALID", 422)
    return {
        "name": name,
        "value": value,
        "unit": unit,
        "bbox": {"x": x, "y": y, "width": w, "height": h},
    }


class ManualScanError(Exception):
    def __init__(self, code: str, status: int) -> None:
        self.code = code
        self.status = status
        super().__init__(code)


def _private_database(engine: Engine) -> None:
    """Refuse persistent image storage unless SQLite and its parent are private.

    This is an operational check under the same-account trust model; an active
    same-user adversary or concurrent path swap is outside this guard's scope.
    """
    url = engine.url
    if url.get_backend_name() != "sqlite" or url.query or not url.database:
        raise ManualScanError("MANUAL_STORAGE_UNSAFE", 503)
    if url.database == ":memory:" or url.database.startswith("file:"):
        raise ManualScanError("MANUAL_STORAGE_UNSAFE", 503)
    path = Path(url.database).absolute()
    try:
        if path.resolve(strict=True) != path or path.parent.resolve(strict=True) != path.parent:
            raise ManualScanError("MANUAL_STORAGE_UNSAFE", 503)
        file_stat = os.stat(path, follow_symlinks=False)
        dir_stat = os.stat(path.parent, follow_symlinks=False)
        if not (
            stat.S_ISREG(file_stat.st_mode)
            and file_stat.st_uid == os.getuid()
            and stat.S_IMODE(file_stat.st_mode) == 0o600
            and file_stat.st_nlink == 1
            and stat.S_ISDIR(dir_stat.st_mode)
            and dir_stat.st_uid == os.getuid()
            and stat.S_IMODE(dir_stat.st_mode) == 0o700
        ):
            raise ManualScanError("MANUAL_STORAGE_UNSAFE", 503)
    except OSError:
        raise ManualScanError("MANUAL_STORAGE_UNSAFE", 503) from None


def _view(row: ManualScanDraft) -> dict[str, object]:
    return {
        "draft_id": row.id,
        "source_sha256": row.source_sha256,
        "width": row.width,
        "height": row.height,
        "revision": row.revision,
        "status": "manual_draft",
        "execution_eligible": False,
        "quality_release": False,
        "image_url": f"/api/v1/manual-scans/{row.id}/image",
    }


class ManualScanService:
    def __init__(self, engine: Engine, factory: sessionmaker[Session]) -> None:
        if factory.kw.get("bind") is not engine or factory.kw.get("binds"):
            raise ValueError("manual scan session factory must use the same engine")
        self.engine = engine
        self.factory = factory

    @staticmethod
    def _actor(actor: str, trace_id: str) -> None:
        try:
            validate_owner_user_id(actor)
        except (TypeError, ValueError):
            raise ManualScanError("MANUAL_IDENTITY_INVALID", 401) from None
        if type(trace_id) is not str or not 1 <= len(trace_id) <= 64:
            raise ManualScanError("MANUAL_IDENTITY_INVALID", 400)

    def create(self, *, actor: str, trace_id: str, key: str, data: bytes) -> dict[str, object]:
        self._actor(actor, trace_id)
        if type(key) is not str or _KEY.fullmatch(key) is None:
            raise ManualScanError("MANUAL_KEY_INVALID", 400)
        try:
            info = inspect_manual_png(data)
        except ManualPngError:
            raise ManualScanError("MANUAL_IMAGE_INVALID", 422) from None
        digest = hashlib.sha256(data).hexdigest()
        _private_database(self.engine)
        try:
            with self.factory.begin() as session:
                # Reject configurations that deliberately disable SQLite durability.
                connection = session.connection()
                mode = connection.exec_driver_sql("PRAGMA journal_mode").scalar()
                synchronous = connection.exec_driver_sql("PRAGMA synchronous").scalar()
                if mode not in {"delete", "truncate", "persist", "wal"} or (
                    type(synchronous) is not int or synchronous < 2
                ):
                    raise ManualScanError("MANUAL_STORAGE_UNSAFE", 503)
                # Fence the initial lookup and any idempotent replay under a single
                # snapshot; serialize concurrent creates before checking the key.
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                existing = session.scalar(
                    select(ManualScanDraft).where(
                        ManualScanDraft.owner_user_id == actor,
                        ManualScanDraft.idempotency_key == key,
                    )
                )
                if existing is not None:
                    return self._repeat(session, existing, data, digest)
                now = datetime.now(UTC).replace(tzinfo=None)
                row = ManualScanDraft(
                    id=uuid4().hex,
                    owner_user_id=actor,
                    idempotency_key=key,
                    source_sha256=digest,
                    width=info.width,
                    height=info.height,
                    original_png=data,
                    revision=0,
                    created_at=now,
                )
                session.add(row)
                session.flush()
                session.add(
                    ManualScanAudit(
                        id=uuid4().hex,
                        draft_id=row.id,
                        revision=0,
                        action="create",
                        before="{}",
                        after=json.dumps(_view(row), sort_keys=True),
                        actor=actor,
                        trace_id=trace_id,
                        edited_by_human=True,
                        created_at=now,
                    )
                )
                session.flush()
                return _view(row)
        except IntegrityError:
            # Concurrent identical key: return only after reading committed bytes;
            # never repeat the insert or overwrite another result.
            try:
                with self.factory() as session:
                    # sqlite3 SELECT does not implicitly begin a DB transaction.
                    session.connection().exec_driver_sql("BEGIN")
                    existing = session.scalar(
                        select(ManualScanDraft).where(
                            ManualScanDraft.owner_user_id == actor,
                            ManualScanDraft.idempotency_key == key,
                        )
                    )
                    if existing is None:
                        raise ManualScanError("MANUAL_CONFLICT", 409) from None
                    return self._repeat(session, existing, data, digest)
            except SQLAlchemyError:
                raise ManualScanError("MANUAL_STORAGE_FAILURE", 503) from None
        except SQLAlchemyError:
            raise ManualScanError("MANUAL_STORAGE_FAILURE", 503) from None

    @staticmethod
    def _validated(session: Session, row: ManualScanDraft) -> tuple[dict[str, object], bytes]:
        data = row.original_png
        if (
            type(data) is not bytes
            or type(row.revision) is not int
            or not 0 <= row.revision <= _MAX_REVISIONS
            or hashlib.sha256(data).hexdigest() != row.source_sha256
        ):
            raise ManualScanError("MANUAL_IMAGE_CORRUPT", 503)
        try:
            info = inspect_manual_png(data)
        except ManualPngError:
            raise ManualScanError("MANUAL_IMAGE_CORRUPT", 503) from None
        if (info.width, info.height) != (row.width, row.height):
            raise ManualScanError("MANUAL_IMAGE_CORRUPT", 503)
        audit = session.scalar(
            select(ManualScanAudit).where(
                ManualScanAudit.draft_id == row.id, ManualScanAudit.revision == 0
            )
        )
        view = _view(row)
        initial_view = {**view, "revision": 0}
        if (
            audit is None
            or audit.action != "create"
            or audit.actor != row.owner_user_id
            or audit.edited_by_human is not True
            or audit.before != "{}"
            or audit.after != json.dumps(initial_view, sort_keys=True)
            or not audit.trace_id
        ):
            raise ManualScanError("MANUAL_AUDIT_CORRUPT", 503)
        ManualScanService._history(session, row)
        return view, data

    @staticmethod
    def _history(session: Session, draft: ManualScanDraft) -> dict[str, dict[str, object]]:
        audits = list(
            session.scalars(
                select(ManualScanAudit)
                .where(ManualScanAudit.draft_id == draft.id, ManualScanAudit.revision > 0)
                .order_by(ManualScanAudit.revision)
            )
        )
        if len(audits) != draft.revision:
            raise ManualScanError("MANUAL_AUDIT_CORRUPT", 503)
        state: dict[str, dict[str, object]] = {}
        keys: set[str] = set()
        for revision, audit in enumerate(audits, start=1):
            try:
                before, after = json.loads(audit.before), json.loads(audit.after)
                if (
                    audit.revision != revision
                    or audit.actor != draft.owner_user_id
                    or not audit.edited_by_human
                    or not audit.trace_id
                    or audit.action not in {"add_field", "edit_field"}
                    or type(after) is not dict
                    or set(after) != {"field", "operation"}
                    or type(after["operation"]) is not dict
                    or set(after["operation"]) != {"key", "digest"}
                    or type(after["field"]) is not dict
                    or set(after["field"])
                    != {"field_id", "name", "value", "unit", "bbox", "source"}
                ):
                    raise ValueError("invalid audit")
                operation, field = after["operation"], after["field"]
                key, digest, field_id = operation["key"], operation["digest"], field["field_id"]
                if (
                    type(key) is not str
                    or _KEY.fullmatch(key) is None
                    or key in keys
                    or type(digest) is not str
                    or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                    or type(field_id) is not str
                    or re.fullmatch(r"[0-9a-f]{32}", field_id) is None
                    or field["source"] != "manual"
                    or _field_input(
                        {k: field[k] for k in ("name", "value", "unit", "bbox")},
                        draft.width,
                        draft.height,
                    )
                    != {k: field[k] for k in ("name", "value", "unit", "bbox")}
                    or before != state.get(field_id)
                    or (audit.action == "add_field") != (field_id not in state)
                    or audit.before != _json(before)
                    or audit.after != _json(after)
                ):
                    raise ValueError("invalid audit")
                keys.add(key)
                state[field_id] = field
            except (KeyError, TypeError, ValueError, ManualScanError):
                raise ManualScanError("MANUAL_AUDIT_CORRUPT", 503) from None
        actual = list(
            session.scalars(select(ManualScanField).where(ManualScanField.draft_id == draft.id))
        )
        if len(actual) > _MAX_FIELDS or {_row.id: _field_view(_row) for _row in actual} != state:
            raise ManualScanError("MANUAL_AUDIT_CORRUPT", 503)
        return state

    @classmethod
    def _repeat(
        cls, session: Session, row: ManualScanDraft, data: bytes, digest: str
    ) -> dict[str, object]:
        view, saved = cls._validated(session, row)
        if row.source_sha256 != digest or saved != data:
            raise ManualScanError("MANUAL_KEY_CONFLICT", 409)
        return view

    def read(self, *, draft_id: str, actor: str) -> tuple[dict[str, object], bytes]:
        self._actor(actor, "read")
        _private_database(self.engine)
        try:
            with self.factory() as session:
                # Keep draft, audit, and fields on one SQLite read snapshot.
                session.connection().exec_driver_sql("BEGIN")
                row = session.scalar(
                    select(ManualScanDraft).where(
                        ManualScanDraft.id == draft_id, ManualScanDraft.owner_user_id == actor
                    )
                )
                if row is None:
                    raise ManualScanError("MANUAL_NOT_FOUND", 404)
                return self._validated(session, row)
        except SQLAlchemyError:
            raise ManualScanError("MANUAL_STORAGE_FAILURE", 503) from None

    def fields(self, *, draft_id: str, actor: str) -> dict[str, object]:
        self._actor(actor, "read")
        _private_database(self.engine)
        try:
            with self.factory() as session:
                # BEGIN is required because SELECT alone is not transactional in
                # sqlite3 legacy mode. End the read transaction on session close.
                session.connection().exec_driver_sql("BEGIN")
                draft = session.scalar(
                    select(ManualScanDraft).where(
                        ManualScanDraft.id == draft_id, ManualScanDraft.owner_user_id == actor
                    )
                )
                if draft is None:
                    raise ManualScanError("MANUAL_NOT_FOUND", 404)
                self._validated(session, draft)
                state = self._history(session, draft)
                return {"revision": draft.revision, "fields": [state[k] for k in sorted(state)]}
        except SQLAlchemyError:
            raise ManualScanError("MANUAL_STORAGE_FAILURE", 503) from None

    def write_field(
        self,
        *,
        draft_id: str,
        actor: str,
        trace_id: str,
        key: str,
        expected_revision: int,
        field_id: str | None,
        payload: object,
    ) -> dict[str, object]:
        """Create/edit explicit manual values in a single fenced transaction.

        A matching operation-key retry returns its original receipt, never reapplies
        an old edit over later work. Text remains unparsed and units are not inferred.
        """
        self._actor(actor, trace_id)
        if type(key) is not str or _KEY.fullmatch(key) is None:
            raise ManualScanError("MANUAL_KEY_INVALID", 400)
        if type(expected_revision) is not int or not 0 <= expected_revision <= _MAX_REVISIONS:
            raise ManualScanError("MANUAL_REVISION_INVALID", 422)
        if field_id is not None and (
            type(field_id) is not str or re.fullmatch(r"[0-9a-f]{32}", field_id) is None
        ):
            raise ManualScanError("MANUAL_FIELD_NOT_FOUND", 404)
        _private_database(self.engine)
        try:
            with self.factory.begin() as session:
                connection = session.connection()
                mode = connection.exec_driver_sql("PRAGMA journal_mode").scalar()
                synchronous = connection.exec_driver_sql("PRAGMA synchronous").scalar()
                if mode not in {"delete", "truncate", "persist", "wal"} or (
                    type(synchronous) is not int or synchronous < 2
                ):
                    raise ManualScanError("MANUAL_STORAGE_UNSAFE", 503)
                # Obtain SQLite's write reservation before reading any business state.
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                draft = session.scalar(
                    select(ManualScanDraft).where(
                        ManualScanDraft.id == draft_id, ManualScanDraft.owner_user_id == actor
                    )
                )
                if draft is None:
                    raise ManualScanError("MANUAL_NOT_FOUND", 404)
                self._validated(session, draft)
                state = self._history(session, draft)
                clean = _field_input(payload, draft.width, draft.height)
                action = "add_field" if field_id is None else "edit_field"
                request_digest = hashlib.sha256(
                    _json(
                        {
                            "action": action,
                            "expected_revision": expected_revision,
                            "field_id": field_id,
                            "payload": clean,
                        }
                    ).encode()
                ).hexdigest()
                audits = session.scalars(
                    select(ManualScanAudit)
                    .where(ManualScanAudit.draft_id == draft.id, ManualScanAudit.revision > 0)
                    .order_by(ManualScanAudit.revision)
                )
                for audit in audits:
                    recorded = json.loads(audit.after)
                    if recorded["operation"]["key"] == key:
                        if recorded["operation"]["digest"] != request_digest:
                            raise ManualScanError("MANUAL_KEY_CONFLICT", 409)
                        return {
                            "field_id": recorded["field"]["field_id"],
                            "revision": audit.revision,
                            "current_revision": draft.revision,
                            "replayed": True,
                            "execution_eligible": False,
                        }
                if draft.revision != expected_revision:
                    raise ManualScanError("MANUAL_REVISION_CONFLICT", 409)
                if draft.revision >= _MAX_REVISIONS:
                    raise ManualScanError("MANUAL_REVISION_LIMIT", 409)
                before = state.get(field_id) if field_id else None
                if field_id is None:
                    if len(state) >= _MAX_FIELDS:
                        raise ManualScanError("MANUAL_FIELD_LIMIT", 409)
                    field_id = uuid4().hex
                    row = ManualScanField(id=field_id, draft_id=draft.id)
                    session.add(row)
                else:
                    existing_field = session.get(ManualScanField, field_id)
                    if (
                        before is None
                        or existing_field is None
                        or existing_field.draft_id != draft.id
                    ):
                        raise ManualScanError("MANUAL_FIELD_NOT_FOUND", 404)
                    row = existing_field
                bbox = clean["bbox"]
                assert isinstance(bbox, dict)
                row.name = str(clean["name"])
                row.value = clean["value"]  # type: ignore[assignment]
                row.unit = clean["unit"]  # type: ignore[assignment]
                row.x, row.y = bbox["x"], bbox["y"]
                row.width, row.height = bbox["width"], bbox["height"]
                result = session.execute(
                    update(ManualScanDraft)
                    .where(
                        ManualScanDraft.id == draft.id,
                        ManualScanDraft.owner_user_id == actor,
                        ManualScanDraft.revision == expected_revision,
                    )
                    .values(revision=expected_revision + 1)
                )
                if result.rowcount != 1:  # type: ignore[attr-defined]
                    raise ManualScanError("MANUAL_REVISION_CONFLICT", 409)
                draft.revision = expected_revision + 1
                session.flush()
                after = {
                    "field": _field_view(row),
                    "operation": {"key": key, "digest": request_digest},
                }
                session.add(
                    ManualScanAudit(
                        id=uuid4().hex,
                        draft_id=draft.id,
                        revision=draft.revision,
                        action=action,
                        before=_json(before),
                        after=_json(after),
                        actor=actor,
                        trace_id=trace_id,
                        edited_by_human=True,
                        created_at=datetime.now(UTC).replace(tzinfo=None),
                    )
                )
                session.flush()
                return {
                    "field_id": field_id,
                    "revision": draft.revision,
                    "current_revision": draft.revision,
                    "replayed": False,
                    "execution_eligible": False,
                }
        except IntegrityError:
            raise ManualScanError("MANUAL_REVISION_CONFLICT", 409) from None
        except SQLAlchemyError:
            raise ManualScanError("MANUAL_STORAGE_FAILURE", 503) from None
