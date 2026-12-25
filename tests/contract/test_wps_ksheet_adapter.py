from __future__ import annotations

import httpx2
import pytest

from src.adapters.wps.errors import ErrorCode, WpsIdentityError, WpsUsageError
from src.adapters.wps.et_sheet_adapter import EtRangeLimits, EtTargets
from src.adapters.wps.et_transport import EtResponse
from src.adapters.wps.identity import FileToken, LinkId
from src.adapters.wps.ksheet_adapter import KSheetAdapter, KSheetTargets
from src.adapters.wps.ports import VIA_NATIVE_APPEND, SheetAdapter, protocol_method_names
from src.adapters.wps.ratelimit import TokenBucket
from src.adapters.wps.sheet_backend_factory import build_offline_sheet_adapter


class Limiter:
    def __init__(self) -> None:
        self.calls = 0

    def acquire(self) -> float:
        self.calls += 1
        return 0.0


def make_adapter(handler=None, *, base_url="https://developer.kdocs.cn"):
    transport = httpx2.MockTransport(
        handler
        or (lambda _: httpx2.Response(200, json={"code": 0, "data": {"sheets": [], "records": []}}))
    )
    client = httpx2.Client(transport=transport, trust_env=False)
    limiter = Limiter()
    adapter = KSheetAdapter(
        targets=KSheetTargets({"file-1": frozenset({"sheet-1"})}),
        client=client,
        base_url=base_url,
        limiter=limiter,
        headers={"Authorization": "Bearer synthetic"},
    )
    return adapter, client, limiter


def test_protocol_and_implementation_have_only_safe_sheet_methods():
    adapter, client, _ = make_adapter()
    assert isinstance(adapter, SheetAdapter)
    names = protocol_method_names(SheetAdapter)
    assert names == {"list_worksheets", "find_rows", "append_rows", "update_rows"}
    assert not names & {"clear", "overwrite", "delete_rows"}
    client.close()


def test_offline_transport_and_url_guards():
    with (
        httpx2.Client(transport=httpx2.HTTPTransport()) as client,
        pytest.raises(WpsUsageError),
    ):
        KSheetAdapter(
            targets=KSheetTargets({"f": frozenset({"s"})}),
            client=client,
            base_url="https://developer.kdocs.cn",
            limiter=Limiter(),
            headers={"Authorization": "x"},
        )
    for url in ("http://developer.kdocs.cn", "https://evil.example"):
        with pytest.raises(WpsUsageError):
            make_adapter(base_url=url)


@pytest.mark.parametrize("file_id", [LinkId("file-1"), FileToken("file-1")])
def test_identity_error_precedes_allowlist(file_id):
    adapter, client, limiter = make_adapter()
    with pytest.raises(WpsIdentityError) as error:
        adapter.list_worksheets(file_id)
    assert error.value.code is ErrorCode.IDENTITY_TYPE_ERROR
    assert limiter.calls == 0
    client.close()


@pytest.mark.parametrize(
    "call",
    [
        lambda a: a.list_worksheets("other"),
        lambda a: a.find_rows("file-1", "other", "A1"),
        lambda a: a.find_rows("file-1", "sheet-1", " "),
        lambda a: a.update_rows("file-1", "sheet-1", " ", [["x"]]),
    ],
)
def test_validation_failures_happen_before_limiter_and_transport(call):
    hits = []
    adapter, client, limiter = make_adapter(
        lambda req: (hits.append(req), httpx2.Response(200, json={"code": 0, "data": {}}))[1]
    )
    with pytest.raises(WpsUsageError):
        call(adapter)
    assert limiter.calls == 0
    assert hits == []
    client.close()


def test_read_and_write_endpoints_and_native_append_receipts():
    seen = []

    def handler(request):
        seen.append(request)
        data = {
            "sheets": [{"sheet_id": "sheet-1", "name": "Main"}],
            "records": [{"row": 1, "col": 2, "value": "v"}],
            "row_key": "rk",
            "target_locator": "row:2",
        }
        return httpx2.Response(200, json={"code": 0, "data": data})

    adapter, client, _ = make_adapter(handler)
    assert adapter.list_worksheets("file-1")[0].name == "Main"
    assert adapter.find_rows("file-1", "sheet-1", "A1")[0].value == "v"
    receipt = adapter.append_rows("file-1", "sheet-1", [["a"]])
    assert receipt.via == VIA_NATIVE_APPEND
    updated = adapter.update_rows("file-1", "sheet-1", "rk", [["b"]])
    assert updated.via == VIA_NATIVE_APPEND
    assert [r.method for r in seen] == ["GET", "GET", "POST", "PATCH"]
    assert seen[1].url.params["range"] == "A1"
    assert seen[2].url.path.endswith("/records") and seen[3].url.path.endswith("/records/rk")
    client.close()


@pytest.mark.parametrize(
    "status,body",
    [
        (401, {"code": 0}),
        (403, {"code": 0}),
        (429, {"code": 0}),
        (500, {"code": 0}),
        (200, {"code": 9, "msg": "ignored"}),
    ],
)
def test_http_and_api_errors_are_rejected(status, body):
    adapter, client, _ = make_adapter(lambda _: httpx2.Response(status, json=body))
    with pytest.raises(WpsUsageError):
        adapter.list_worksheets("file-1")
    client.close()


def test_selector_switches_backends_and_refuses_live_or_unknown():
    adapter, client, limiter = make_adapter()
    selected = build_offline_sheet_adapter(
        backend="ksheet",
        wps_mode="mock",
        targets=KSheetTargets({"file-1": frozenset({"sheet-1"})}),
        limiter=limiter,
        client=client,
        base_url="https://developer.kdocs.cn",
        headers={"X-Test": "1"},
    )
    assert isinstance(selected, KSheetAdapter)
    et = EtTargets(worksheets_by_file={"f": frozenset({1})})
    et_limits = EtRangeLimits(100, 100, 20, 20, 400, 100, 400, 20)
    et_selected = build_offline_sheet_adapter(
        backend="et",
        wps_mode="mock",
        targets=et,
        limiter=TokenBucket(sleeper=lambda _: None),
        mock_transport=lambda _: EtResponse(200, json_body={"code": 0, "data": {"sheets": []}}),
        range_limits=et_limits,
    )
    assert isinstance(et_selected, SheetAdapter)
    for kwargs in (
        {"backend": "ksheet", "wps_mode": "live"},
        {"backend": "unknown", "wps_mode": "mock"},
    ):
        with pytest.raises(WpsUsageError):
            build_offline_sheet_adapter(
                **kwargs,
                targets=KSheetTargets({"f": frozenset({"s"})}),
                limiter=limiter,
                client=client,
            )
    client.close()
