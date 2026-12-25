"""Explicit human confirmation, without quality judgment or WPS execution."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.application.manual_review_candidate import ManualReviewCandidateService
from src.application.manual_scan_service import (
    _KEY,
    ManualScanError,
    ManualScanService,
    _json,
    _private_database,
)
from src.infrastructure.db.manual_scan_tables import ManualReviewConfirmation, ManualScanDraft

_NONBLOCKING = {"STANDARD_SELECTION_UNVERIFIED", "MISSING_RESULT_REQUIRES_REVIEW"}


class ManualReviewConfirmationService:
    def __init__(self, manual: ManualScanService) -> None:
        self.manual = manual
        self.candidate = ManualReviewCandidateService(manual)

    @staticmethod
    def _request_digest(
        *,
        draft_id: str,
        actor: str,
        trace_id: str,
        key: str,
        candidate_request: object,
        expected_digest: str,
    ) -> str:
        return hashlib.sha256(
            _json(
                {
                    "draft_id": draft_id,
                    "actor": actor,
                    "trace_id": trace_id,
                    "operation_key": key,
                    "candidate_request": candidate_request,
                    "expected_digest": expected_digest,
                    "confirmed": True,
                }
            ).encode()
        ).hexdigest()

    def _incoming_digest(self, **kwargs: Any) -> str:
        try:
            return self._request_digest(**kwargs)
        except (TypeError, ValueError, RecursionError):
            raise ManualScanError("MANUAL_CONFIRMATION_INVALID", 422) from None

    def _verify_record(self, row: ManualReviewConfirmation, actor: str) -> dict[str, Any]:
        try:
            args = json.loads(row.candidate_request)
            snapshot = json.loads(row.candidate_snapshot)
            keys = {
                "expected_revision",
                "model_id",
                "target_sheet",
                "detection_date",
                "production_date",
                "batch_no",
                "package_no",
                "single_package_confirmed",
                "field_columns",
            }
            if (
                type(args) is not dict
                or set(args) != keys
                or type(snapshot) is not dict
                or row.actor != actor
                or row.owner_user_id != actor
                or row.edited_by_human is not True
                or type(row.operation_key) is not str
                or _KEY.fullmatch(row.operation_key) is None
                or type(row.trace_id) is not str
                or not 1 <= len(row.trace_id) <= 64
                or type(row.id) is not str
                or re.fullmatch(r"[0-9a-f]{32}", row.id) is None
                or type(row.draft_id) is not str
                or re.fullmatch(r"[0-9a-f]{32}", row.draft_id) is None
                or type(row.candidate_digest) is not str
                or re.fullmatch(r"[0-9a-f]{64}", row.candidate_digest) is None
                or type(row.request_digest) is not str
                or re.fullmatch(r"[0-9a-f]{64}", row.request_digest) is None
                or snapshot.get("candidate_digest") != row.candidate_digest
                or snapshot.get("owner_user_id") != actor
                or snapshot.get("draft_id") != row.draft_id
                or snapshot.get("review_confirmed") is not False
                or snapshot.get("execution_eligible") is not False
                or snapshot.get("quality_release") is not False
                or _json(args) != row.candidate_request
                or _json(snapshot) != row.candidate_snapshot
            ):
                raise ValueError
            if (
                self._request_digest(
                    draft_id=row.draft_id,
                    actor=actor,
                    trace_id=row.trace_id,
                    key=row.operation_key,
                    candidate_request=args,
                    expected_digest=row.candidate_digest,
                )
                != row.request_digest
            ):
                raise ValueError
            payload = {
                k: v
                for k, v in snapshot.items()
                if k
                not in {
                    "candidate_digest",
                    "review_confirmed",
                    "execution_eligible",
                    "quality_release",
                }
            }
            from src.application.review_service import canonical

            if hashlib.sha256(canonical(payload).encode()).hexdigest() != row.candidate_digest:
                raise ValueError
            return args
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise ManualScanError("MANUAL_CONFIRMATION_CORRUPT", 503) from None

    def _matching_candidate(
        self, session: Session, row: ManualReviewConfirmation, actor: str
    ) -> dict[str, Any] | None:
        args = self._verify_record(row, actor)
        try:
            current = self.candidate.preview(
                draft_id=row.draft_id, actor=actor, _session=session, **args
            )
            return current if current["candidate_digest"] == row.candidate_digest else None
        except ManualScanError as exc:
            if exc.code in {"MANUAL_REVISION_CONFLICT", "MANUAL_CANDIDATE_MAPPING_INVALID"}:
                return None
            raise
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise ManualScanError("MANUAL_CONFIRMATION_CORRUPT", 503) from None

    def _receipt(
        self, session: Session, row: ManualReviewConfirmation, actor: str, replayed: bool
    ) -> dict[str, object]:
        current = self._matching_candidate(session, row, actor) is not None
        return {
            "confirmation_id": row.id,
            "draft_id": row.draft_id,
            "candidate_digest": row.candidate_digest,
            "status": "matches_current_context" if current else "context_changed",
            "replayed": replayed,
            "review_confirmed": current,
            "execution_eligible": False,
            "quality_release": False,
        }

    def confirm(
        self,
        *,
        draft_id: str,
        actor: str,
        trace_id: str,
        key: str,
        expected_digest: object,
        confirmed: object,
        candidate_request: dict[str, Any],
    ) -> dict[str, object]:
        self.manual._actor(actor, trace_id)
        if type(key) is not str or _KEY.fullmatch(key) is None:
            raise ManualScanError("MANUAL_KEY_INVALID", 400)
        if (
            confirmed is not True
            or type(expected_digest) is not str
            or re.fullmatch(r"[0-9a-f]{64}", expected_digest) is None
        ):
            raise ManualScanError("MANUAL_CONFIRMATION_INVALID", 422)
        _private_database(self.manual.engine)
        try:
            with self.manual.factory.begin() as session:
                connection = session.connection()
                mode = connection.exec_driver_sql("PRAGMA journal_mode").scalar()
                sync = connection.exec_driver_sql("PRAGMA synchronous").scalar()
                if (
                    mode not in {"delete", "truncate", "persist", "wal"}
                    or type(sync) is not int
                    or sync < 2
                ):
                    raise ManualScanError("MANUAL_STORAGE_UNSAFE", 503)
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                draft = session.scalar(
                    select(ManualScanDraft).where(
                        ManualScanDraft.id == draft_id, ManualScanDraft.owner_user_id == actor
                    )
                )
                if draft is None:
                    raise ManualScanError("MANUAL_NOT_FOUND", 404)
                self.manual._validated(session, draft)
                existing = session.scalar(
                    select(ManualReviewConfirmation).where(
                        ManualReviewConfirmation.owner_user_id == actor,
                        ManualReviewConfirmation.operation_key == key,
                    )
                )
                if existing is not None:
                    self._verify_record(existing, actor)
                    digest = self._incoming_digest(
                        draft_id=draft_id,
                        actor=actor,
                        trace_id=existing.trace_id,
                        key=key,
                        candidate_request=candidate_request,
                        expected_digest=expected_digest,
                    )
                    if existing.request_digest != digest or existing.draft_id != draft_id:
                        raise ManualScanError("MANUAL_KEY_CONFLICT", 409)
                    return self._receipt(session, existing, actor, True)
                # Do not silently recreate a record whose operation key was damaged.
                for prior in session.scalars(
                    select(ManualReviewConfirmation).where(
                        ManualReviewConfirmation.draft_id == draft_id
                    )
                ):
                    self._verify_record(prior, actor)
                digest = self._incoming_digest(
                    draft_id=draft_id,
                    actor=actor,
                    trace_id=trace_id,
                    key=key,
                    candidate_request=candidate_request,
                    expected_digest=expected_digest,
                )
                candidate = self.candidate.preview(
                    draft_id=draft_id, actor=actor, _session=session, **candidate_request
                )
                if candidate["candidate_digest"] != expected_digest:
                    raise ManualScanError("MANUAL_CANDIDATE_CHANGED", 409)
                if any(issue["code"] not in _NONBLOCKING for issue in candidate["issues"]):
                    raise ManualScanError("MANUAL_CONFIRMATION_INCOMPLETE", 409)
                row = ManualReviewConfirmation(
                    id=uuid4().hex,
                    draft_id=draft_id,
                    owner_user_id=actor,
                    operation_key=key,
                    request_digest=digest,
                    candidate_digest=expected_digest,
                    candidate_request=_json(candidate_request),
                    candidate_snapshot=_json(candidate),
                    actor=actor,
                    trace_id=trace_id,
                    edited_by_human=True,
                    created_at=datetime.now(UTC),
                )
                session.add(row)
                session.flush()
                return self._receipt(session, row, actor, False)
        except SQLAlchemyError:
            raise ManualScanError("MANUAL_STORAGE_FAILURE", 503) from None

    @contextmanager
    def _read_record(
        self, *, draft_id: str, confirmation_id: str, actor: str
    ) -> Iterator[tuple[Session, ManualReviewConfirmation]]:
        self.manual._actor(actor, "read-confirmation")
        _private_database(self.manual.engine)
        try:
            with self.manual.factory() as session:
                session.connection().exec_driver_sql("BEGIN")
                row = session.scalar(
                    select(ManualReviewConfirmation).where(
                        ManualReviewConfirmation.id == confirmation_id,
                        ManualReviewConfirmation.draft_id == draft_id,
                        ManualReviewConfirmation.owner_user_id == actor,
                    )
                )
                if row is None:
                    raise ManualScanError("MANUAL_NOT_FOUND", 404)
                yield session, row
        except SQLAlchemyError:
            raise ManualScanError("MANUAL_STORAGE_FAILURE", 503) from None

    def read(self, *, draft_id: str, confirmation_id: str, actor: str) -> dict[str, object]:
        with self._read_record(draft_id=draft_id, confirmation_id=confirmation_id, actor=actor) as (
            session,
            row,
        ):
            return self._receipt(session, row, actor, False)

    def read_matching_candidate(
        self, *, draft_id: str, confirmation_id: str, actor: str
    ) -> dict[str, Any]:
        """Rebuild a confirmed candidate from the same SQLite read snapshot."""
        with self._read_record(draft_id=draft_id, confirmation_id=confirmation_id, actor=actor) as (
            session,
            row,
        ):
            candidate = self._matching_candidate(session, row, actor)
            if candidate is None:
                raise ManualScanError("MANUAL_CONFIRMATION_CONTEXT_CHANGED", 409)
            if any(issue["code"] not in _NONBLOCKING for issue in candidate["issues"]):
                raise ManualScanError("MANUAL_CONFIRMATION_INCOMPLETE", 409)
            return candidate
