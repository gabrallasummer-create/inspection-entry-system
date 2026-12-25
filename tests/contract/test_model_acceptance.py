"""Offline routing metrics against a synthetic SQLite catalog and explicit labels."""

import hashlib
import json
from datetime import date, datetime

import pytest
from sqlalchemy import URL, create_engine
from sqlalchemy.orm import Session

from scripts.model_acceptance import run
from src.domain.model.types import RecognitionPolicy
from src.infrastructure.db.base import Base
from src.infrastructure.db.model_tables import ModelMaster

POLICY = RecognitionPolicy(0.90, 0.60, 0.05)


@pytest.fixture
def corpus(tmp_path):
    # A URI-sensitive filename must resolve to the actual read-only SQLite snapshot.
    database = tmp_path / "model # acceptance?.db"
    engine = create_engine(URL.create("sqlite", database=str(database)))
    Base.metadata.create_all(engine)
    now = datetime(2025, 1, 1)
    with Session(engine) as session:
        session.add(
            ModelMaster(
                id="synthetic-a",
                model_code="DEMO-A-500",
                name="Synthetic A",
                category="cell",
                status="enabled",
                effective_from=date(2025, 1, 1),
                effective_to=None,
                source="test",
                created_by="test",
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()
    engine.dispose()
    path = tmp_path / "cases.json"
    base = {"detection_date": "2026-01-01", "expected_model_code": "DEMO-A-500"}
    cases = [
        {**base, "id": "case-a", "text": "DEMO-A-500"},
        {**base, "id": "case-b", "text": "qqqqqqqqqqqq", "expected_model_code": None},
        # An out-of-catalog sample may contain OCR text identical to a known code.
        {**base, "id": "case-c", "text": "DEMO-A-500", "expected_model_code": None},
    ]
    return database, path, cases


def test_report_keeps_top1_and_outside_catalog_errors_separate(corpus):
    database, path, cases = corpus
    path.write_text(json.dumps(cases))
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    result = run(database, path, POLICY)
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    assert result["case_count"] == 3 and result["distinct_text_date_inputs"] == 2
    assert result["known_top1"] == 1
    assert result["counts"] == {
        "known": 1,
        "known_correct": 1,
        "known_correct_auto": 1,
        "known_unselected": 0,
        "known_wrong_selected": 0,
        "outside_catalog": 2,
        "outside_catalog_selected": 1,
        "outside_catalog_auto": 1,
    }
    assert result["routing_states"] == {"auto": 2, "pending_model": 1}


@pytest.mark.parametrize(
    ("problem", "expected"),
    [
        ("duplicate", "duplicate case id"),
        ("wrong_date", "invalid detection date"),
        ("not_effective", "not uniquely effective"),
    ],
)
def test_invalid_labels_cannot_yield_metrics(corpus, problem, expected):
    database, path, cases = corpus
    if problem == "duplicate":
        cases[1]["id"] = cases[0]["id"]
    elif problem == "wrong_date":
        cases[0]["detection_date"] = "20260101"
    else:
        cases[0]["detection_date"] = "2024-12-31"
    path.write_text(json.dumps(cases))
    with pytest.raises(ValueError, match=expected):
        run(database, path, POLICY)


def test_duplicate_json_keys_are_rejected(corpus):
    database, path, _ = corpus
    path.write_text('[{"id":"a","id":"b"}]')
    with pytest.raises(ValueError, match="duplicate object key"):
        run(database, path, POLICY)


def test_deeply_nested_input_returns_readable_validation_error(corpus):
    database, path, _ = corpus
    path.write_text("[" * 2000 + "]" * 2000)
    with pytest.raises(ValueError, match="invalid JSON case file"):
        run(database, path, POLICY)
