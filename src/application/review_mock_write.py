"""M6 data-only mock writes using the existing ledger and read-after-write engine.

The review pointer is explicitly not a quality JudgmentRun. All target IDs and columns
below belong only to the synthetic mock target; they are not production WPS mappings.
"""

from __future__ import annotations

import fcntl
import hashlib
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy.orm import Session, sessionmaker

from src.adapters.wps.idempotency import build_payload_snapshot, expected_payload_digest
from src.adapters.wps.mock_adapter import MockSheetAdapter, MockTargetConfig
from src.adapters.wps.ports import SyncStatus
from src.application.audit_service import AuditEvent, AuditService
from src.application.review_judgment import review_judgment_policy
from src.application.review_service import REVIEW_SHEETS, ReviewError, ReviewService, canonical
from src.application.spec_codec import CriterionPayload, decode_criterion
from src.application.wps_confirmation_context import ConfirmationSubject
from src.application.wps_confirmation_gate import GateQuery
from src.application.wps_confirmation_record import (
    ConfirmationDomain,
    DenialCode,
    VerificationResult,
)
from src.application.wps_sync_service import CandidateSpec, RunPointer, SyncReport, SyncRequest
from src.application.wps_write_assembly import build_wps_mock_write_service
from src.domain.extraction.types import NumericValue, Qualifier
from src.domain.judgment.engine import evaluate
from src.domain.judgment.types import (
    CompareTarget,
    FormulaCriterion,
    Measurement,
    SpecItem,
    StandardKind,
)
from src.infrastructure.observability import trace_id_context


def _reported_values(view: dict[str, Any], field: dict[str, Any]) -> dict[str, str]:
    name = field["field_name"]
    rules = [
        item
        for item in view["standard_context"]
        if item["model_id"] == field["model_id"]
        and item["item_code"] == name
        and item["standard_kind"] == "customer"
        and item["status"] == "effective"
        and item["effective_from"] <= view["detection_date"]
        and (item["effective_to"] is None or view["detection_date"] < item["effective_to"])
    ]
    if len(rules) != 1:
        # Missing/ambiguous standards never invent a reporting transformation.
        return {}
    rule = rules[0]
    criterion = decode_criterion(
        CriterionPayload(
            rule["criterion_type"], rule["criterion_payload"], rule["criterion_digest"]
        )
    )
    if not isinstance(criterion, FormulaCriterion) or criterion.expression != f"{name} - 0.5":
        return {}
    number = Decimal(field["normalized_value"]) if field["normalized_value"] is not None else None
    numeric = NumericValue(
        field["raw_text"],
        number,
        field["unit"],
        Qualifier(field["qualifier"]),
        Decimal(field["uncertainty"]) if field["uncertainty"] is not None else None,
    )
    measurement = Measurement(
        name,
        field["raw_text"],
        numeric=numeric,
        variables={name: number}
        if (
            number is not None
            and field["qualifier"] == "none"
            and field["uncertainty"] is None
            and not field.get("uncertainty_invalid", False)
            and not field["needs_review"]
            and field["unit"] == rule["unit"]
        )
        else {},
    )
    result = evaluate(
        measurement,
        SpecItem(
            f"export:{name}",
            rule["spec_version"],
            StandardKind.CUSTOMER,
            name,
            rule["item_name"],
            rule["unit"],
            False,
            CompareTarget(rule["compare_target"]),
            criterion,
        ),
        policy=review_judgment_policy(),
    )
    interval = result.measured_interval
    return {
        f"reported:{name}": "" if result.measured is None else str(result.measured),
        f"reported_lower:{name}": ""
        if interval is None or interval.low is None
        else str(interval.low),
        f"reported_upper:{name}": ""
        if interval is None or interval.high is None
        else str(interval.high),
        f"reported_lower_closed:{name}": str(interval.low_closed if interval else False).lower(),
        f"reported_upper_closed:{name}": str(interval.high_closed if interval else False).lower(),
        f"derivation:{name}": criterion.expression,
        f"derivation_spec:{name}": rule["spec_version"],
    }


class _ReviewAuthority:
    def __init__(
        self,
        review: ReviewService,
        actor: str,
        batch_id: str,
        digest: str,
        subject: ConfirmationSubject,
    ):
        self.review, self.actor, self.batch_id = review, actor, batch_id
        self.digest, self.subject = digest, subject

    def current_runs(self, batch_id: str) -> tuple[RunPointer, ...]:
        if batch_id != self.batch_id:
            return ()
        view = self.review.read(batch_id=batch_id, actor=self.actor)
        if not view["data_confirmed"] or view["digest"] != self.digest:
            return ()
        return (RunPointer(self.subject.judgment_run_id, self.digest, "data_confirmed", 1, True),)

    def verify(self, *, query: GateQuery, now: datetime) -> VerificationResult:
        # A data attestation never authorizes overwriting an existing business candidate.
        if (
            query.domain is ConfirmationDomain.MODEL_RISK
            and query.subject == self.subject
            and query.expected_input_digest == self.digest
            and self.current_runs(self.batch_id)
        ):
            return VerificationResult(True, self.digest, None, "DATA_ONLY")
        return VerificationResult(
            False, "", DenialCode.PROVIDER_DENIED, "REVIEW_NOT_CURRENT_OR_DUPLICATE"
        )


class ReviewMockWriteService:
    def __init__(self, factory: sessionmaker[Session], review: ReviewService, root: Path):
        self.factory, self.review, self.root = factory, review, root

    def _prepare(
        self, *, batch_id: str, actor: str, expected_revision: int, expected_digest: str
    ) -> tuple[dict[str, Any], dict[str, str], str, MockTargetConfig]:
        view = self.review.read(batch_id=batch_id, actor=actor)
        if view["revision"] != expected_revision or view["digest"] != expected_digest:
            raise ReviewError("REVIEW_DIGEST_CHANGED")
        identity = view["identity"]
        if not view["data_confirmed"] or identity.get("target_sheet") not in REVIEW_SHEETS:
            raise ReviewError("REVIEW_CONFIRMATION_REQUIRED")
        groups = {(f["group_key"], f["record_no"]) for f in view["fields"]}
        if len(groups) != 1 or any(not g or r is None for g, r in groups):
            raise ReviewError("MULTI_RECORD_IDENTITY_REQUIRES_SEPARATE_REVIEW")
        values: dict[str, str] = {
            "batch_no": identity["batch_no"],
            "package_no": identity["package_no"],
            "model_code": identity["target_sheet"].removeprefix("示例"),
            "detection_date": view["detection_date"],
        }
        for field in view["fields"]:
            name = field["field_name"]
            if not name or len(name) > 128 or f"measurement:{name}" in values:
                raise ReviewError("MOCK_FIELD_MAPPING_AMBIGUOUS")
            # Empty remains empty; qualifiers and uncertainty remain explicit, not zero.
            number = field["normalized_value"]
            text = (
                ""
                if number is None
                else (
                    ("" if field["qualifier"] == "none" else field["qualifier"])
                    + number
                    + ("" if field["uncertainty"] is None else "±" + field["uncertainty"])
                )
            )
            values[f"measurement:{name}"] = text
            values[f"unit:{name}"] = field["unit"] or ""
            values.update(_reported_values(view, field))
        target_key = hashlib.sha256(
            canonical([actor, identity["target_sheet"]]).encode()
        ).hexdigest()
        config = MockTargetConfig(
            "kdocs",
            "ksheet_v1",
            f"m6-mock-{target_key}",
            "synthetic-packaging",
            tuple(sorted(values)),
            "m6-data-only-v1",
        )
        return view, values, target_key, config

    def comparison(
        self, *, batch_id: str, actor: str, expected_revision: int, expected_digest: str
    ) -> dict[str, Any]:
        view, values, target_key, config = self._prepare(
            batch_id=batch_id,
            actor=actor,
            expected_revision=expected_revision,
            expected_digest=expected_digest,
        )
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / f"{target_key}.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ReviewError("MOCK_TARGET_BUSY") from None
            adapter = MockSheetAdapter(config, self.root / f"{target_key}.json")
            candidates = [
                row
                for row in adapter.rows_snapshot()
                if row.get("batch_no") == values["batch_no"]
                and row.get("package_no") == values["package_no"]
            ]
            result = {
                "review_digest": view["digest"],
                "proposed": values,
                "existing": candidates,
                "target_sheet": view["identity"]["target_sheet"],
            }
            return {
                **result,
                "comparison_digest": hashlib.sha256(canonical(result).encode()).hexdigest(),
            }

    def decide(
        self,
        *,
        batch_id: str,
        actor: str,
        trace_id: str,
        expected_revision: int,
        expected_digest: str,
        comparison_digest: str,
        decision: str,
    ) -> dict[str, Any]:
        if decision not in {"keep_existing", "cancel_write"}:
            raise ReviewError("UNSUPPORTED_CONFLICT_DECISION", 422)
        compared = self.comparison(
            batch_id=batch_id,
            actor=actor,
            expected_revision=expected_revision,
            expected_digest=expected_digest,
        )
        if not compared["existing"] or compared["comparison_digest"] != comparison_digest:
            raise ReviewError("MOCK_CANDIDATE_CHANGED")
        with self.factory.begin() as session:
            from src.application.review_service import _batch, _snapshot
            from src.infrastructure.db.review_tables import HumanReview

            batch = _batch(session, batch_id, actor)
            state = session.get(HumanReview, batch_id)
            before = _snapshot(session, batch, state)
            if before["digest"] != expected_digest:
                raise ReviewError("REVIEW_DIGEST_CHANGED")
            state = ReviewService._claim(session, batch_id, expected_revision)
            ReviewService._invalidate(session, batch_id, state)
            ReviewService._audit(
                session,
                batch_id,
                state.revision,
                "resolve_mock_duplicate",
                compared,
                {"decision": decision, "target_unchanged": True},
                actor,
                trace_id,
            )
            session.flush()
            return {
                "decision": decision,
                "target_unchanged": True,
                "review": _snapshot(session, batch, state),
            }

    def write(
        self, *, batch_id: str, actor: str, expected_revision: int, expected_digest: str
    ) -> SyncReport:
        view, values, target_key, config = self._prepare(
            batch_id=batch_id,
            actor=actor,
            expected_revision=expected_revision,
            expected_digest=expected_digest,
        )
        identity = view["identity"]
        record_key = hashlib.sha256(
            canonical([identity["batch_no"], identity["package_no"]]).encode()
        ).hexdigest()
        # wps_sync_log.judgment_run_id is VARCHAR(64): 13-char prefix + 51 hex chars.
        run_id = f"human-review:{expected_digest[:51]}"
        subject = ConfirmationSubject(
            config.platform,
            actor,
            batch_id,
            config.file_id,
            config.sheet_id,
            run_id,
            expected_digest,
            record_key,
            "append",
            "review-data",
            config.mapping_version,
            expected_payload_digest(build_payload_snapshot(values), config.mapping_version),
        )
        authority = _ReviewAuthority(self.review, actor, batch_id, expected_digest, subject)
        self.root.mkdir(parents=True, exist_ok=True)
        # Serialize this synthetic target across processes; preserve the lock inode.
        with (self.root / f"{target_key}.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ReviewError("MOCK_TARGET_BUSY") from None
            # Existing sync engine owns claims, idempotency, candidate refusal and readback.
            with self.factory() as session:
                service = build_wps_mock_write_service(
                    session=session,
                    config=config,
                    state_path=self.root / f"{target_key}.json",
                    run_pointer=authority,
                    probe_factory=lambda adapter: adapter,
                    clock=lambda: datetime.now(UTC),
                    confirmation_gate=authority,
                )
                request = SyncRequest(
                    batch_id,
                    config.platform,
                    actor,
                    config.file_id,
                    None,
                    config.sheet_id,
                    record_key,
                    "append",
                    "review-data",
                    values,
                    config.mapping_version,
                    CandidateSpec("batch_no", "package_no"),
                    requires_human_confirmation=True,
                )
                audit = AuditService(self.factory)
                trace = trace_id_context.get()
                if trace == "-":
                    trace = uuid4().hex
                audit.batch_event(
                    event=AuditEvent.WPS_WRITEBACK,
                    batch_id=batch_id,
                    actor=actor,
                    trace_id=trace,
                    after={"mode": "mock", "status": "started"},
                )
                report = service.new_sync(request)
                audit.batch_event(
                    event=AuditEvent.WPS_WRITEBACK,
                    batch_id=batch_id,
                    actor=actor,
                    trace_id=trace,
                    after={
                        "mode": "mock",
                        "status": report.status.value,
                        "operation_key": report.operation_key,
                        "write_calls": report.write_calls,
                        "readback_verified": report.status == SyncStatus.CONFIRMED_WRITTEN,
                    },
                )
                return report
