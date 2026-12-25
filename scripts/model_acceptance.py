"""Measure model routing on explicitly labeled local text cases."""

from __future__ import annotations

import argparse
import json
import math
import os
import stat
from collections import Counter
from datetime import date
from pathlib import Path

from sqlalchemy import URL, create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.application.model_recognition_service import ModelRecognitionService, load_catalog
from src.domain.model.catalog import select_effective
from src.domain.model.types import RecognitionPolicy, ResolutionState

_MAX_CASES_BYTES = 4_000_000
_MAX_CASES = 10_000


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate object key in case file")
        result[key] = value
    return result


def _read_cases(path: Path) -> object:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("cases must be a regular file")
        raw = stream.read(_MAX_CASES_BYTES + 1)
    if len(raw) > _MAX_CASES_BYTES:
        raise ValueError("case file exceeds size limit")
    try:
        return json.loads(raw, object_pairs_hook=_unique_object)
    except (json.JSONDecodeError, UnicodeError, RecursionError):
        raise ValueError("invalid JSON case file") from None


def measure(service: ModelRecognitionService, cases: object) -> dict[str, object]:
    if not isinstance(cases, list) or not 1 <= len(cases) <= _MAX_CASES:
        raise ValueError("case count must be between 1 and 10000")
    if not service.catalog.entries:
        raise ValueError("model catalog is empty")
    ids: set[str] = set()
    distinct_inputs: set[tuple[str, date]] = set()
    counts: Counter[str] = Counter()
    states: Counter[str] = Counter()
    for index, item in enumerate(cases, start=1):
        if not isinstance(item, dict) or set(item) != {
            "id",
            "text",
            "detection_date",
            "expected_model_code",
        }:
            raise ValueError(f"case {index}: invalid fields")
        case_id, text = item["id"], item["text"]
        if not isinstance(case_id, str) or not case_id.strip() or len(case_id) > 128:
            raise ValueError(f"case {index}: invalid case id")
        if case_id in ids:
            raise ValueError(f"case {index}: duplicate case id")
        ids.add(case_id)
        if not isinstance(text, str) or not text.strip() or len(text) > 4096:
            raise ValueError(f"case {index}: invalid input text")
        raw_date = item["detection_date"]
        try:
            day = date.fromisoformat(raw_date)
            if day.isoformat() != raw_date:
                raise ValueError
        except (ValueError, TypeError):
            raise ValueError(f"case {index}: invalid detection date") from None
        distinct_inputs.add((text, day))
        expected = item["expected_model_code"]
        if expected is not None:
            if not isinstance(expected, str) or not expected.strip() or len(expected) > 128:
                raise ValueError(f"case {index}: invalid expected model")
            entries = select_effective(service.catalog, expected, day)
            if len(entries) != 1:
                raise ValueError(f"case {index}: expected model is not uniquely effective")
            expected_id = entries[0].model_id
        else:
            expected_id = None

        result = service.resolve(text, day)
        states[result.state.value] += 1
        selected = result.selected_model_id
        if expected_id is None:
            counts["outside_catalog"] += 1
            if selected is not None:
                counts["outside_catalog_selected"] += 1
            if result.state is ResolutionState.AUTO:
                counts["outside_catalog_auto"] += 1
        else:
            counts["known"] += 1
            if selected == expected_id:
                counts["known_correct"] += 1
                if result.state is ResolutionState.AUTO:
                    counts["known_correct_auto"] += 1
            elif selected is None:
                counts["known_unselected"] += 1
            else:
                counts["known_wrong_selected"] += 1
    return {
        "case_count": len(cases),
        "distinct_text_date_inputs": len(distinct_inputs),
        "known_top1": counts["known_correct"] / counts["known"] if counts["known"] else None,
        "counts": {
            name: counts[name]
            for name in (
                "known",
                "known_correct",
                "known_correct_auto",
                "known_unselected",
                "known_wrong_selected",
                "outside_catalog",
                "outside_catalog_selected",
                "outside_catalog_auto",
            )
        },
        "routing_states": dict(sorted(states.items())),
        "policy": {
            "auto_accept": service.policy.auto_accept,
            "review": service.policy.review,
            "ambiguity_margin": service.policy.ambiguity_margin,
        },
    }


def run(catalog_path: Path, cases_path: Path, policy: RecognitionPolicy) -> dict[str, object]:
    scores = (policy.auto_accept, policy.review, policy.ambiguity_margin)
    if (
        not all(math.isfinite(n) and 0 <= n <= 1 for n in scores)
        or policy.review >= policy.auto_accept
    ):
        raise ValueError("invalid recognition thresholds")
    cases = _read_cases(cases_path)
    catalog_file = catalog_path.resolve(strict=True)
    if not catalog_file.is_file():
        raise ValueError("catalog snapshot must be a regular file")
    catalog_uri = catalog_file.as_uri()
    engine = create_engine(
        URL.create("sqlite", database=catalog_uri, query={"mode": "ro", "uri": "true"})
    )
    try:
        with Session(engine) as session:
            session.connection().exec_driver_sql("BEGIN")
            catalog = load_catalog(session)
    finally:
        engine.dispose()
    return measure(ModelRecognitionService(policy=policy, catalog=catalog), cases)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "catalog", type=Path, help="local snapshot of the model catalog SQLite database"
    )
    parser.add_argument("cases", type=Path, help="JSON array of labeled text cases")
    parser.add_argument("--auto-accept", type=float, default=0.90)
    parser.add_argument("--review", type=float, default=0.60)
    parser.add_argument("--ambiguity-margin", type=float, default=0.05)
    args = parser.parse_args()
    policy = RecognitionPolicy(args.auto_accept, args.review, args.ambiguity_margin)
    try:
        result = run(args.catalog, args.cases, policy)
    except SQLAlchemyError:
        parser.exit(2, "model acceptance failed: unable to read catalog snapshot\n")
    except (ValueError, OSError) as exc:
        parser.exit(2, f"model acceptance failed: {exc}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
