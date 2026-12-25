"""F3: a storage root that cannot hold bytes must never be reported as ready.

Scope §10.5 keeps the two failure shapes apart, so this file keeps them apart too:

* **A — start-up refusal (§10.5a)** ``create_app()`` raises ``ValueError``. Because
  ``--factory`` runs it before uvicorn binds a port, that means the process exits non-zero
  and nothing ever listens. These tests therefore assert on the raise, and on the storage
  root being left exactly as they found it.
* **B — runtime readiness (§10.5b)** the process listens and answers: ``/readyz`` is 503
  with the real reason while ``/healthz`` stays 200. These tests go through HTTP.

Every assertion below targets real behaviour — a real probe file written, read back and
removed — never the mere fact that some helper was called.
"""

import functools
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.main import PROBE_PREFIX, create_app, probe_storage_status

BASE_URL = "http://127.0.0.1:8000"
LOOPBACK_CLIENT = ("127.0.0.1", 55999)
PROBE_GLOB = f"{PROBE_PREFIX}*"
READ_ONLY = 0o500
RESTORED = 0o700


def _settings(app_settings, storage: Path):
    """The contract user's database pointed at another root (nothing else changes)."""
    return app_settings.model_copy(update={"storage_local_path": storage})


def _client(app) -> TestClient:
    return TestClient(app, base_url=BASE_URL, client=LOOPBACK_CLIENT)


def _leftovers(root: Path) -> list[str]:
    """Probe files the start-up path may have left behind."""
    if not root.is_dir():
        return []
    return [path.name for path in root.glob(PROBE_GLOB)]


def _running_as_root() -> bool:
    return bool(getattr(os, "geteuid", None)) and os.geteuid() == 0


# -- A: a root that is already unusable refuses the start ---------------------------


def test_a_regular_file_as_storage_root_refuses_to_start(app_settings, tmp_path):
    """Root is a plain file: refuse, and leave that file untouched."""
    root = tmp_path / "storage-is-a-file"
    body = "i am not a directory\n"
    root.write_text(body, encoding="utf-8")

    with pytest.raises(ValueError) as caught:
        create_app(_settings(app_settings, root))

    message = str(caught.value)
    assert "not a directory" in message, message
    assert str(root) in message, message
    assert root.read_text(encoding="utf-8") == body, "the file must not be written to"
    assert list(tmp_path.glob(PROBE_GLOB)) == [], "no probe may remain in the temp root"


def test_a_root_under_a_regular_file_cannot_be_created(app_settings, tmp_path):
    """The parent of the root is a file, so ``mkdir`` cannot even reach the root."""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory\n", encoding="utf-8")
    storage = blocker / "nested" / "storage"

    with pytest.raises(ValueError) as caught:
        create_app(_settings(app_settings, storage))

    message = str(caught.value)
    assert "cannot be created" in message, message
    assert str(storage) in message, message
    assert "errno=" in message, message


def test_an_unwritable_parent_cannot_grow_a_new_root(app_settings, tmp_path):
    """No permission to create the root at all: still a refusal, not a silent skip."""
    parent = tmp_path / "locked-parent"
    parent.mkdir()
    storage = parent / "storage"
    if _running_as_root():
        pytest.skip("running as root: directory permissions cannot block this process")

    parent.chmod(READ_ONLY)
    try:
        with pytest.raises(ValueError) as caught:
            create_app(_settings(app_settings, storage))
    finally:
        parent.chmod(RESTORED)
    message = str(caught.value)
    assert "cannot be created" in message, message
    assert str(storage) in message, message


def test_an_existing_but_unwritable_root_refuses_to_start(app_settings, tmp_path):
    """The directory is there but read-only, so the probe cannot be written."""
    root = tmp_path / "locked-storage"
    root.mkdir()
    if _running_as_root():
        pytest.skip("running as root: directory permissions cannot block this process")

    root.chmod(READ_ONLY)
    try:
        with pytest.raises(ValueError) as caught:
            create_app(_settings(app_settings, root))
    finally:
        root.chmod(RESTORED)

    message = str(caught.value)
    assert "not usable" in message, message
    assert str(root) in message, message
    assert "not_writable" in message, message
    assert _leftovers(root) == [], "a refused start leaves no probe file behind"


def test_a_root_outside_the_demo_root_is_refused(app_settings, tmp_path, monkeypatch):
    """When ``DEMO_ROOT`` is set the start-up guard may not create paths outside it."""
    demo_root = tmp_path / "demo-root"
    demo_root.mkdir()
    monkeypatch.setenv("DEMO_ROOT", str(demo_root))
    storage = tmp_path / "outside" / "storage"

    with pytest.raises(ValueError) as caught:
        create_app(_settings(app_settings, storage))

    assert "escapes DEMO_ROOT" in str(caught.value)
    assert not storage.parent.exists(), "nothing outside the demo scope may be created"


def test_a_failed_probe_cleanup_is_not_swallowed(app_settings, monkeypatch):
    """The probe cannot be deleted: the start-up must fail instead of staying silent."""

    def refuse_unlink(self, *args: object, **kwargs: object) -> None:
        raise OSError(1, "probe cleanup refused")

    monkeypatch.setattr(Path, "unlink", refuse_unlink)

    with pytest.raises(ValueError) as caught:
        create_app(app_settings)
    assert "probe_not_removed" in str(caught.value)


# -- A/B boundary: the probes are the same evidence, the policies are not ------------


def test_the_runtime_probe_reports_without_creating_anything(tmp_path):
    """Branch B only observes: a missing root stays missing and is reported as such."""
    missing = tmp_path / "never-created"

    assert probe_storage_status(missing) == "not_ready:missing"
    assert not missing.exists(), "the runtime probe must never repair the root"


def test_the_runtime_probe_names_a_file_root(tmp_path):
    """The same root that refuses the start also reports ``not_a_directory`` later."""
    root = tmp_path / "turned-into-a-file"
    body = "nope\n"
    root.write_text(body, encoding="utf-8")

    status = probe_storage_status(root)

    assert status == "not_ready:not_a_directory"
    assert root.read_text(encoding="utf-8") == body, "probing must not touch the file"


# -- B: the app listens and answers with the real state ------------------------------


def test_readyz_is_503_when_the_storage_root_stops_being_a_directory(app_settings, tmp_path):
    """Live root replaced by a file after start: 503 + real reason, liveness still 200."""
    app = create_app(app_settings)
    degraded = tmp_path / "now-a-file"
    degraded.write_text("not a directory any more\n", encoding="utf-8")
    # A *real* checker pointing at the degraded path — not a stub returning a canned value.
    app.state.storage_checker = functools.partial(probe_storage_status, degraded)

    with _client(app) as client:
        ready = client.get("/readyz")

    assert ready.status_code == 503, ready.text
    body = ready.json()
    assert body["status"] == "not_ready"
    assert body["scope"] == "application_skeleton"
    storage = body["integrations"]["storage"]
    assert storage != "ready"
    assert storage == "not_ready:not_a_directory", storage
    assert body["integrations"]["database"] == "ready"


def test_readyz_stays_503_on_every_call_while_the_root_is_unusable(app_settings, tmp_path):
    """The answer is re-probed per request, so it cannot be cached into a green 200."""
    app = create_app(app_settings)
    root = Path(app_settings.storage_local_path)
    root.rmdir()
    root.write_text("gone\n", encoding="utf-8")

    with _client(app) as client:
        first = client.get("/readyz")
        second = client.get("/readyz")
        healthz = client.get("/healthz")

    assert first.status_code == 503
    assert second.status_code == 503
    assert healthz.status_code == 200
    assert second.json()["integrations"]["storage"] == "not_ready:not_a_directory"


def test_readyz_without_any_checker_reports_not_checked(app_settings):
    """No probe on ``app.state`` means no evidence — never a hard-coded ``ready``."""
    app = create_app(app_settings)
    del app.state.storage_checker

    with _client(app) as client:
        ready = client.get("/readyz")

    assert ready.status_code == 503
    assert ready.json()["integrations"]["storage"] == "not_checked"


# -- The healthy path: a real root really is ready, and stays clean -------------------


def test_a_real_storage_root_starts_and_reports_ready(api_client, app_settings):
    """Branch A lets it start, branch B re-probes it: 200 and ``storage=ready``."""
    root = Path(app_settings.storage_local_path)

    ready = api_client.get("/readyz")

    assert ready.status_code == 200, ready.text
    body = ready.json()
    assert body["status"] == "ready"
    assert body["integrations"]["storage"] == "ready"
    assert root.is_dir(), "the start-up verdict must rest on a directory that exists"
    assert api_client.get("/healthz").status_code == 200


def test_repeated_readiness_probes_leave_no_probe_files(api_client, app_settings):
    """Every probe cleans up after itself, however many times /readyz is asked."""
    root = Path(app_settings.storage_local_path)

    for _ in range(3):
        assert api_client.get("/readyz").status_code == 200

    assert _leftovers(root) == []
    assert sorted(path.name for path in root.iterdir()) == []
