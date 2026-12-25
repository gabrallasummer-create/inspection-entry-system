"""Same-transaction audit plan binding; no live I/O or send permission."""

import json
import sqlite3
from dataclasses import FrozenInstanceError

import pytest
from conftest import authenticated_client

from src.application.review_service import REVIEW_SHEETS, ReviewError
from src.application.review_wps_binding import validate_current_plan
from src.infrastructure.db.review_tables import HumanWpsPlan
from tests.contract.test_review_wps_plan import body
from tests.contract.test_review_wps_preview import BASE, FIELD, confirm, preview, seed


def _bind(factory, view, plan, receipt, **changes):
    return validate_current_plan(
        factory,
        batch_id="review",
        actor="fixture-user",
        expected_revision=view["revision"],
        expected_digest=view["digest"],
        expected_plan_id=receipt["plan_id"],
        expected_plan_digest=plan["plan_digest"],
        field_columns=plan["field_columns"],
        **changes,
    )


def _saved(client, view, mapping=None, previous=None):
    plan = preview(client, view, mapping).json()
    response = client.post(
        BASE + "/wps-plans", json=body(view, plan, expected_previous_plan_id=previous)
    )
    assert response.status_code == 200, response.text
    return plan, response.json()


@pytest.mark.parametrize("sheet", REVIEW_SHEETS)
def test_current_audit_recomputed_without_sending(app_settings, demo_factory, tmp_path, sheet):
    seed(demo_factory, tmp_path / "storage", sheet)
    with authenticated_client(app_settings) as client:
        view = confirm(client, sheet)
        plan, receipt = _saved(client, view)
        bound = _bind(demo_factory, view, plan, receipt)
        assert json.loads(bound.plan_json) == plan
        assert not bound.execution_eligible and not bound.quality_release
        assert {c["column"]: c["value"] for c in plan["cells"]}["N"] == "9.5"
        assert client.get(BASE).json() == view
        with pytest.raises(FrozenInstanceError):
            bound.plan_id = 100


def test_nonowner_is_refused(app_settings, demo_factory, tmp_path):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        plan, receipt = _saved(client, view)
        with pytest.raises(ReviewError) as error:
            validate_current_plan(
                demo_factory,
                batch_id="review",
                actor="another-user",
                expected_revision=view["revision"],
                expected_digest=view["digest"],
                expected_plan_id=receipt["plan_id"],
                expected_plan_digest=plan["plan_digest"],
                field_columns=plan["field_columns"],
            )
        assert error.value.code == "BATCH_NOT_FOUND"


def test_a_to_b_to_a_requires_latest_plan_id(app_settings, demo_factory, tmp_path):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0], {"unit": "%"})
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        a, first = _saved(client, view, {FIELD: "Q"})
        _, second = _saved(client, view, {FIELD: "R"}, first["plan_id"])
        again, third = _saved(client, view, {FIELD: "Q"}, second["plan_id"])
        assert a["plan_digest"] == again["plan_digest"]
        with pytest.raises(ReviewError, match="WPS_PLAN_CHANGED"):
            _bind(demo_factory, view, a, first)
        assert _bind(demo_factory, view, again, third).plan_id == third["plan_id"]


@pytest.mark.parametrize("tamper", ["payload", "plan_digest", "review_digest", "actor"])
def test_tampered_audit_is_not_trusted(app_settings, demo_factory, tmp_path, tamper):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        plan, receipt = _saved(client, view)
    with demo_factory.begin() as session:
        row = session.get(HumanWpsPlan, receipt["plan_id"])
        if tamper == "payload":
            value = json.loads(row.payload)
            value["cells"][0]["value"] = "forged"
            row.payload = json.dumps(
                value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
        else:
            setattr(row, tamper, "0" * 64 if tamper != "actor" else "other")
    with pytest.raises(ReviewError, match="WPS_PLAN_BINDING_MISMATCH"):
        _bind(demo_factory, view, plan, receipt)


def test_changed_revision_and_mapping_are_refused(app_settings, demo_factory, tmp_path):
    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        plan, receipt = _saved(client, view)
        with pytest.raises(ReviewError, match="WPS_PLAN_BINDING_MISMATCH"):
            _bind(demo_factory, view, {**plan, "field_columns": {}}, receipt)
        response = client.post(
            BASE + "/fields/" + FIELD,
            json={"expected_revision": view["revision"], "value": "11", "unit": "m²/g"},
        )
        assert response.status_code == 200
        with pytest.raises(ReviewError, match="REVIEW_DIGEST_CHANGED"):
            _bind(demo_factory, view, plan, receipt)


@pytest.mark.parametrize("missing", [True, False])
def test_omitted_measurement_and_zero_derived_value(app_settings, demo_factory, tmp_path, missing):
    seed(
        demo_factory,
        tmp_path / "storage",
        REVIEW_SHEETS[0],
        {
            "normalized_value": None if missing else "0",
            "value_qualifier": "none",
            "needs_review": missing,
            "raw_text": "" if missing else "0",
            "review_reasons": '["unparseable_numeric"]' if missing else "[]",
        },
    )
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        plan, receipt = _saved(client, view)
        bound = _bind(demo_factory, view, plan, receipt)
        cells = {c["column"]: c["value"] for c in json.loads(bound.plan_json)["cells"]}
        if missing:
            assert "M" not in cells and "N" not in cells
        else:
            assert cells["M"] == "0" and cells["N"] == "-0.5"


def test_sqlite_blocks_review_and_master_writes_while_binding(
    app_settings, demo_factory, demo_db_path, tmp_path, monkeypatch
):
    from src.application.review_wps_preview import ReviewWpsPreviewService

    seed(demo_factory, tmp_path / "storage", REVIEW_SHEETS[0])
    with authenticated_client(app_settings) as client:
        view = confirm(client)
        plan, receipt = _saved(client, view)
    original = ReviewWpsPreviewService.from_snapshot
    attempted = []

    def concurrent_writes(**kwargs):
        for sql in (
            "UPDATE human_review SET revision=revision+1 WHERE batch_id='review'",
            "UPDATE model_master SET name='changed' WHERE id='explicit-model'",
            "UPDATE human_wps_plan SET payload='{}' WHERE batch_id='review'",
        ):
            with sqlite3.connect(demo_db_path, timeout=0.01) as competing:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    competing.execute(sql)
                attempted.append(sql)
        return original(**kwargs)

    monkeypatch.setattr(ReviewWpsPreviewService, "from_snapshot", staticmethod(concurrent_writes))
    assert _bind(demo_factory, view, plan, receipt).plan_id == receipt["plan_id"]
    assert len(attempted) == 3


def test_non_sqlite_database_refused_before_read_or_write():
    class Dialect:
        name = "postgresql"

    class Connection:
        dialect = Dialect()

        def exec_driver_sql(self, *_args):
            pytest.fail("unsupported database must not execute SQL")

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def connection(self):
            return Connection()

    with pytest.raises(ReviewError, match="WPS_PLAN_BINDING_DATABASE_UNSUPPORTED"):
        validate_current_plan(
            lambda: FakeSession(),
            batch_id="review",
            actor="owner",
            expected_revision=1,
            expected_digest="0" * 64,
            expected_plan_id=1,
            expected_plan_digest="1" * 64,
            field_columns={"field": "M"},
        )


def test_invalid_plan_identity_fails_before_opening_session():
    def forbidden_session():
        pytest.fail("invalid request must not open a session")

    with pytest.raises(ReviewError, match="INVALID_WPS_PLAN_BINDING"):
        validate_current_plan(
            forbidden_session,
            batch_id="review",
            actor="owner",
            expected_revision=0,
            expected_digest="0" * 64,
            expected_plan_id=True,
            expected_plan_digest="1" * 64,
            field_columns={"field": "M"},
        )
