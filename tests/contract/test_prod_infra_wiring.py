"""Offline contracts for production infrastructure wiring (ADR 0031)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from config.settings import Settings
from src.api.main import create_app
from src.infrastructure.cache import redis_probe
from src.infrastructure.storage.local_storage import (
    ManifestTruncatedError,
    PathConflictError,
    StorageError,
)
from src.infrastructure.storage.s3_scan_storage import S3ScanStorage
from src.infrastructure.storage.s3_storage import S3ErrorCode, S3Storage, S3StorageError


class _InMemoryObjectStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.healthy = True

    def put_bytes(self, key: str, data: bytes) -> None:
        self.objects[key] = data

    def get_bytes(self, key: str) -> bytes:
        if key not in self.objects:
            raise S3StorageError(S3ErrorCode.NOT_FOUND, 404)
        return self.objects[key]

    def delete(self, key: str) -> None:
        if key not in self.objects:
            raise S3StorageError(S3ErrorCode.NOT_FOUND, 404)
        del self.objects[key]

    def probe_health(self) -> None:
        if not self.healthy:
            raise S3StorageError(S3ErrorCode.ACCESS_DENIED, 403)


def test_s3_scan_storage_write_once_reuse_conflict_and_manifest() -> None:
    store = _InMemoryObjectStorage()
    storage = S3ScanStorage(store, now=lambda: datetime(2026, 12, 19, tzinfo=UTC))

    first = storage.write_orig("b1", 1, 1, "png", b"page-bytes")
    assert first.reused is False
    assert storage.read_file(first.rel_path) == b"page-bytes"

    reused = storage.write_orig("b1", 1, 1, "png", b"page-bytes")
    assert reused.reused is True
    manifest = store.objects["b1/manifest.jsonl"].decode("utf-8").splitlines()
    assert len(manifest) == 1

    with pytest.raises(PathConflictError):
        storage.write_orig("b1", 1, 1, "png", b"different-bytes")

    with pytest.raises(FileNotFoundError):
        storage.read_file("b1/doc-1/orig/missing.png")

    # Truncated manifest tail must fail closed.
    store.objects["b1/manifest.jsonl"] = b'{"partial":'
    with pytest.raises(ManifestTruncatedError):
        storage.write_orig("b1", 1, 2, "png", b"page-2")

    # Real S3Storage transport error maps safely to StorageError.
    def fail_transport(_req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(500)

    failing = S3ScanStorage(
        S3Storage(
            endpoint_url="http://minio:9000",
            bucket="inspection",
            access_key_id="synthetic-ak",
            secret_access_key="synthetic-sk",
            transport=httpx2.MockTransport(fail_transport),
        )
    )
    try:
        with pytest.raises(StorageError):
            failing.read_file("b1/doc-1/orig/page-1.png")
    finally:
        failing.close()


def test_redis_probe_reports_ready_and_redacts_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_url = "redis://:super-secret-password@redis:6379/0"

    class _FakeRedis:
        def __init__(self, result: Any) -> None:
            self._result = result
            self.closed = False

        def ping(self) -> bool:
            if isinstance(self._result, Exception):
                raise self._result
            return bool(self._result)

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(redis_probe.redis.Redis, "from_url", lambda *a, **kw: _FakeRedis(True))
    assert redis_probe.probe_redis_status(secret_url) == "ready"
    redis_probe.verify_redis(secret_url)

    monkeypatch.setattr(redis_probe.redis.Redis, "from_url", lambda *a, **kw: _FakeRedis(False))
    assert redis_probe.probe_redis_status(secret_url) == "not_ready:ping_failed"

    monkeypatch.setattr(
        redis_probe.redis.Redis,
        "from_url",
        lambda *a, **kw: _FakeRedis(RuntimeError(secret_url)),
    )
    status = redis_probe.probe_redis_status(secret_url)
    assert status == "not_ready:RuntimeError"
    assert "super-secret-password" not in status
    with pytest.raises(ValueError, match="not_ready:RuntimeError"):
        redis_probe.verify_redis(secret_url)


def test_prod_static_serving_and_readyz_degradation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    web_dist = tmp_path / "web" / "dist"
    assets_dir = web_dist / "assets"
    assets_dir.mkdir(parents=True)
    (web_dist / "index.html").write_text("<html><div id='root'></div></html>", encoding="utf-8")
    (assets_dir / "app.js").write_text("console.log('ok');", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    settings = Settings(
        _env_file=None,
        app_env="prod",
        db_url=SecretStr("postgresql+psycopg://u:p@postgres:5432/inspection"),
        redis_url=SecretStr("redis://:p@redis:6379/0"),
        storage_backend="s3",
        s3_endpoint_url="http://minio:9000",
        s3_bucket="inspection",
        s3_access_key_id=SecretStr("synthetic-ak"),
        s3_secret_access_key=SecretStr("synthetic-sk"),
    )

    with pytest.raises(ValueError, match="non-SQLite database"):
        create_app(settings.model_copy(update={"db_url": SecretStr("sqlite:///./x.db")}))
    with pytest.raises(ValueError, match="S3 storage requires"):
        create_app(settings.model_copy(update={"s3_bucket": ""}))

    # Exercise static serving and /readyz degradation directly via state (no real sockets).
    from src.api import main as main_mod

    store = _InMemoryObjectStorage()
    s3_scan = S3ScanStorage(store)
    monkeypatch.setattr(main_mod, "verify_database", lambda _engine: None)
    monkeypatch.setattr(main_mod, "verify_redis", lambda _url: None)
    redis_state_box = {"value": "ready"}
    monkeypatch.setattr(main_mod, "probe_redis_status", lambda _url: redis_state_box["value"])

    from src.api import deps as deps_mod

    orig_build = deps_mod.build_resources

    class _DummyEngine:
        def dispose(self) -> None:
            pass

    class _DummyProvider:
        name = "synthetic-mock-a"
        version = "1.0.0-fixture"

    class _DummyResources:
        def __init__(self) -> None:
            self.settings = settings
            self.engine = _DummyEngine()
            self.storage = s3_scan
            self.provider = _DummyProvider()
            self.database_status = "unknown"

    monkeypatch.setattr(main_mod, "build_resources", lambda _s: _DummyResources())
    monkeypatch.setattr(main_mod, "close_resources", lambda _r: None)
    assert orig_build is not None

    prod_app = create_app(settings)
    with TestClient(
        prod_app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 55999)
    ) as client:
        assert client.get("/healthz").status_code == 200
        ready_ok = client.get("/readyz")
        assert ready_ok.status_code == 200
        body = ready_ok.json()
        assert body["integrations"]["database"] == "ready"
        assert body["integrations"]["storage"] == "ready"
        assert body["integrations"]["redis"] == "ready"

        index = client.get("/")
        assert index.status_code == 200 and "root" in index.text
        js = client.get("/assets/app.js")
        assert js.status_code == 200 and "console.log" in js.text
        assert client.get("/assets/../index.html").status_code in {404, 503}
        assert client.get("/api/v1/batches").status_code == 503

        # Degrade Redis -> 503
        redis_state_box["value"] = "not_ready:ConnectionError"
        r_bad = client.get("/readyz")
        assert r_bad.status_code == 503
        assert r_bad.json()["integrations"]["redis"] == "not_ready:ConnectionError"

        # Restore Redis, degrade S3 -> 503
        redis_state_box["value"] = "ready"
        store.healthy = False
        s_bad = client.get("/readyz")
        assert s_bad.status_code == 503
        assert s_bad.json()["integrations"]["storage"] == "not_ready:access_denied"
