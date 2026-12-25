"""Chunked legacy identity observation uses only the ET read port."""

from dataclasses import replace

import pytest

from src.adapters.wps.errors import ErrorCode, WpsSyncError
from src.adapters.wps.et_sheet_adapter import EtRangeLimits, EtSheetAdapter, EtTargets
from src.adapters.wps.legacy_duplicate_scan import DuplicateObservation, scan_legacy_duplicates
from src.adapters.wps.ports import Cell
from src.adapters.wps.ratelimit import TokenBucket
from src.adapters.wps.readonly_headers import FILE_ID
from src.adapters.wps.readonly_worksheets import SheetMetadata
from tests.contract.test_et_http_transport_contract import (
    FakeClient,
    default_limits,
    make_transport,
    ok_json,
)

SHEET = SheetMetadata("示例DEMO-A-350", "102", 120, 42, (18, 29, 0, 41))


class Reader:
    def __init__(self, *results):
        self.results = iter(results)
        self.calls = []

    def find_rows(self, file_id, sheet_id, locator):
        self.calls.append((file_id, sheet_id, locator))
        result = next(self.results)
        if isinstance(result, Exception):
            raise result
        return result


def test_scan_binds_one_target_and_reads_all_data_rows():
    # The raw numeric-looking 123 has a different display, which must be retained.
    reader = Reader(
        (Cell(25, 2, "123", display="000123"), Cell(25, 3, "00042", display="00042")),
        (Cell(118, 2, "000123", display="000123"),),
    )
    result = scan_legacy_duplicates(reader, SHEET, batch_no="00042", package_no="000123")
    assert result.observation is DuplicateObservation.REVIEW_REQUIRED
    assert result.row_indices == (25, 118)
    assert reader.calls == [
        (FILE_ID, "102", "range:19:114:2:3"),
        (FILE_ID, "102", "range:115:119:2:3"),
    ]


def test_scan_keeps_identity_text_and_same_row_pair():
    reader = Reader(
        (
            Cell(24, 2, "123", display="123"),
            Cell(24, 3, "00042", display="00042"),
            Cell(25, 2, "000123", display="000123"),
            Cell(25, 3, "42", display="42"),
        ),
        (),
    )
    result = scan_legacy_duplicates(reader, SHEET, batch_no="00042", package_no="000123")
    assert result.observation is DuplicateObservation.NOT_OBSERVED and not result.row_indices


@pytest.mark.parametrize(
    "result",
    [
        (Cell(119, 1, "bad column", display="bad column"),),
        (Cell(24, 2, "out of range", display="out of range"),),
        (Cell(119, 2, "missing display"),),
        (Cell(119, 2, "1", display="1"), Cell(119, 2, "2", display="2")),
        WpsSyncError(ErrorCode.SERVER_ERROR, "test transport failure"),
    ],
)
def test_later_unusable_reads_never_report_a_complete_scan(result):
    reader = Reader((Cell(25, 2, "000123", display="000123"),), result)
    scan = scan_legacy_duplicates(reader, SHEET, batch_no="00042", package_no="000123")
    assert scan.observation is DuplicateObservation.INCOMPLETE and not scan.row_indices


@pytest.mark.parametrize(
    "sheet",
    [
        replace(SHEET, max_row=4097),
        replace(SHEET, sheet_id="999"),
        replace(SHEET, max_col=3),
        replace(SHEET, area=None),
        replace(SHEET, area=(18, 120, 0, 41)),
    ],
)
def test_unverified_layout_and_unsupported_bounds_are_rejected_without_reads(sheet):
    reader = Reader()
    result = scan_legacy_duplicates(reader, sheet, batch_no="00042", package_no="000123")
    assert result.observation is DuplicateObservation.INCOMPLETE and not reader.calls


@pytest.mark.parametrize(
    ("limit", "expected", "calls"),
    [
        (95, DuplicateObservation.INCOMPLETE, 0),
        (96, DuplicateObservation.NOT_OBSERVED, 2),
    ],
)
def test_scan_handles_et_adapter_and_transport_range_limits(limit, expected, calls):
    client = FakeClient(ok_json('{"code":0,"msg":"ok","data":{"range_data":[]}}'))
    transport = make_transport(
        client, query_limits=replace(default_limits(), max_rows_per_read=limit)
    )
    adapter = EtSheetAdapter(
        targets=EtTargets({FILE_ID: frozenset({102})}),
        transport=transport,
        range_limits=EtRangeLimits(4095, 200, 96, 2, 192, 200, 192, 10),
        limiter=TokenBucket(sleeper=lambda _: None),
        headers={},
    )
    result = scan_legacy_duplicates(adapter, SHEET, batch_no="00042", package_no="000123")
    assert result.observation is expected
    assert len(client.calls) == calls
    for request, (start, end) in zip(client.calls, ((19, 114), (115, 119))[:calls], strict=True):
        assert request["method"] == "GET"
        assert request["url"].endswith(f"/v7/sheets/{FILE_ID}/worksheets/102/range_data")
        assert dict(request["query"]) == {
            "row_from": str(start),
            "row_to": str(end),
            "col_from": "2",
            "col_to": "3",
        }
