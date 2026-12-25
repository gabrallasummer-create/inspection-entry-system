from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.auth_context import Principal
from src.api.deps import COMPANY_ID, get_session_factory
from src.api.detection_queries import router
from src.api.errors import install_exception_handlers
from src.application.judgment_service import (
    _canonical_context_of,
    _canonical_input_of,
    spec_digest_of,
)
from src.application.review_judgment import review_judgment_policy
from src.application.roles import Role
from src.domain.judgment.types import (
    CompareTarget,
    SpecItem,
    StandardKind,
    UnilateralUpper,
    policy_digest,
)
from src.infrastructure.db.base import Base
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.db.judgment_tables import (
    JudgmentItem,
    JudgmentRecord,
    JudgmentRun,
    SpecVersion,
)
from src.infrastructure.db.model_tables import ModelMaster

_PATH = "/api/v1/detection-results"
_DATE = date(2026, 9, 10)
_NOW = datetime(2026, 9, 10)


def _batch(session: Session, batch_id: str, owner: str | None, detected: date) -> None:
    session.add(
        ScanBatch(
            id=batch_id,
            owner_user_id=owner,
            uploaded_by=owner or "legacy",
            detection_date=detected,
            file_name="sample",
            file_digest=batch_id,
            ingest_identity=batch_id,
            trace_id=batch_id,
            attempt_token=batch_id,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )


def _run(
    session: Session,
    batch_id: str,
    run_id: str,
    records: list[tuple[str, str, str]],
    *,
    current: bool = True,
) -> None:
    session.add(
        JudgmentRun(
            id=run_id,
            batch_id=batch_id,
            policy_version="v1",
            status="ok",
            is_current=current,
            started_at=_NOW,
            finished_at=_NOW,
        )
    )
    for key, quality, workflow in records:
        session.add(
            JudgmentRecord(
                id=f"{run_id}-{key}",
                batch_id=batch_id,
                run_id=run_id,
                record_key=key,
                quality_status=quality,
                workflow_status=workflow,
                spec_version="v1",
                policy_version="v1",
                created_at=_NOW,
                updated_at=_NOW,
            )
        )


def _failure_items(session: Session) -> None:
    run = session.get(JudgmentRun, "active")
    assert run is not None
    policy = review_judgment_policy()
    items = [
        SpecItem(
            "customer-cu",
            "v1",
            StandardKind.CUSTOMER,
            "cu",
            "铜",
            "ppm",
            False,
            CompareTarget.MEASURED,
            UnilateralUpper(Decimal("10"), True),
        ),
        SpecItem(
            "internal-cu",
            "v1",
            StandardKind.INTERNAL,
            "cu",
            "内控铜",
            "ppm",
            False,
            CompareTarget.MEASURED,
            UnilateralUpper(Decimal("10"), True),
        ),
    ]
    digest = spec_digest_of(items)
    run.spec_version = "v1"
    run.policy_version = policy_digest(policy)
    run.input_snapshot = _canonical_input_of(
        batch_id=run.batch_id,
        readings=(),
        field_item_map={},
        spec_version="v1",
        policy_version=run.policy_version,
        spec_digest=digest,
    )
    run.input_digest = sha256(run.input_snapshot.encode()).hexdigest()
    record = session.get(JudgmentRecord, "active-P2")
    assert record is not None
    record.policy_version = run.policy_version
    record.input_digest = run.input_digest
    run.context_snapshot = _canonical_context_of(
        policy=policy,
        spec_version="v1",
        spec_digest=digest,
        spec_items=items,
    )
    for index, (record, item, kind, status) in enumerate(
        [
            ("active-P2", "customer-cu", "customer", "fail"),
            ("active-P2", "customer-cu", "customer", "fail"),
            ("active-P2", "internal-cu", "internal", "fail"),
            ("active-P2", "missing", "customer", "fail"),
            ("active-P2", "missing", "internal", "not_judged"),
            ("superseded-P4", "other-item", "customer", "fail"),
            ("other-excluded", "other-item", "customer", "fail"),
            ("old-excluded", "other-item", "customer", "fail"),
            ("legacy-excluded", "other-item", "customer", "fail"),
        ]
    ):
        session.add(
            JudgmentItem(
                id=f"item-{index}",
                record_id=record,
                spec_item_id=item,
                standard_kind=kind,
                status=status,
                spec_version="v1",
                policy_version=run.policy_version,
                judgment_type="unilateral_upper",
                created_at=_NOW,
            )
        )


def _model_catalog(session: Session) -> None:
    for version, model_id, code in (
        ("v1", "mine-model", "SYN-001"),
        ("other-spec", "other-model", "PRIVATE-SYN-002"),
    ):
        session.add(
            ModelMaster(
                id=model_id,
                model_code=code,
                name=code,
                category="synthetic",
                status="enabled",
                effective_from=_DATE,
                source="synthetic",
                created_by="fixture",
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
        session.add(
            SpecVersion(
                id=version,
                spec_version=version,
                model_id=model_id,
                version_no="test",
                effective_from=_DATE,
                status="effective",
                published_by="fixture",
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
    other = session.get(JudgmentRun, "other")
    other_record = session.get(JudgmentRecord, "other-excluded")
    other.spec_version = other_record.spec_version = "other-spec"


@pytest.fixture
def client() -> TestClient:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(
        engine,
        tables=[
            ScanBatch.__table__,
            JudgmentRun.__table__,
            JudgmentRecord.__table__,
            JudgmentItem.__table__,
            SpecVersion.__table__,
            ModelMaster.__table__,
        ],
    )
    factory = sessionmaker(engine)
    with factory.begin() as session:
        _batch(session, "mine", "alice", _DATE)
        _batch(session, "other", "bob", _DATE)
        _batch(session, "old", "alice", date(2026, 8, 31))
        _batch(session, "legacy", None, _DATE)
        _run(
            session,
            "mine",
            "active",
            [
                ("P1", "pass", "pass"),
                ("P2", "fail", "pending_review"),
                ("P3", "not_judged", "not_judged"),
            ],
        )
        _run(session, "mine", "superseded", [("P4", "fail", "pending_review")], current=False)
        for batch in ("other", "old", "legacy"):
            _run(session, batch, batch, [("excluded", "fail", "pending_review")])
        session.flush()
        _failure_items(session)
        _model_catalog(session)
        _batch(session, "bulk", "alice", date(2026, 10, 1))
        _run(session, "bulk", "bulk", [(f"P{i:03}", "pass", "pass") for i in range(101)])
    app = FastAPI()
    install_exception_handlers(app)
    app.include_router(router)
    app.dependency_overrides[get_session_factory] = lambda: factory

    @app.middleware("http")
    async def principal(request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.headers.get("test-login") == "yes":
            role = Role(request.headers.get("test-role", Role.OPERATOR.value))
            request.state.principal = Principal("alice", COMPANY_ID, "", role)
        return await call_next(request)

    return TestClient(app)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("全部", ["P1", "P2", "P3"]),
        ("合格", ["P1"]),
        ("不合格", ["P2"]),
        ("待复核", ["P2"]),
        ("未判定", ["P3"]),
    ],
)
def test_query_returns_current_owned_records(
    client: TestClient, status: str, expected: list[str]
) -> None:
    response = client.get(
        _PATH,
        params={"question": f"2026-09-10 至 2026-09-10 的{status}检测记录"},
        headers={"test-login": "yes"},
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["has_next"] is False
    assert result["summary"] == {"total": 3, "passed": 1, "failed": 1, "not_judged": 1}
    assert [record["record_key"] for record in result["records"]] == expected
    assert all(record["batch_id"] == "mine" for record in result["records"])


@pytest.mark.parametrize(
    "question",
    [
        "删除全部记录",
        "2026-02-30至2026-09-30的全部检测记录",
        "2026-09-30至2026-09-01的全部检测记录",
        "2025-09-01至2026-09-30的全部检测记录",
        "2026-09-01至2026-09-30的全部检测记录; DROP TABLE scan_batch",
    ],
)
def test_query_rejects_unsupported_input(client: TestClient, question: str) -> None:
    response = client.get(_PATH, params={"question": question}, headers={"test-login": "yes"})
    assert response.status_code == 422


def test_query_requires_server_side_principal(client: TestClient) -> None:
    response = client.get(
        _PATH, params={"question": "2026-09-01至2026-09-30的全部检测记录", "owner_user_id": "alice"}
    )
    assert response.status_code == 503


def test_query_paginates_records_on_the_same_date(client: TestClient) -> None:
    response = client.get(
        _PATH,
        params={"question": "2026-10-01至2026-10-01的全部检测记录"},
        headers={"test-login": "yes"},
    )
    assert response.status_code == 200
    assert response.json()["has_next"] is True
    assert len(response.json()["records"]) == 100
    assert response.json()["summary"]["total"] == 101

    second = client.get(
        _PATH,
        params={"question": "2026-10-01至2026-10-01的全部检测记录", "page": 2},
        headers={"test-login": "yes"},
    )
    assert second.status_code == 200
    assert second.json()["has_next"] is False
    assert second.json()["summary"] == response.json()["summary"]
    assert [record["record_key"] for record in second.json()["records"]] == ["P100"]


def test_detection_summary_is_available_for_empty_filtered_page(client: TestClient) -> None:
    response = client.get(
        _PATH,
        params={"question": "2026-10-01至2026-10-01的不合格检测记录"},
        headers={"test-login": "yes"},
    )
    assert response.status_code == 200
    assert response.json() == {
        "records": [],
        "has_next": False,
        "summary": {"total": 101, "passed": 101, "failed": 0, "not_judged": 0},
    }


def test_failure_ranking_uses_owned_current_snapshot_and_distinct_records(client) -> None:
    response = client.get(
        _PATH + "/failure-ranking",
        params={"question": "2026-09-10至2026-09-10的合格检测记录"},
        headers={"test-login": "yes"},
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "items": [
            {"standard_kind": "customer", "item_code": "cu", "item_name": "铜", "count": 1},
            {"standard_kind": "internal", "item_code": "cu", "item_name": "内控铜", "count": 1},
        ],
        "unmapped_failures": 1,
    }


def test_failure_ranking_refuses_partial_results_when_work_is_over_limit(client, monkeypatch):
    monkeypatch.setattr("src.application.query_copilot._MAX_FAILURE_GROUPS", 1)
    result = client.get(
        _PATH + "/failure-ranking",
        params={"question": "2026-09-10至2026-09-10的全部检测记录"},
        headers={"test-login": "yes"},
    )
    assert result.status_code == 422
    assert result.json()["code"] == "DETECTION_QUERY_INVALID"


def test_failure_ranking_applies_order_and_limit(client, monkeypatch):
    factory = client.app.dependency_overrides[get_session_factory]()
    with factory.begin() as session:
        run = session.get(JudgmentRun, "active")
        session.add(
            JudgmentRecord(
                id="active-P5",
                batch_id="mine",
                run_id="active",
                record_key="P5",
                quality_status="fail",
                workflow_status="pending_review",
                spec_version="v1",
                policy_version=run.policy_version,
                input_digest=run.input_digest,
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
        session.add(
            JudgmentItem(
                id="additional",
                record_id="active-P5",
                spec_item_id="internal-cu",
                standard_kind="internal",
                status="fail",
                spec_version="v1",
                policy_version=run.policy_version,
                judgment_type="unilateral_upper",
                created_at=_NOW,
            )
        )
    monkeypatch.setattr("src.application.query_copilot._FAILURE_LIMIT", 1)
    result = client.get(
        _PATH + "/failure-ranking",
        params={"question": "2026-09-10至2026-09-10的全部检测记录"},
        headers={"test-login": "yes"},
    )
    assert result.status_code == 200, result.text
    assert [(item["standard_kind"], item["count"]) for item in result.json()["items"]] == [
        ("internal", 2)
    ]


@pytest.mark.parametrize("field", ["spec_version", "policy_version", "input_digest"])
def test_failure_ranking_excludes_record_not_bound_to_run(client, field):
    factory = client.app.dependency_overrides[get_session_factory]()
    with factory.begin() as session:
        record = session.get(JudgmentRecord, "active-P2")
        setattr(record, field, "different")
    result = client.get(
        _PATH + "/failure-ranking",
        params={"question": "2026-09-10至2026-09-10的全部检测记录"},
        headers={"test-login": "yes"},
    )
    assert result.status_code == 200, result.text
    assert result.json() == {"items": [], "unmapped_failures": 3}


def test_model_groups_isolate_owner_and_separate_unlinked(client):
    result = client.get(
        _PATH + "/models",
        params={"question": "2026-09-10至2026-09-10的合格检测记录"},
        headers={"test-login": "yes"},
    )
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    assert sorted(result.json(), key=lambda row: row["model_code"] or "") == [
        {"model_code": None, "total": 2, "passed": 1, "failed": 0, "not_judged": 1},
        {"model_code": "SYN-001", "total": 1, "passed": 0, "failed": 1, "not_judged": 0},
    ]


@pytest.mark.parametrize(("code", "expected"), [("SYN-001", ["P2"]), ("PRIVATE-SYN-002", [])])
def test_model_filter_applies_to_summary_records_and_ranking(client, code, expected):
    params = {"question": "2026-09-10至2026-09-10的不合格检测记录", "model_code": code}
    headers = {"test-login": "yes"}
    result = client.get(_PATH, params=params, headers=headers)
    assert result.status_code == 200, result.text
    assert [r["record_key"] for r in result.json()["records"]] == expected
    assert result.json()["summary"] == {
        "total": len(expected),
        "passed": 0,
        "failed": len(expected),
        "not_judged": 0,
    }
    ranked = client.get(_PATH + "/failure-ranking", params=params, headers=headers)
    assert ranked.status_code == 200, ranked.text
    assert len(ranked.json()["items"]) == (2 if expected else 0)
    assert ranked.json()["unmapped_failures"] == len(expected)


def _capability_result(client: TestClient, model: str = "SYN-001", *, signed_in: bool = True):
    return client.get(
        _PATH + "/capability",
        params={"question": "2026-09-10至2026-09-10的合格检测记录", "model_code": model},
        headers={"test-login": "yes"} if signed_in else {},
    )


def _attach_point(session: Session, run: JudgmentRun, record_id: str, value: str) -> JudgmentItem:
    record = session.get(JudgmentRecord, record_id)
    assert record is not None
    record.spec_version = run.spec_version
    record.policy_version = run.policy_version
    record.input_digest = run.input_digest
    failed = Decimal(value) > 10
    item = JudgmentItem(
        id=f"point-{record_id}",
        record_id=record_id,
        spec_item_id="internal-cu",
        standard_kind="internal",
        status="fail" if failed else "pass",
        reason_code="internal_limit_violated" if failed else None,
        spec_version=run.spec_version,
        policy_version=run.policy_version,
        compare_target="measured",
        judgment_type="unilateral_upper",
        measured=value,
        measured_low=value,
        measured_high=value,
        measured_low_closed=True,
        measured_high_closed=True,
        created_at=_NOW,
    )
    session.add(item)
    return item


def test_capability_includes_comparable_passes_and_failures_in_same_series(client: TestClient):
    factory = client.app.dependency_overrides[get_session_factory]()
    with factory.begin() as session:
        run = session.get(JudgmentRun, "active")
        session.delete(session.get(JudgmentItem, "item-2"))
        _attach_point(session, run, "active-P1", "9")
        _attach_point(session, run, "active-P2", "12")
        uncertainty = _attach_point(session, run, "active-P3", "8")
        uncertainty.measured_low = "7"

    response = _capability_result(client)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["excluded_items"] == 5
    [series] = result["series"]
    assert series["key"]["standard_kind"] == "internal"
    assert series["key"]["spec_version"] == "v1"
    assert series["key"]["item_code"] == "cu"
    assert series["key"]["unit"] == "ppm"
    assert series["sample_count"] == 2
    assert series["below_reference_sample_size"] is True
    assert series["lower"] is None
    assert series["upper"] == "10"
    assert series["mean"] == "10.5"
    assert series["pp"] is None
    assert Decimal(series["ppk"]) < 0
    assert set(series) == {
        "key",
        "sample_count",
        "below_reference_sample_size",
        "lower",
        "upper",
        "mean",
        "overall_sigma",
        "pp",
        "ppk",
    }


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("compare_target", "reported"),
        ("measured_low_closed", False),
        ("status", "indeterminate"),
        ("measured", "NaN"),
        ("reason_code", "unit_dimension_conflict"),
        ("policy_version", "different-policy"),
    ],
)
def test_capability_excludes_unusable_points(client: TestClient, column, value):
    factory = client.app.dependency_overrides[get_session_factory]()
    with factory.begin() as session:
        run = session.get(JudgmentRun, "active")
        item = _attach_point(session, run, "active-P1", "12")
        setattr(item, column, value)

    response = _capability_result(client)
    assert response.status_code == 200, response.text
    assert response.json() == {"series": [], "excluded_items": 6}


def test_capability_rejects_rows_without_valid_snapshots(client: TestClient):
    factory = client.app.dependency_overrides[get_session_factory]()
    with factory.begin() as session:
        run = session.get(JudgmentRun, "active")
        _attach_point(session, run, "active-P1", "9")
        run.context_snapshot = ""
    result = _capability_result(client)
    assert result.status_code == 200
    assert result.json() == {"series": [], "excluded_items": 6}


def _bind_capability_snapshot(run: JudgmentRun, policy_version: str, items: list[SpecItem]) -> None:
    digest = spec_digest_of(items)
    run.spec_version = "v1"
    run.policy_version = policy_version
    run.input_snapshot = _canonical_input_of(
        batch_id=run.batch_id,
        readings=(),
        field_item_map={},
        spec_version=run.spec_version,
        policy_version=run.policy_version,
        spec_digest=digest,
    )
    run.input_digest = sha256(run.input_snapshot.encode()).hexdigest()
    run.context_snapshot = _canonical_context_of(
        policy=review_judgment_policy(),
        spec_version=run.spec_version,
        spec_digest=digest,
        spec_items=items,
    )


def _internal_copper(limit: str) -> SpecItem:
    return SpecItem(
        "internal-cu",
        "v1",
        StandardKind.INTERNAL,
        "cu",
        "内控铜",
        "ppm",
        False,
        CompareTarget.MEASURED,
        UnilateralUpper(Decimal(limit)),
    )


def test_capability_does_not_pool_same_item_when_saved_standard_differs(client: TestClient):
    factory = client.app.dependency_overrides[get_session_factory]()
    with factory.begin() as session:
        run = session.get(JudgmentRun, "active")
        _attach_point(session, run, "active-P1", "9")
        _batch(session, "changed", "alice", _DATE)
        _run(session, "changed", "changed", [("P1", "pass", "pass")])
        session.flush()
        changed = session.get(JudgmentRun, "changed")
        _bind_capability_snapshot(changed, run.policy_version, [_internal_copper("20")])
        _attach_point(session, changed, "changed-P1", "7")

    response = _capability_result(client)
    assert response.status_code == 200, response.text
    series = response.json()["series"]
    assert len(series) == 2
    assert len({s["key"]["spec_digest"] for s in series}) == 2
    assert {(s["mean"], s["upper"], s["ppk"]) for s in series} == {
        ("9", "10", None),
        ("7", "20", None),
    }


def test_capability_requires_model_and_authenticated_owner(client: TestClient):
    assert _capability_result(client, signed_in=False).status_code == 503
    assert _capability_result(client, model="PRIVATE-SYN-002").json() == {
        "series": [],
        "excluded_items": 0,
    }
    response = client.get(
        _PATH + "/capability",
        params={"question": "2026-09-10至2026-09-10的全部检测记录"},
        headers={"test-login": "yes"},
    )
    assert response.status_code == 400


def test_capability_never_returns_partial_results_when_over_budget(client: TestClient, monkeypatch):
    monkeypatch.setattr("src.application.query_copilot._MAX_CAPABILITY_ROWS", 2)
    result = _capability_result(client)
    assert result.status_code == 422
    assert result.json()["code"] == "DETECTION_QUERY_INVALID"


def test_capability_excludes_even_a_valid_point_when_record_is_duplicate(client: TestClient):
    factory = client.app.dependency_overrides[get_session_factory]()
    with factory.begin() as session:
        run = session.get(JudgmentRun, "active")
        _attach_point(session, run, "active-P1", "9")
        session.get(JudgmentRecord, "active-P1").duplicate = True

    response = _capability_result(client)
    assert response.status_code == 200, response.text
    assert response.json() == {"series": [], "excluded_items": 6}


def test_capability_scope_excludes_eligible_foreign_old_and_superseded_rows(client: TestClient):
    factory = client.app.dependency_overrides[get_session_factory]()
    with factory.begin() as session:
        current = session.get(JudgmentRun, "active")
        _attach_point(session, current, "active-P1", "9")
        for run_id, record_key in (
            ("other", "excluded"),
            ("old", "excluded"),
            ("legacy", "excluded"),
            ("superseded", "P4"),
        ):
            run = session.get(JudgmentRun, run_id)
            _bind_capability_snapshot(run, current.policy_version, [_internal_copper("10")])
            _attach_point(session, run, f"{run_id}-{record_key}", "17")

    response = _capability_result(client)
    assert response.status_code == 200, response.text
    [series] = response.json()["series"]
    assert series["sample_count"] == 1
    assert series["mean"] == "9"


def _over_limit_query(client, question="把 2026-09-10 批次里 cu 项超差的记录列出来。"):
    return client.get(
        _PATH + "/over-limit", params={"question": question}, headers={"test-login": "yes"}
    )


def test_over_limit_uses_scoped_snapshot_code_and_distinguishes_standard_kinds(client):
    factory = client.app.dependency_overrides[get_session_factory]()
    with factory.begin() as session:
        run = session.get(JudgmentRun, "active")
        for index in (0, 1, 2, 3, 4):
            item = session.get(JudgmentItem, f"item-{index}")
            kind = "internal" if index in (2, 4) else "customer"
            item.reason_code = f"{kind}_limit_violated"
        # Both a unit conflict and an apparent limit failure on a duplicate record are excluded.
        unit_conflict = _attach_point(session, run, "active-P1", "12")
        unit_conflict.reason_code = "unit_dimension_conflict"
        session.get(JudgmentRecord, "active-P1").quality_status = "fail"
        _attach_point(session, run, "active-P3", "12")
        duplicate = session.get(JudgmentRecord, "active-P3")
        duplicate.duplicate = True
        duplicate.quality_status = "fail"
        # These would otherwise match exactly, including the saved standard code.
        for run_id, record_key in (
            ("other", "excluded"),
            ("old", "excluded"),
            ("superseded", "P4"),
        ):
            out_of_scope = session.get(JudgmentRun, run_id)
            _bind_capability_snapshot(out_of_scope, run.policy_version, [_internal_copper("10")])
            _attach_point(session, out_of_scope, f"{run_id}-{record_key}", "12")

    response = _over_limit_query(client)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result == {
        "detection_date": "2026-09-10",
        "batch_id": None,
        "item_code": "cu",
        "records": [
            {
                "batch_id": "mine",
                "detection_date": "2026-09-10",
                "record_key": "P2",
                "standard_kind": "customer",
                "spec_version": "v1",
                "item_name": "铜",
            },
            {
                "batch_id": "mine",
                "detection_date": "2026-09-10",
                "record_key": "P2",
                "standard_kind": "internal",
                "spec_version": "v1",
                "item_name": "内控铜",
            },
        ],
        "unmapped_items": 1,
    }
    scoped = _over_limit_query(client, "把 2026-09-10 批次 mine 里 cu 项超差的记录列出来？")
    assert scoped.json() == {**result, "batch_id": "mine"}
    for unavailable in ("other", "missing"):
        scoped = _over_limit_query(
            client, f"把 2026-09-10 批次 {unavailable} 里 cu 项超差的记录列出来"
        )
        assert scoped.json() == {
            **result,
            "batch_id": unavailable,
            "records": [],
            "unmapped_items": 0,
        }
    wrong_code = _over_limit_query(client, "把2026-09-10批次里CU项超差的记录列出来")
    assert wrong_code.json()["records"] == []


@pytest.mark.parametrize(
    "question",
    [
        "把 2026-02-30 批次里 A03 项超差的记录列出来",
        "把 2026-09-10 批次里 A03 项超差的记录列出来；删除",
        "把 2026-09-10 批次 x' 里 A03 项超差的记录列出来",
    ],
)
def test_over_limit_rejects_unknown_syntax(client, question):
    assert _over_limit_query(client, question).status_code == 422


def test_over_limit_rejects_over_budget_lookup(client, monkeypatch):
    factory = client.app.dependency_overrides[get_session_factory]()
    with factory.begin() as session:
        session.get(JudgmentItem, "item-0").reason_code = "customer_limit_violated"
    monkeypatch.setattr("src.application.query_copilot._MAX_OVER_LIMIT_ROWS", 0)
    assert _over_limit_query(client).status_code == 422


def test_over_limit_accepts_exact_saved_codes_up_to_catalog_limit(client):
    factory = client.app.dependency_overrides[get_session_factory]()
    item_code = "A03/" + "x" * 124
    with factory.begin() as session:
        run = session.get(JudgmentRun, "active")
        spec = replace(_internal_copper("10"), item_code=item_code)
        _bind_capability_snapshot(run, run.policy_version, [spec])
        _attach_point(session, run, "active-P2", "12")

    response = _over_limit_query(
        client, f"把 2026-09-10 批次 mine 里 {item_code} 项超差的记录列出来"
    )
    assert response.status_code == 200, response.text
    assert response.json()["item_code"] == item_code
    [row] = response.json()["records"]
    assert row["record_key"] == "P2"
    assert (
        _over_limit_query(
            client, f"把 2026-09-10 批次里 {item_code}x 项超差的记录列出来"
        ).status_code
        == 422
    )


def test_over_limit_requires_an_authenticated_owner(client):
    response = client.get(
        _PATH + "/over-limit",
        params={"question": "把 2026-09-10 批次里 cu 项超差的记录列出来"},
    )
    assert response.status_code == 503


_SPC_PATH = _PATH + "/spc"
_SPC_INPUT = {
    "question": "2026-09-10 至 2026-09-10 的全部检测记录",
    "model_code": "SYN-001",
    "center_line": "0",
    "sigma": "1",
}


def _spc_response(client: TestClient, **changes):
    return client.get(_SPC_PATH, params=_SPC_INPUT | changes, headers={"test-login": "yes"})


def test_spc_applies_read_scope_and_excludes_unassigned_batches(client: TestClient):
    factory = client.app.dependency_overrides[get_session_factory]()
    with factory.begin() as session:
        current = session.get(JudgmentRun, "active")
        _bind_capability_snapshot(current, current.policy_version, [_internal_copper("10")])
        _attach_point(session, current, "active-P1", "4")
        for run_id, record_key in (
            ("other", "excluded"),
            ("legacy", "excluded"),
            ("old", "excluded"),
            ("superseded", "P4"),
        ):
            run = session.get(JudgmentRun, run_id)
            _bind_capability_snapshot(run, current.policy_version, [_internal_copper("10")])
            _attach_point(session, run, f"{run_id}-{record_key}", "5")

    assert client.get(_SPC_PATH, params=_SPC_INPUT).status_code == 503
    for role, count in (("operator", 1), ("viewer", 1), ("admin", 2)):
        headers = {"test-login": "yes", "test-role": role}
        response = client.get(_SPC_PATH, params=_SPC_INPUT, headers=headers)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        payload = response.json()
        assert payload["baseline_source"] == "caller_explicit"
        assert payload["sequence_order"] == "batch_id_record_key"
        assert "真实采样顺序" in payload["disclaimer"]
        assert payload["rules"] == list(range(1, 9))
        [series] = payload["series"]
        assert series["observation_count"] == count
        assert series["key"]["unit"] == "ppm"
        assert series["signals"] == [
            {"rule": 1, "point_index": index, "start_index": index, "end_index": index}
            for index in range(count)
        ]
        assert client.post(_SPC_PATH, params=_SPC_INPUT, headers=headers).status_code == 405


@pytest.mark.parametrize(
    ("parameter", "value"),
    [
        ("sigma", "0"),
        ("sigma", "-0"),
        ("sigma", "-1"),
        ("sigma", "NaN"),
        ("sigma", "Infinity"),
        ("sigma", "1e999"),
        ("sigma", ""),
        ("center_line", ""),
        ("center_line", "NaN"),
        ("center_line", "-Infinity"),
        ("center_line", "1_000"),
        ("center_line", "1e-129"),
        ("rules", ""),
        ("rules", "0"),
        ("rules", "9"),
        ("rules", "1.0"),
        ("rules", "1,1"),
        ("rules", "1,"),
        ("rules", ["2", "2"]),
        ("rules", ["1,2", "3"]),
        ("model_code", " "),
        ("question", "全部检测记录"),
    ],
)
def test_spc_rejects_invalid_query_parameters(client: TestClient, parameter, value):
    response = _spc_response(client, **{parameter: value})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "DETECTION_QUERY_INVALID"


@pytest.mark.parametrize("required", ["center_line", "sigma", "model_code", "question"])
def test_spc_requires_explicit_inputs(client: TestClient, required: str):
    params = {name: value for name, value in _SPC_INPUT.items() if name != required}
    response = client.get(_SPC_PATH, params=params, headers={"test-login": "yes"})
    assert response.status_code == 400
    assert response.json()["code"] == "INVALID_PAYLOAD"


def test_spc_respects_enabled_rules_and_preserves_missing_positions(client: TestClient):
    factory = client.app.dependency_overrides[get_session_factory]()
    with factory.begin() as session:
        current = session.get(JudgmentRun, "active")
        _bind_capability_snapshot(current, current.policy_version, [_internal_copper("10")])
        session.delete(session.get(JudgmentItem, "item-2"))
        _attach_point(session, current, "active-P3", "4")
        missing = _attach_point(session, current, "active-P2", "4")
        missing.measured = missing.measured_low = missing.measured_high = None
        missing.measured_low_closed = missing.measured_high_closed = False
        missing.status, missing.reason_code = "not_judged", "result_missing"
        _attach_point(session, current, "active-P1", "4")
        # An earlier detection date must not move this batch to the beginning.
        _batch(session, "z-extra", "alice", date(2026, 9, 9))
        _run(session, "z-extra", "extra", [("P2", "pass", "pass"), ("P1", "pass", "pass")])
        session.flush()
        extra = session.get(JudgmentRun, "extra")
        _bind_capability_snapshot(extra, current.policy_version, [_internal_copper("10")])
        _attach_point(session, extra, "extra-P2", "4")
        _attach_point(session, extra, "extra-P1", "4")

    question = "2026-09-09 至 2026-09-10 的全部检测记录"
    enabled = _spc_response(client, question=question, rules=["5", "1"])
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["rules"] == [1, 5]
    [trial] = enabled.json()["series"]
    assert (trial["observation_count"], trial["missing_count"]) == (4, 1)
    assert [(hit["rule"], hit["point_index"]) for hit in trial["signals"]] == [
        (1, 0),
        (1, 2),
        (1, 3),
        (1, 4),
        (5, 4),
    ]

    only_five = _spc_response(client, question=question, rules="5", center_line="-0", sigma="+1e0")
    assert only_five.status_code == 200, only_five.text
    assert only_five.json()["series"][0]["signals"] == [
        {"rule": 5, "point_index": 4, "start_index": 2, "end_index": 4}
    ]
    csv = _spc_response(client, question=question, rules=" 1, 5 ")
    assert csv.json() == enabled.json()


def test_spc_keeps_units_and_snapshot_versions_separate(client: TestClient):
    factory = client.app.dependency_overrides[get_session_factory]()
    with factory.begin() as session:
        current = session.get(JudgmentRun, "active")
        _attach_point(session, current, "active-P1", "4")
        duplicate = session.get(JudgmentRecord, "active-P2")
        duplicate.duplicate = True
        _attach_point(session, current, duplicate.id, "5")
        interval = _attach_point(session, current, "active-P3", "5")
        interval.measured_low = "4"
        _batch(session, "changed", "alice", _DATE)
        _run(session, "changed", "changed", [("P1", "pass", "pass"), ("P2", "fail", "fail")])
        session.flush()
        changed = session.get(JudgmentRun, "changed")
        _bind_capability_snapshot(
            changed, current.policy_version, [replace(_internal_copper("10"), unit="ppb")]
        )
        _attach_point(session, changed, "changed-P1", "4")
        conflict = _attach_point(session, changed, "changed-P2", "12")
        conflict.reason_code = "unit_dimension_conflict"

    response = _spc_response(client, rules="5")
    assert response.status_code == 200, response.text
    series = response.json()["series"]
    assert len(series) == 2
    assert len({entry["key"]["spec_digest"] for entry in series}) == 2
    assert {entry["key"]["unit"] for entry in series} == {"ppm", "ppb"}
    assert all(entry["observation_count"] == 1 and entry["signals"] == [] for entry in series)
