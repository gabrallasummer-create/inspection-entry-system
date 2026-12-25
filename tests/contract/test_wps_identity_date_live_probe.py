"""Fixed WPS read-only wire contract, using MockTransport exclusively."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx2
import pytest

from src.adapters.wps import identity_date_live_probe as probe
from src.adapters.wps.identity_date_probe_candidate import (
    MARKER,
    PACKAGE_TEXT,
    PRODUCTION_DATE,
    Observation,
)
from src.adapters.wps.identity_date_probe_ledger import ATTEMPT_NAME, prepare_attempt
from src.adapters.wps.local_setup_protocol import SetupFailure
from src.adapters.wps.readonly_worksheets import SheetMetadata, VerifiedTarget


@pytest.fixture
def environment(monkeypatch):
    monkeypatch.setattr(probe.time, "sleep", lambda _: None)
    sheets = (SheetMetadata(probe.SHEET_NAME, "102", 100, 30, (0, 20, 0, 29)),)
    monkeypatch.setattr(probe, "read_metadata", lambda *args: sheets)
    return sheets


def cell(row, col, raw, display=None):
    return {
        "row_from": row,
        "row_to": row,
        "col_from": col,
        "col_to": col,
        "original_cell_value": raw,
        "cell_text": raw if display is None else display,
        "is_cell_pic": False,
    }


def response(req, rows, package_raw=PACKAGE_TEXT):
    assert req.method == "GET"  # Every unexpected POST fails, including in concurrent runs.
    assert req.url.host == "openapi.wps.cn"
    assert req.headers["authorization"] == "Bearer fixture"
    p = req.url.params
    if p["col_from"] == "3":
        entries = [cell(r, 3, MARKER) for r in rows if int(p["row_from"]) <= r <= int(p["row_to"])]
    else:
        entries = [
            cell(rows[0], 0, PRODUCTION_DATE),
            cell(rows[0], 2, package_raw, PACKAGE_TEXT),
            cell(rows[0], 3, MARKER),
        ]
    return httpx2.Response(200, json={"code": 0, "data": {"range_data": entries}})


@pytest.mark.parametrize(
    "rows, expected",
    [
        ([], Observation.MARKER_NOT_UNIQUE),
        ([30, 31], Observation.MARKER_NOT_UNIQUE),
        ([30], Observation.EXACT_VALUES_ONLY),
    ],
)
def test_read_only_results_do_not_send(environment, rows, expected):
    with httpx2.Client(transport=httpx2.MockTransport(lambda req: response(req, rows))) as client:
        result = probe.probe_identity_date(
            client, VerifiedTarget(probe.FILE_ID, "fixture"), "fixture", environment
        )
    assert result.observation is expected
    assert not result.request_attempted and not result.production_authorized


def test_distinct_local_ledgers_concurrent_invocations_never_send(tmp_path, environment):
    # Separate durable local records model two machines; neither may trigger a POST.
    dirs = [tmp_path / "machine-a", tmp_path / "machine-b"]
    for directory in dirs:
        directory.mkdir(mode=0o700)
        directory.chmod(0o700)
        prepare_attempt(directory)
    original = [(d / ATTEMPT_NAME).read_bytes() for d in dirs]

    barrier = Barrier(2, timeout=5)

    def machine(_directory):
        first = True

        def transport(req):
            nonlocal first
            assert req.method == "GET"
            if first:
                first = False
                barrier.wait()
            return response(req, [])

        with httpx2.Client(transport=httpx2.MockTransport(transport)) as client:
            return probe.probe_identity_date(
                client, VerifiedTarget(probe.FILE_ID, "fixture"), "fixture", environment
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(machine, dirs))
    assert all(r.observation is Observation.MARKER_NOT_UNIQUE for r in results)
    assert all(not r.request_attempted for r in results)
    assert [(d / ATTEMPT_NAME).read_bytes() for d in dirs] == original


def test_formula_source_not_treated_as_exact(environment):
    with httpx2.Client(
        transport=httpx2.MockTransport(lambda req: response(req, [30], '="000123"'))
    ) as client:
        result = probe.probe_identity_date(
            client, VerifiedTarget(probe.FILE_ID, "fixture"), "fixture", environment
        )
    assert result.observation is Observation.NOT_EXACT and not result.request_attempted


@pytest.mark.parametrize("bad", [0, 4097, True])
def test_unknown_sheet_bounds_rejected_before_network(environment, bad):
    sheets = (SheetMetadata(probe.SHEET_NAME, "102", bad, 30, (0, 20, 0, 29)),)
    with (
        httpx2.Client(transport=httpx2.MockTransport(lambda _: pytest.fail("network"))) as client,
        pytest.raises(SetupFailure),
    ):
        probe.probe_identity_date(
            client, VerifiedTarget(probe.FILE_ID, "fixture"), "fixture", sheets
        )


@pytest.mark.parametrize(
    "entries",
    [
        [cell(5, 3, "a"), cell(5, 3, "b")],
        [cell(101, 3, "a")],
        [cell(5, 2, "a")],
        [{"row_from": 1, "row_to": 1, "col_from": 3, "col_to": 3, "is_cell_pic": True}],
    ],
)
def test_bad_scan_data_fails_closed(environment, entries):
    with (
        httpx2.Client(
            transport=httpx2.MockTransport(
                lambda _: httpx2.Response(200, json={"code": 0, "data": {"range_data": entries}})
            )
        ) as client,
        pytest.raises(SetupFailure),
    ):
        probe.probe_identity_date(
            client, VerifiedTarget(probe.FILE_ID, "fixture"), "fixture", environment
        )


def test_failed_readback_does_not_leak_credentials(environment):
    def transport(req):
        assert req.method == "GET"
        raise httpx2.ReadTimeout("fixture secret", request=req)

    with (
        httpx2.Client(transport=httpx2.MockTransport(transport)) as client,
        pytest.raises(SetupFailure) as err,
    ):
        probe.probe_identity_date(
            client, VerifiedTarget(probe.FILE_ID, "fixture"), "fixture", environment
        )
    assert "fixture secret" not in str(err.value)
