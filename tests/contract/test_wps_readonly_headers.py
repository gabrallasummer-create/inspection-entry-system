"""Offline verification of the fixed workbook's header-only read scope."""

import httpx2
import pytest

from src.adapters.wps import local_readonly_setup
from src.adapters.wps.local_setup_protocol import SetupFailure
from src.adapters.wps.readonly_headers import verify_headers
from src.adapters.wps.readonly_worksheets import SHEET_NAMES, SheetMetadata, VerifiedTarget
from tests.contract.test_wps_local_readonly_setup import wire
from tests.contract.test_wps_readonly_worksheets import payload

TARGET = VerifiedTarget("DEMO_FILE_ID_001", "fixture for the previously verified workbook ID")
SHEETS = tuple(
    SheetMetadata(name, sheet_id, 100, 45, (0, 99, 0, 44))
    for name, sheet_id in zip(SHEET_NAMES, ("46", "102", "47", "101"), strict=True)
)


@pytest.mark.parametrize("alteration", [None, "different title", "out-of-scope row"])
def test_only_bound_header_ranges_are_read(alteration):
    calls = []

    def handler(request):
        row_from, row_to, col_from, col_to = (
            int(request.url.params[key]) for key in ("row_from", "row_to", "col_from", "col_to")
        )
        sheet = SHEETS[len(calls) // 2]
        tg = sheet.sheet_id in {"46", "102"}
        assert request.method == "GET" and not request.content
        assert request.url.host == "openapi.wps.cn"
        assert (
            request.url.path
            == f"/v7/sheets/{TARGET.file_id}/worksheets/{sheet.sheet_id}/range_data"
        )
        assert request.headers["authorization"] == "Bearer synthetic"
        if len(calls) % 2 == 0:
            row = 18 if tg else 19
            expected = {0: "生产日期", 1: "班组", 2: "序号", 3: "批次"}
            if not tg:
                expected[4] = "发货批次"
        else:
            row = 3
            expected = {12: "比表面积", 13: "报告比表", 20: "石墨化度", 21: "Fe"}
            if not tg:
                expected.update({20: "Fe", 21: "Cr"})
        assert (row_from, row_to, col_from, col_to) == (row, row, min(expected), max(expected))
        calls.append(request)
        cells = [
            {
                "row_from": row,
                "row_to": row,
                "col_from": col,
                "col_to": col,
                "cell_text": title,
                "original_cell_value": title,
                "is_cell_pic": False,
            }
            for col, title in expected.items()
        ]
        if alteration == "different title":
            cells[0]["cell_text"] = "synthetic-different"
        if alteration == "out-of-scope row":
            cells[0]["row_to"] = row + 1
        return httpx2.Response(200, json={"code": 0, "data": {"range_data": cells}})

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        if alteration is None:
            verify_headers(client, TARGET, "synthetic", SHEETS)
            assert len(calls) == 8
        else:
            with pytest.raises(SetupFailure, match="^WPS_LOCAL_SETUP_FAILED$"):
                verify_headers(client, TARGET, "synthetic", SHEETS)
            assert len(calls) == 1


def test_unbound_workbook_or_sheet_never_sends():
    def handler(request):
        pytest.fail("unexpected target request")

    with httpx2.Client(transport=httpx2.MockTransport(handler)) as client:
        with pytest.raises(SetupFailure):
            verify_headers(client, VerifiedTarget("other", "synthetic"), "synthetic", SHEETS)
        with pytest.raises(SetupFailure):
            verify_headers(client, TARGET, "synthetic", SHEETS[:-1])


@pytest.mark.parametrize("verified", [False, True])
def test_opt_in_result_distinguishes_metadata_from_header_check(monkeypatch, verified):
    metadata = payload()
    for sheet, expected in zip(metadata["data"]["sheets"], SHEETS, strict=True):
        sheet["sheet_id"] = expected.sheet_id

    def transport(request):
        if request.method == "POST":
            return httpx2.Response(
                200,
                json={"access_token": "synthetic", "expires_in": 7200, "token_type": "bearer"},
            )
        assert request.url.path.endswith("/worksheets")
        return httpx2.Response(200, json=metadata)

    checks = []

    def verify(_client, target, token, sheets):
        assert target == TARGET and token == "synthetic"
        assert [sheet.sheet_id for sheet in sheets] == [sheet.sheet_id for sheet in SHEETS]
        checks.append(True)
        if not verified:
            raise SetupFailure()

    monkeypatch.setattr(local_readonly_setup, "verify_headers", verify)
    setup = local_readonly_setup.LocalSetup(target=TARGET, check_headers=True)
    setup.start({"csrf": [setup.csrf], "app_id": ["AKSYNTHETIC"], "app_key": ["synthetic-key"]})
    with httpx2.Client(transport=httpx2.MockTransport(transport)) as client:
        callback = wire(setup, client, "GET", f"/wps/callback?state={setup.state}&code=synthetic")
        result = wire(setup, client, "GET", setup.entry_path + "/result")
    assert b"303" in callback and checks == [True]
    assert "四表只读元信息已回读".encode() in result
    assert ("四表指定表头已核对".encode() in result) is verified
    assert ("指定表头未能全部核对".encode() in result) is (not verified)
    assert setup._token == ""
