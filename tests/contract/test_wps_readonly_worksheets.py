"""Fixed target metadata read: no writes, cells, extra scopes or live network."""

from copy import deepcopy
from urllib.parse import parse_qs, urlencode

import httpx2
import pytest

from src.adapters.wps.local_readonly_setup import LocalSetup, SetupFailure
from src.adapters.wps.readonly_worksheets import (
    SHEET_NAMES,
    VerifiedTarget,
    parse_metadata,
    read_metadata,
)
from tests.contract.test_wps_local_readonly_setup import wire

TARGET = VerifiedTarget("synthetic_file_30", "Synthetic isolated fixture, not a real workbook ID")


def payload():
    return {
        "code": 0,
        "data": {
            "sheets": [
                {
                    "name": name,
                    "sheet_id": index,
                    "resource_type": "et",
                    "hidden": False,
                    "empty": False,
                    "max_row": 100,
                    "max_col": 43 if index < 2 else 42,
                    "active_area": {
                        "row_from": 0,
                        "row_to": 30,
                        "col_from": 0,
                        "col_to": 42 if index < 2 else 41,
                    },
                }
                for index, name in enumerate(SHEET_NAMES)
            ]
        },
    }


def test_exact_get_target_four_names_and_scope_no_default_injection():
    calls = []
    data = payload()
    data["data"]["sheets"].append({"name": "unrelated-sheet-DO-NOT-EXPOSE"})

    def transport(request):
        calls.append(request)
        assert request.method == "GET" and request.content == b""
        assert str(request.url) == "https://openapi.wps.cn/v7/sheets/synthetic_file_30/worksheets"
        assert request.headers["authorization"] == "Bearer synthetic-token"
        assert "cookie" not in request.headers and "x-injected" not in request.headers
        assert not any(k.lower().startswith("x-kso-") for k in request.headers)
        return httpx2.Response(200, json=data)

    with httpx2.Client(transport=httpx2.MockTransport(transport), trust_env=False) as client:
        client.cookies.set("fixture", "fixture")
        client.headers["x-injected"] = "bad"
        client.auth = ("bad", "bad")
        result = read_metadata(client, TARGET, "synthetic-token")
    assert tuple(item.name for item in result) == SHEET_NAMES
    assert len(calls) == 1 and "DO-NOT-EXPOSE" not in repr(result)
    assert result[0].area == (0, 30, 0, 42) and result[2].area == (0, 30, 0, 41)


@pytest.mark.parametrize(
    "file_id", ["", "x/y", "../x", "x?secret=bad", "x#bad", "x%2fy", "非英文", "x" * 129]
)
def test_id_path_injection_rejected_without_network(file_id):
    with pytest.raises(SetupFailure):
        VerifiedTarget(file_id, "fixture")


def test_missing_source_and_missing_sheet_not_verified():
    with pytest.raises(SetupFailure):
        VerifiedTarget("x", " ")
    data = payload()
    data["data"]["sheets"].pop()
    with pytest.raises(SetupFailure):
        parse_metadata(data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sheet_id", True),
        ("sheet_id", 9223372036854775808),
        ("active_area", None),
        ("sheet_id", "bad\nvalue"),
        ("resource_type", "db"),
        ("hidden", True),
        ("hidden", 0),
        ("empty", True),
        ("max_row", True),
        ("max_col", 0),
        ("active_area", {"row_from": 0, "row_to": 100, "col_from": 0, "col_to": 1}),
        ("active_area", {"row_from": 20, "row_to": 10, "col_from": 0, "col_to": 1}),
    ],
)
def test_malformed_target_metadata_fails(field, value):
    data = payload()
    data["data"]["sheets"][0][field] = value
    with pytest.raises(SetupFailure):
        parse_metadata(data)


def test_duplicate_names_ids_and_bad_success_code_rejected():
    for change in ("name", "sheet_id", "code"):
        data = payload()
        if change == "code":
            data["code"] = False
        else:
            data["data"]["sheets"][1][change] = data["data"]["sheets"][0][change]
        with pytest.raises(SetupFailure):
            parse_metadata(data)


@pytest.mark.parametrize("status", [302, 401, 403, 429])
def test_external_failure_no_retry_no_redirect_no_upstream_leak(status):
    calls = []

    def transport(request):
        calls.append(request)
        return httpx2.Response(status, headers={"location": "https://bad.invalid"}, text="private")

    with (
        httpx2.Client(transport=httpx2.MockTransport(transport)) as client,
        pytest.raises(SetupFailure, match="^WPS_LOCAL_SETUP_FAILED$"),
    ):
        read_metadata(client, TARGET, "synthetic-token")
    assert len(calls) == 1


def test_token_then_metadata_clean_result_and_no_credentials_on_page():
    setup = LocalSetup(target=TARGET)
    setup.start({"csrf": [setup.csrf], "app_id": ["AKSYNTHETIC"], "app_key": ["synthetic-key"]})
    calls = []

    def transport(request):
        calls.append(request.method)
        if request.method == "POST":
            assert parse_qs(request.content.decode())["client_secret"] == ["synthetic-key"]
            return httpx2.Response(
                200,
                json={
                    "access_token": "synthetic-token",
                    "expires_in": 7200,
                    "token_type": "bearer",
                },
            )
        return httpx2.Response(200, json=payload())

    with httpx2.Client(transport=httpx2.MockTransport(transport)) as client:
        query = urlencode({"state": setup.state, "code": "synthetic-code"})
        response = wire(setup, client, "GET", "/wps/callback?" + query)
        assert b"303" in response and setup.phase == "read_verified"
        assert setup._token == ""
        result = wire(setup, client, "GET", setup.entry_path + "/result")
        assert "四表只读元信息已回读".encode() in result
        assert all(name.encode() in result for name in SHEET_NAMES)
        assert not any(
            value in result for value in (b"synthetic-key", b"synthetic-token", b"synthetic-code")
        )
        wire(setup, client, "GET", "/wps/callback?" + query)
    assert calls == ["POST", "GET"]


def test_authorized_but_metadata_failed_is_not_verified():
    setup = LocalSetup(target=TARGET)
    setup.start({"csrf": [setup.csrf], "app_id": ["AKSYNTHETIC"], "app_key": ["synthetic-key"]})
    data = deepcopy(payload())
    data["data"]["sheets"].pop()

    def transport(request):
        return httpx2.Response(
            200,
            json=(
                {"access_token": "synthetic-token", "expires_in": 7200, "token_type": "bearer"}
                if request.method == "POST"
                else data
            ),
        )

    with httpx2.Client(transport=httpx2.MockTransport(transport)) as client:
        with pytest.raises(SetupFailure):
            setup.finish({"state": [setup.state], "code": ["synthetic-code"]}, client)
        result = wire(setup, client, "GET", setup.entry_path + "/result")
    assert setup.phase == "read_failed" and setup.metadata == ()
    assert setup._token == ""
    assert "不能称验收通过".encode() in result
