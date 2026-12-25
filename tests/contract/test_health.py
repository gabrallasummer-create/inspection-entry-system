import asyncio
import json
import logging
from uuid import UUID, uuid4

import httpx2 as httpx
import pytest
from conftest import login_test_client, make_test_login_service
from fastapi.testclient import TestClient

from src.api.main import create_app
from src.infrastructure.observability import JsonFormatter, logger, trace_id_context

# The access guard (scope §9) refuses any Host other than these two loopback names and
# lets an Origin-less request through only from a real loopback peer, so every client in
# this file must present both.
BASE_URL = "http://127.0.0.1:8000"
LOOPBACK_CLIENT = ("127.0.0.1", 55999)


def test_liveness_readiness_and_shutdown(app_settings):
    app = create_app(app_settings)
    with TestClient(app, base_url=BASE_URL, client=LOOPBACK_CLIENT) as client:
        assert client.get("/healthz").status_code == 200
        response = client.get("/readyz")
        assert response.status_code == 200
        body = response.json()
        assert body["scope"] == "application_skeleton"
        assert body["integrations"]["wps"] == "not_implemented"
        assert body["external_calls_enabled"] is False
        # M3-a3 §10.6: the three integrations this milestone really assembles now report
        # their actual state instead of a blanket "not_checked".
        assert body["integrations"]["database"] == "ready"
        assert body["integrations"]["storage"] == "ready"
        assert body["integrations"]["ocr"] == "synthetic-mock-a@1.0.0-fixture"
        app.state.initialized = False
        assert client.get("/readyz").status_code == 503
        assert client.get("/healthz").status_code == 200
    assert app.state.initialized is False


@pytest.mark.parametrize("value", [str(uuid4()), "untrusted-value", "x" * 1000])
def test_request_id_is_validated(api_client, value):
    response = api_client.get("/healthz", headers={"x-trace-id": value})
    UUID(response.headers["x-trace-id"])
    if len(value) == 36:
        assert response.headers["x-trace-id"] == value


def test_error_response_and_logs_do_not_leak_secrets(app_settings):
    app = create_app(app_settings, login_service=make_test_login_service())

    @app.get("/failure")
    def fail():
        raise RuntimeError("never-log-this-secret")

    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(JsonFormatter().format(record))

    handler = Capture()
    logger.addHandler(handler)
    try:
        with TestClient(app, base_url="https://127.0.0.1:8000", client=LOOPBACK_CLIENT) as client:
            login_test_client(client)
            response = client.get("/failure?token=never-log-this-secret")
            assert response.status_code == 500
            # The unified envelope (scope §5.0) carries the trace id under this name.
            assert response.json()["request_trace_id"] == response.headers["x-trace-id"]
            assert "never-log-this-secret" not in response.text
            assert client.get("/unknown/never-log-this-secret").status_code == 404
    finally:
        logger.removeHandler(handler)
    assert "never-log-this-secret" not in "".join(records)
    assert any(json.loads(item).get("status_code") == 500 for item in records)


def test_concurrent_requests_keep_separate_trace_context(app_settings):
    from urllib.parse import parse_qs, urlsplit

    from src.api.wps_login import SESSION_COOKIE

    service = make_test_login_service()
    app = create_app(app_settings, login_service=service)
    start = service.start()
    state = parse_qs(urlsplit(start.url).query)["state"][0]
    sid = service.finish(state=state, binding=start.binding, code="fixture").session_id

    @app.get("/trace")
    async def trace():
        await asyncio.sleep(0)
        return {"trace_id": trace_id_context.get()}

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://127.0.0.1:8000",
            cookies={SESSION_COOKIE: sid},
        ) as client:
            ids = [str(uuid4()) for _ in range(12)]
            replies = await asyncio.gather(
                *[client.get("/trace", headers={"x-trace-id": value}) for value in ids]
            )
            for expected, reply in zip(ids, replies, strict=True):
                assert reply.json()["trace_id"] == expected
                assert reply.headers["x-trace-id"] == expected
        assert trace_id_context.get() == "-"

    asyncio.run(exercise())
