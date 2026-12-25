"""Exercise the one-write limit and readback against the WPS wire contract."""

import json

import httpx2
import pytest

from src.adapters.wps import local_append_probe as probe
from src.adapters.wps.local_setup_protocol import SetupFailure
from src.adapters.wps.readonly_worksheets import SheetMetadata, VerifiedTarget


@pytest.mark.parametrize("delivered", [True, False])
def test_append_transport_timeout_never_sends_twice(tmp_path, monkeypatch, delivered):
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)
    target = VerifiedTarget(probe.FILE_ID, "fixture")
    before = (SheetMetadata(probe.SHEET_NAME, probe.SHEET_ID, 100, 20, (0, 19, 0, 19)),)
    after = (SheetMetadata(probe.SHEET_NAME, probe.SHEET_ID, 100, 20, (0, 20, 0, 19)),)
    marker_path = tmp_path / "attempt"
    calls = 0

    def refreshed(*_args):
        return after if delivered and calls else before

    monkeypatch.setattr(probe, "read_metadata", refreshed)

    def transport(request):
        nonlocal calls
        assert request.url.host == "openapi.wps.cn"
        if request.method == "POST":
            assert request.url.path == probe.PATH + "/rows"
            assert marker_path.read_text().strip() == probe.MARKER
            assert request.headers["authorization"] == "Bearer fixture"
            assert json.loads(request.content) == {
                "range_data": [
                    {"col": 2, "op_type": "cell_operation_type_formula", "formula": probe.MARKER},
                    {"col": 3, "op_type": "cell_operation_type_formula", "formula": probe.MARKER},
                    {"col": 12, "op_type": "cell_operation_type_formula", "formula": "10"},
                ]
            }
            calls += 1
            raise httpx2.ReadTimeout("fixture", request=request)
        assert request.url.path == probe.PATH + "/range_data"
        params = request.url.params
        values = probe.VALUES if calls and delivered and int(params["row_to"]) == 20 else {}
        cells = [
            {
                "row_from": 20,
                "row_to": 20,
                "col_from": col,
                "col_to": col,
                "original_cell_value": value,
                "is_cell_pic": False,
            }
            for col, value in values.items()
            if int(params["col_from"]) <= col <= int(params["col_to"])
        ]
        return httpx2.Response(200, json={"code": 0, "data": {"range_data": cells}})

    with httpx2.Client(transport=httpx2.MockTransport(transport)) as client:
        if delivered:
            assert probe.probe_append(client, target, "fixture", before, marker_path) == (
                21,
                "blank",
            )
            assert probe.probe_append(client, target, "fixture", after, marker_path) == (
                21,
                "blank",
            )
        else:
            for _ in range(2):
                with pytest.raises(SetupFailure):
                    probe.probe_append(client, target, "fixture", before, marker_path)
    assert calls == 1


@pytest.mark.parametrize("ledger", [False, True])
def test_existing_marker_requires_ledger_and_unmerged_readback(tmp_path, monkeypatch, ledger):
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)
    target = VerifiedTarget(probe.FILE_ID, "fixture")
    sheets = (SheetMetadata(probe.SHEET_NAME, probe.SHEET_ID, 100, 20, (0, 19, 0, 19)),)
    attempt_path = tmp_path / "attempt"
    if ledger:
        attempt_path.write_text(probe.MARKER + "\n")

    def transport(request):
        assert request.method == "GET"
        final = request.url.params["col_to"] == "13"
        cells = [
            {
                "row_from": 19,
                "row_to": 19,
                "col_from": col,
                "col_to": col + 1 if ledger and final and col == 12 else col,
                "original_cell_value": value,
                "is_cell_pic": False,
            }
            for col, value in probe.VALUES.items()
            if final or col == 2
        ]
        return httpx2.Response(200, json={"code": 0, "data": {"range_data": cells}})

    with (
        httpx2.Client(transport=httpx2.MockTransport(transport)) as client,
        pytest.raises(SetupFailure),
    ):
        probe.probe_append(client, target, "fixture", sheets, attempt_path)


@pytest.mark.parametrize(
    ("existing", "displayed", "outcome"),
    [
        ("", "", "accepted"),
        ("", "", "timeout_applied"),
        ("", "", "timeout_not_applied"),
        ("7.5", "7.5", "occupied"),
        ("", "7.5", "occupied"),
    ],
)
def test_formula_probe_only_updates_blank_n622(tmp_path, monkeypatch, existing, displayed, outcome):
    import json

    monkeypatch.setattr(probe.time, "sleep", lambda _: None)
    row = 621
    target = VerifiedTarget(probe.FILE_ID, "fixture")
    sheets = (SheetMetadata(probe.SHEET_NAME, probe.SHEET_ID, 900, 20, (0, row, 0, 19)),)
    ledger = tmp_path / "attempt"
    ledger.write_text(probe.MARKER + "\n")
    posts = []

    def transport(request):
        if request.method == "POST":
            assert request.url.path == probe.PATH + "/range_data/batch_update"
            posts.append(json.loads(request.content))
            if outcome.startswith("timeout"):
                raise httpx2.ReadTimeout("fixture", request=request)
            return httpx2.Response(200, json={"code": 0})
        params = request.url.params
        values = {**probe.VALUES, 13: existing}
        applied = bool(posts) and outcome != "timeout_not_applied"
        if applied:
            values = {13: probe.REPORT_FORMULA}
        cells = [
            {
                "row_from": row,
                "row_to": row,
                "col_from": col,
                "col_to": col,
                "original_cell_value": value,
                "cell_text": "9.50" if applied else displayed if col == 13 else value,
                "is_cell_pic": False,
            }
            for col, value in values.items()
            if int(params["row_from"]) <= row <= int(params["row_to"])
            and int(params["col_from"]) <= col <= int(params["col_to"])
        ]
        return httpx2.Response(200, json={"code": 0, "data": {"range_data": cells}})

    with httpx2.Client(transport=httpx2.MockTransport(transport)) as client:
        if existing or displayed:
            with pytest.raises(SetupFailure):
                probe.probe_report_formula(client, target, "fixture", sheets, ledger)
            assert posts == []
        else:
            if outcome == "timeout_not_applied":
                with pytest.raises(SetupFailure):
                    probe.probe_report_formula(client, target, "fixture", sheets, ledger)
            else:
                assert probe.probe_report_formula(client, target, "fixture", sheets, ledger) is (
                    outcome == "accepted"
                )
            assert posts == [
                {
                    "range_data": [
                        {
                            "op_type": "cell_operation_type_formula",
                            "row_from": row,
                            "row_to": row,
                            "col_from": 13,
                            "col_to": 13,
                            "formula": "=M622-0.5",
                        }
                    ]
                }
            ]


def test_append_blocks_when_only_batch_column_has_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)
    target = VerifiedTarget(probe.FILE_ID, "fixture")
    sheets = (SheetMetadata(probe.SHEET_NAME, probe.SHEET_ID, 100, 20, (0, 19, 0, 19)),)
    marker_path = tmp_path / "attempt"
    methods = []

    def transport(request):
        methods.append(request.method)
        assert request.url.params["col_from"] == "2"
        assert request.url.params["col_to"] == "3"
        return httpx2.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "range_data": [
                        {
                            "row_from": 19,
                            "row_to": 19,
                            "col_from": 3,
                            "col_to": 3,
                            "original_cell_value": probe.MARKER,
                            "is_cell_pic": False,
                        }
                    ]
                },
            },
        )

    with (
        httpx2.Client(transport=httpx2.MockTransport(transport)) as client,
        pytest.raises(SetupFailure),
    ):
        probe.probe_append(client, target, "fixture", sheets, marker_path)

    assert methods == ["GET"]
    assert not marker_path.exists()
