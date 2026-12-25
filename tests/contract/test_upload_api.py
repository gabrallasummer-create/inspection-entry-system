"""A3-T01…T10 / T20 / T21 / T27…T29: the upload entry contract (scope §4, §5.1, §5.9).

The entry takes ``application/json`` (never multipart) and refuses an unregistered page
**before** ``IngestionService.ingest`` is ever called, so a refused bundle leaves the
database and the storage root untouched. Every refusal in this file is therefore asserted
twice: on the HTTP shape *and* on "nothing was written".
"""

import asyncio
import base64
from pathlib import Path

import pytest
from conftest import authenticated_client
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request

from src.api import uploads as uploads_module
from src.api.errors import ApiError
from src.infrastructure.db.extraction_tables import ScanBatch
from src.infrastructure.ocr.synthetic_pages import page_bytes
from tests.conftest import seed_synthetic_model

DETECTION_DATE = "2026-01-15"
OTHER_DATE = "2026-02-20"

PAGE_1 = "SYNTHETIC-PAGE-1"
PAGE_2 = "SYNTHETIC-PAGE-2"

UPLOADS_URL = "/api/v1/uploads"


# -- helpers ------------------------------------------------------------------------


def _b64(key: str) -> str:
    return base64.b64encode(page_bytes(key)).decode("ascii")


def _page(key: str = PAGE_1, file_name: str | None = None, **extra: object) -> dict[str, object]:
    item: dict[str, object] = {
        "file_name": file_name or f"{key.lower()}.png",
        "data_base64": _b64(key),
    }
    item.update(extra)
    return item


def _post(client, *, detection_date: str | None = DETECTION_DATE, pages=None, **extra: object):
    payload: dict[str, object] = {}
    if detection_date is not None:
        payload["detection_date"] = detection_date
    payload["pages"] = [_page()] if pages is None else list(pages)
    payload.update(extra)
    return client.post(UPLOADS_URL, json=payload)


def _batch_count(factory: sessionmaker[Session]) -> int:
    with factory() as session:
        return int(session.scalar(select(func.count()).select_from(ScanBatch)) or 0)


def _batch_ids(factory: sessionmaker[Session]) -> set[str]:
    with factory() as session:
        return set(session.scalars(select(ScanBatch.id)).all())


def _storage_files(root: Path) -> set[str]:
    if not root.exists():
        return set()
    return {str(path.relative_to(root)) for path in root.rglob("*") if path.is_file()}


class _Refused:
    """Snapshot of the two places a refused upload must not have touched."""

    def __init__(self, factory: sessionmaker[Session], storage: Path) -> None:
        self.batches = _batch_ids(factory)
        self.count = _batch_count(factory)
        self.files = _storage_files(storage)

    def assert_untouched(self, factory: sessionmaker[Session], storage: Path) -> None:
        assert _batch_ids(factory) == self.batches, "a batch row was written"
        assert _batch_count(factory) == self.count
        assert _storage_files(storage) == self.files, "a file was written"


def _refused(factory: sessionmaker[Session], storage: Path) -> _Refused:
    return _Refused(factory, storage)


# -- A3-T01 -------------------------------------------------------------------------


def test_t01_upload_of_one_registered_page_returns_201(api_client, demo_factory, app_settings):
    seed_synthetic_model(demo_factory, templates=("field_1", "field_2", "field_3"))

    response = _post(api_client)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["batch_id"]
    assert body["batch_trace_id"], "the stable batch trace must come back"
    assert body["request_trace_id"] == response.headers["x-trace-id"]
    assert body["status"]
    assert body["reused"] is False
    assert body["conflict"] is False
    assert body["synthetic"] is True
    assert body["pages"][0]["page_no"] == 1
    # §5.1 hard constraint: the ownership token never leaves the server.
    assert "attempt_token" not in response.text
    assert "storage_prefix" not in response.text


# -- A3-T02 -------------------------------------------------------------------------


def test_t02_same_content_same_date_is_reused(api_client, demo_factory, app_settings):
    first = _post(api_client)
    assert first.status_code == 201, first.text
    assert _batch_count(demo_factory) == 1

    second = _post(api_client)

    assert second.status_code == 200, second.text
    body = second.json()
    assert body["reused"] is True
    assert body["existing_batch_id"], "a reuse must name the batch it reused"
    assert body["batch_id"] == first.json()["batch_id"]
    # Reuse never creates a second control row.
    assert _batch_count(demo_factory) == 1


# -- A3-T03 -------------------------------------------------------------------------


def test_t03_same_content_other_date_conflicts_and_writes_nothing(
    api_client, demo_factory, app_settings
):
    first = _post(api_client, detection_date=DETECTION_DATE)
    assert first.status_code == 201, first.text
    before = _refused(demo_factory, Path(app_settings.storage_local_path))

    conflicted = _post(api_client, detection_date=OTHER_DATE)

    assert conflicted.status_code == 409, conflicted.text
    body = conflicted.json()
    assert body["code"] == "CONFLICT_DUPLICATE_CONTENT_CONTEXT"
    assert body["conflict_reason"] == "duplicate_content_context_conflict"
    assert body["existing_detection_date"] == DETECTION_DATE
    assert body["requested_detection_date"] == OTHER_DATE
    assert body["existing_batch_id"] == first.json()["batch_id"]
    before.assert_untouched(demo_factory, Path(app_settings.storage_local_path))


# -- A3-T04 -------------------------------------------------------------------------


def test_t04_real_pdf_is_refused_without_any_pagination(api_client, demo_factory, app_settings):
    before = _refused(demo_factory, Path(app_settings.storage_local_path))
    pdf = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n%%EOF\n"

    response = _post(
        api_client,
        pages=[{"file_name": "real.pdf", "data_base64": base64.b64encode(pdf).decode("ascii")}],
    )

    assert response.status_code == 415, response.text
    # "不假分页": no row and no file means nothing was split into pages.
    before.assert_untouched(demo_factory, Path(app_settings.storage_local_path))


def test_t04_pdf_refusal_names_pdf_pagination(api_client):
    """A3-T04 also demands the stable code + detail of §4.3 / §5.8."""
    pdf = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n%%EOF\n"

    response = _post(
        api_client,
        pages=[{"file_name": "real.pdf", "data_base64": base64.b64encode(pdf).decode("ascii")}],
    )

    assert response.status_code == 415
    assert response.json()["code"] == "UNSUPPORTED_INPUT"
    assert response.json()["detail"] == "pdf_pagination"


# -- A3-T05 -------------------------------------------------------------------------


def test_t05_unsupported_type_is_refused_with_415(api_client, demo_factory, app_settings):
    before = _refused(demo_factory, Path(app_settings.storage_local_path))
    blob = base64.b64encode(b"\x49\x49\x2a\x00not-a-registered-page").decode("ascii")

    response = _post(api_client, pages=[{"file_name": "scan.tif", "data_base64": blob}])

    assert response.status_code == 415, response.text
    before.assert_untouched(demo_factory, Path(app_settings.storage_local_path))


# -- A3-T06 / A3-T28 ----------------------------------------------------------------


def test_t06_empty_page_list_is_400_upload_empty(api_client, demo_factory, app_settings):
    before = _refused(demo_factory, Path(app_settings.storage_local_path))

    response = _post(api_client, pages=[])

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "UPLOAD_EMPTY"
    before.assert_untouched(demo_factory, Path(app_settings.storage_local_path))


def test_t28_empty_page_bytes_rejects_the_whole_bundle(api_client, demo_factory, app_settings):
    before = _refused(demo_factory, Path(app_settings.storage_local_path))

    response = _post(
        api_client,
        pages=[_page(PAGE_1), {"file_name": "blank.png", "data_base64": ""}],
    )

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "EMPTY_PAGE"
    before.assert_untouched(demo_factory, Path(app_settings.storage_local_path))


# -- A3-T07 -------------------------------------------------------------------------


def test_t07_more_than_two_hundred_pages_is_413(api_client, demo_factory, app_settings):
    before = _refused(demo_factory, Path(app_settings.storage_local_path))

    response = _post(api_client, pages=[_page(PAGE_1) for _ in range(201)])

    assert response.status_code == 413, response.text
    assert response.json()["code"] == "PAGE_COUNT_EXCEEDED"
    before.assert_untouched(demo_factory, Path(app_settings.storage_local_path))


# -- A3-T08 -------------------------------------------------------------------------


def test_t08_bundle_ceiling_counts_the_whole_bundle_not_one_page(
    api_client, demo_factory, app_settings, monkeypatch
):
    """The ceiling is the *sum* of the decoded pages (§4.2), not a per-page limit.

    The real ceiling is asserted to be the frozen 50,000,000; the limit is then scaled
    down so the "bundle vs. single page" semantics can be exercised without allocating
    tens of megabytes.
    """
    assert uploads_module.DECODED_BUNDLE_LIMIT == 50_000_000
    size_1 = len(page_bytes(PAGE_1))
    size_2 = len(page_bytes(PAGE_2))
    monkeypatch.setattr(uploads_module, "DECODED_BUNDLE_LIMIT", max(size_1, size_2))

    single = _post(api_client, pages=[_page(PAGE_1)])
    assert single.status_code == 201, single.text  # one page fits

    bundled = _post(api_client, pages=[_page(PAGE_1), _page(PAGE_2)])

    assert bundled.status_code == 413, bundled.text
    assert bundled.json()["code"] == "FILE_TOO_LARGE"


# -- A3-T09 / A3-T10 ----------------------------------------------------------------


def test_t09_missing_detection_date_is_refused_and_never_defaults_to_today(
    api_client, demo_factory, app_settings
):
    before = _refused(demo_factory, Path(app_settings.storage_local_path))

    response = _post(api_client, detection_date=None)

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "DETECTION_DATE_REQUIRED"
    # A missing date must never be replaced by today's date or the upload time.
    assert _batch_count(demo_factory) == 0
    before.assert_untouched(demo_factory, Path(app_settings.storage_local_path))


@pytest.mark.parametrize("value", ["2026-13-01", "15/01/2026", "tomorrow", "2026-01-15T00:00:00"])
def test_t10_malformed_detection_date_is_400(api_client, value):
    response = _post(api_client, detection_date=value)

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "DETECTION_DATE_INVALID"


# -- A3-T20 / A3-T21 ----------------------------------------------------------------


def test_t20_unregistered_page_is_refused_before_ingest(api_client, demo_factory, app_settings):
    before = _refused(demo_factory, Path(app_settings.storage_local_path))

    response = _post(
        api_client,
        pages=[
            {
                "file_name": "phone-photo.png",
                "data_base64": base64.b64encode(b"definitely not registered").decode("ascii"),
            }
        ],
    )

    assert response.status_code == 415, response.text
    assert response.json()["code"] == "SYNTHETIC_FIXTURE_REQUIRED"
    before.assert_untouched(demo_factory, Path(app_settings.storage_local_path))


def test_t21_mixed_bundle_is_refused_as_a_whole(api_client, demo_factory, app_settings):
    before = _refused(demo_factory, Path(app_settings.storage_local_path))

    response = _post(
        api_client,
        pages=[
            _page(PAGE_1),
            {
                "file_name": "interloper.png",
                "data_base64": base64.b64encode(b"random bytes").decode("ascii"),
            },
        ],
    )

    assert response.status_code == 415, response.text
    assert response.json()["code"] == "SYNTHETIC_FIXTURE_REQUIRED"
    # Not "only the offending page was skipped": the whole bundle is rejected.
    before.assert_untouched(demo_factory, Path(app_settings.storage_local_path))


# -- A3-T27 -------------------------------------------------------------------------


def test_t27_invalid_base64_is_400(api_client, demo_factory, app_settings):
    before = _refused(demo_factory, Path(app_settings.storage_local_path))

    response = _post(api_client, pages=[{"file_name": "broken.png", "data_base64": "not*base64!"}])

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "INVALID_BASE64"
    before.assert_untouched(demo_factory, Path(app_settings.storage_local_path))


# -- A3-T29 -------------------------------------------------------------------------


def test_t29_route_is_assembled_without_multipart(api_client):
    """There is no multipart parser in this unit, and none is needed."""
    response = api_client.post(
        UPLOADS_URL,
        content=b"--boundary\r\nContent-Disposition: form-data\r\n\r\n",
        headers={"content-type": "multipart/form-data"},
    )

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "INVALID_PAYLOAD"
    assert "multipart" not in response.text.lower()


def _streaming_scope() -> dict[str, object]:
    """An ASGI scope with a Host but **no** ``content-length`` header at all."""
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": UPLOADS_URL,
        "raw_path": UPLOADS_URL.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"127.0.0.1:8000")],
        "client": ("127.0.0.1", 55999),
        "server": ("127.0.0.1", 8000),
        "state": {},
    }


def _chunked_receive(chunks: list[bytes]):
    """Yield ``chunks`` as a chunked (``more_body``) request; the last one closes it."""
    pending = list(chunks)

    async def receive() -> dict[str, object]:
        body = pending.pop(0)
        return {"type": "http.request", "body": body, "more_body": bool(pending)}

    return receive


def test_t29_limiting_never_reads_content_length():
    """A body that arrives without any ``Content-Length`` is still cut off (§4.2)."""
    headers = {key.decode(): value for key, value in _streaming_scope()["headers"]}  # type: ignore[index]
    assert "content-length" not in {name.lower() for name in headers}

    request = Request(_streaming_scope(), _chunked_receive([b"x" * 1024 for _ in range(16)]))  # type: ignore[arg-type]

    with pytest.raises(ApiError) as raised:
        asyncio.run(uploads_module._read_limited_body(request, 4096))

    assert raised.value.status == 413
    assert raised.value.payload.code == "REQUEST_BODY_TOO_LARGE"


def test_t29_oversized_body_over_http_is_413(app_settings, monkeypatch):
    monkeypatch.setattr(uploads_module, "RAW_BODY_LIMIT", 4096)
    with authenticated_client(app_settings) as client:
        response = client.post(UPLOADS_URL, content=b"x" * 8192)

    assert response.status_code == 413, response.text
    assert response.json()["code"] == "REQUEST_BODY_TOO_LARGE"


# -- server-owned fields (§4.4) -----------------------------------------------------


@pytest.mark.parametrize(
    "field",
    ["uploaded_by", "declared_layout", "layout_hint", "skip_request", "slot_no"],
)
def test_client_supplied_trusted_bundle_fields_are_refused(api_client, demo_factory, field):
    response = _post(api_client, **{field: "attacker-supplied"})

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "UNKNOWN_TRUSTED_FIELD"
    # Refused, never silently adopted.
    assert _batch_count(demo_factory) == 0


@pytest.mark.parametrize("field", ["image_ref", "width", "height", "layout_hint", "dpi"])
def test_client_supplied_trusted_page_fields_are_refused(api_client, demo_factory, field):
    response = _post(api_client, pages=[_page(PAGE_1, **{field: 9999})])

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "UNKNOWN_TRUSTED_FIELD"
    assert _batch_count(demo_factory) == 0


def test_client_supplied_page_size_is_never_adopted(api_client, demo_factory):
    """The registry, not the caller, decides the geometry handed to the pipeline."""
    response = _post(api_client, pages=[_page(PAGE_1, width=99999, height=99999)])

    assert response.status_code == 400, response.text
    assert _batch_count(demo_factory) == 0
