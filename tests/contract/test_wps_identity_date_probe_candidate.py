"""Mock-only contracts: fixed hypotheses and conservative readback classification."""

from copy import deepcopy
from dataclasses import FrozenInstanceError

import httpx2
import pytest

from src.adapters.wps.identity_date_probe_candidate import (
    MARKER,
    NextAction,
    Observation,
    candidate,
    candidate_body,
    classify_readback,
)


def _cell(row, col, raw, displayed):
    return {
        "row_from": row,
        "row_to": row,
        "col_from": col,
        "col_to": col,
        "is_cell_pic": False,
        "original_cell_value": raw,
        "cell_text": displayed,
    }


def _response():
    return {
        "code": 0,
        "data": {
            "range_data": [
                _cell(70, 0, "2026-01-13", "2026-01-13"),
                _cell(70, 2, "000123", "000123"),
                _cell(70, 3, MARKER, MARKER),
            ]
        },
    }


def test_fixed_candidate_is_not_a_business_encoder_or_send_permission():
    proposal = candidate()
    assert not proposal.ready_to_send and not proposal.real_roundtrip_verified
    assert candidate_body() == {
        "range_data": [
            {"col": 0, "op_type": "cell_operation_type_formula", "formula": "2026-01-13"},
            {"col": 2, "op_type": "cell_operation_type_formula", "formula": '="000123"'},
            {"col": 3, "op_type": "cell_operation_type_formula", "formula": MARKER},
        ]
    }
    with pytest.raises(FrozenInstanceError):
        proposal.marker = "business"
    with pytest.raises(TypeError):
        candidate("=INJECT")
    assert candidate().marker == MARKER


def test_mock_roundtrip_matches_only_observed_fixed_values():
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            assert request.read()  # The fake server does not imply real write acceptance.
            return httpx2.Response(200, json={"code": 0, "data": {}})
        return httpx2.Response(200, json=_response())

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        client.post("https://mock.invalid/rows", json=candidate_body())
        readback = client.get("https://mock.invalid/range_data").json()
    result = classify_readback(scan_complete=True, marker_rows=(70,), response=readback)
    assert result.observation is Observation.EXACT_VALUES_ONLY
    assert result.next_action is NextAction.READ_ONLY_RECONCILE_OR_STOP
    assert not result.production_authorized
    assert requests == [("POST", "/rows"), ("GET", "/range_data")]


@pytest.mark.parametrize(
    "changed", ["raw_date", "shown_date", "raw_number", "shown_number", "marker"]
)
def test_any_original_or_display_difference_is_not_exact(changed):
    data = _response()
    cells = data["data"]["range_data"]
    index, key, val = {
        "raw_date": (0, "original_cell_value", "01/13/2026"),
        "shown_date": (0, "cell_text", "2026/1/13"),
        "raw_number": (1, "original_cell_value", '="000123"'),
        "shown_number": (1, "cell_text", "123"),
        "marker": (2, "cell_text", "different"),
    }[changed]
    cells[index][key] = val
    result = classify_readback(scan_complete=True, marker_rows=(70,), response=data)
    assert result.observation is Observation.NOT_EXACT
    assert not result.production_authorized


@pytest.mark.parametrize(
    "case",
    [
        "missing_raw",
        "missing_display",
        "duplicate",
        "wrong_row",
        "picture",
        "bad_code",
        "bool_row",
        "missing_cell",
    ],
)
def test_malformed_or_missing_evidence_is_incomplete(case):
    data = deepcopy(_response())
    cells = data["data"]["range_data"]
    if case == "missing_raw":
        del cells[1]["original_cell_value"]
    elif case == "missing_display":
        del cells[1]["cell_text"]
    elif case == "duplicate":
        cells.append(deepcopy(cells[1]))
    elif case == "wrong_row":
        cells[1]["row_from"] = 71
    elif case == "picture":
        cells[1]["is_cell_pic"] = True
    elif case == "bad_code":
        data["code"] = True
    elif case == "bool_row":
        cells[1]["row_from"] = True
    else:
        cells.pop()
    assert (
        classify_readback(scan_complete=True, marker_rows=(70,), response=data).observation
        is Observation.INCOMPLETE
    )


@pytest.mark.parametrize(
    "complete,rows,expected",
    [
        (False, (70,), Observation.INCOMPLETE),
        (1, (70,), Observation.INCOMPLETE),
        (True, (), Observation.MARKER_NOT_UNIQUE),
        (True, (70, 71), Observation.MARKER_NOT_UNIQUE),
        (True, (True,), Observation.INCOMPLETE),
        (True, (-1,), Observation.INCOMPLETE),
    ],
)
def test_complete_unique_marker_is_required(complete, rows, expected):
    result = classify_readback(scan_complete=complete, marker_rows=rows, response=_response())
    assert result.observation is expected
    assert result.next_action is NextAction.READ_ONLY_RECONCILE_OR_STOP
    assert not result.production_authorized


def test_unknown_send_result_requires_read_only_reconciliation_without_retry():
    calls = []

    def handler(request):
        calls.append(request.method)
        raise httpx2.ReadTimeout("possibly delivered", request=request)

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        with pytest.raises(httpx2.ReadTimeout):
            client.post("https://mock.invalid/rows", json=candidate_body())
        result = classify_readback(scan_complete=False, marker_rows=(), response=None)
    assert calls == ["POST"]
    assert result.observation is Observation.INCOMPLETE
    assert result.next_action is NextAction.READ_ONLY_RECONCILE_OR_STOP
