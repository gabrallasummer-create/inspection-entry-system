import gzip
import logging
import re
import traceback
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256

import httpx2
import pytest

from src.infrastructure.storage.local_storage import LocalObjectStorage
from src.infrastructure.storage.protocol import ObjectStorage, PathEscapeError
from src.infrastructure.storage.s3_storage import (
    S3ErrorCode,
    S3Storage,
    S3StorageError,
    _authorization,
)

SECRET = "mock-only-secret-access-key"
FIXED_TIME = datetime(2013, 5, 24, tzinfo=UTC)


def _storage(handler, **overrides):
    options = {
        "endpoint_url": "http://minio:9000",
        "bucket": "inspection",
        "access_key_id": "mock-access-key",
        "secret_access_key": SECRET,
        "timeout": 1.25,
        "now": lambda: FIXED_TIME,
        **overrides,
    }
    return S3Storage(transport=httpx2.MockTransport(handler), **options)


def test_signing_matches_published_aws_get_object_vector():
    # Public example credentials and expected digest from the AWS SigV4 S3 GET Object example.
    # https://docs.aws.amazon.com/AmazonS3/latest/developerguide/sig-v4-header-based-auth.html
    auth = _authorization(
        "GET",
        "/test.txt",
        {
            "host": "examplebucket.s3.amazonaws.com",
            "range": "bytes=0-9",
            "x-amz-content-sha256": sha256(b"").hexdigest(),
            "x-amz-date": "20130524T000000Z",
        },
        access_key_id="AKIAIOSFODNN7EXAMPLE",
        secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        region="us-east-1",
    )
    assert auth.endswith(
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )


def test_path_style_signed_put_get_delete_and_head():
    requests = []
    key = "batch-1/原 图+#%2F.bin"
    object_path = b"/inspection/batch-1/%E5%8E%9F%20%E5%9B%BE%2B%23%252F.bin"
    current = b""

    def handler(request):
        nonlocal current
        requests.append(request)
        if request.method == "PUT":
            current = request.content
            return httpx2.Response(200)
        if request.method == "GET":
            return httpx2.Response(200, content=current)
        if request.method == "DELETE":
            current = b""
            return httpx2.Response(204)
        return httpx2.Response(200)

    with closing(_storage(handler)) as backend:
        storage: ObjectStorage = backend
        storage.put_bytes(key, b"\x00\xff\x80")
        assert storage.get_bytes(key) == b"\x00\xff\x80"
        storage.put_bytes(key, b"replacement")
        assert storage.get_bytes(key) == b"replacement"
        storage.delete(key)
        storage.probe_health()

    assert current == b""
    assert [(r.method, r.url.raw_path) for r in requests] == [
        ("PUT", object_path),
        ("GET", object_path),
        ("PUT", object_path),
        ("GET", object_path),
        ("DELETE", object_path),
        ("HEAD", b"/inspection"),
    ]
    for req in requests:
        assert req.headers["host"] == "minio:9000"
        assert req.headers["x-amz-date"] == "20130524T000000Z"
        assert req.headers["x-amz-content-sha256"] == sha256(req.content).hexdigest()
        assert re.fullmatch(
            r"AWS4-HMAC-SHA256 Credential=mock-access-key/20130524/us-east-1/s3/aws4_request, "
            r"SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature=[0-9a-f]{64}",
            req.headers["authorization"],
        )
        assert req.extensions["timeout"] == dict.fromkeys(
            ["connect", "read", "write", "pool"], 1.25
        )
        assert SECRET not in str(req.headers)
    assert requests[0].headers["authorization"] != requests[2].headers["authorization"]


def test_download_preserves_raw_object_bytes_with_content_encoding():
    payload = gzip.compress(b"stored payload")
    with closing(
        _storage(
            lambda _: httpx2.Response(
                200, headers={"Content-Encoding": "gzip"}, stream=httpx2.ByteStream(payload)
            )
        )
    ) as storage:
        assert storage.get_bytes("sample") == payload


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (403, S3ErrorCode.ACCESS_DENIED),
        (404, S3ErrorCode.NOT_FOUND),
        (503, S3ErrorCode.SERVER_ERROR),
        (307, S3ErrorCode.UNEXPECTED_STATUS),
        (206, S3ErrorCode.UNEXPECTED_STATUS),
    ],
)
def test_classifies_http_status_without_following_redirect_or_leaking_secret(caplog, status, code):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx2.Response(
            status,
            content=SECRET.encode(),
            headers={"Location": f"http://other.invalid/{SECRET}"},
            extensions={"reason_phrase": SECRET.encode()},
        )

    with (
        caplog.at_level(logging.DEBUG),
        closing(_storage(handler)) as storage,
        pytest.raises(S3StorageError) as caught,
    ):
        storage.get_bytes("sample")

    assert len(requests) == 1
    assert caught.value.code is code
    assert caught.value.status_code == status
    assert SECRET not in str(caught.value)
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    ("error_type", "code"),
    [
        (httpx2.ConnectTimeout, S3ErrorCode.TIMEOUT),
        (httpx2.ReadTimeout, S3ErrorCode.TIMEOUT),
        (httpx2.WriteTimeout, S3ErrorCode.TIMEOUT),
        (httpx2.PoolTimeout, S3ErrorCode.TIMEOUT),
        (httpx2.ConnectError, S3ErrorCode.TRANSPORT_ERROR),
        (RuntimeError, S3ErrorCode.TRANSPORT_ERROR),
    ],
)
def test_transport_failure_has_no_secret_or_exception_chain(caplog, error_type, code):
    def handler(_):
        raise error_type(SECRET)

    with (
        caplog.at_level(logging.DEBUG),
        closing(_storage(handler)) as storage,
        pytest.raises(S3StorageError) as caught,
    ):
        storage.probe_health()

    assert caught.value.code is code
    assert caught.value.status_code is None
    assert caught.value.__context__ is None
    assert SECRET not in "".join(traceback.format_exception(caught.value))
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    "key",
    [
        "",
        "/abs",
        "nested/../out",
        "..",
        ".",
        "dir//file",
        "dir/",
        "a\\b",
        "C:drive",
        "a\n",
        "a\x00",
        "a\x85",
    ],
)
def test_unsafe_keys_refused_by_both_adapters_without_io(tmp_path, key):
    requests = []
    with closing(_storage(requests.append)) as remote:
        for storage in (remote, LocalObjectStorage(tmp_path)):
            with pytest.raises(PathEscapeError):
                storage.put_bytes(key, b"data")
            with pytest.raises(PathEscapeError):
                storage.get_bytes(key)
            with pytest.raises(PathEscapeError):
                storage.delete(key)
    assert not requests
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_invalid_timeouts_refused(timeout):
    with pytest.raises(ValueError, match="positive and finite"):
        _storage(lambda _: httpx2.Response(200), timeout=timeout)


@pytest.mark.parametrize(
    "url",
    [
        f"http://user:{SECRET}@minio:9000",
        f"http://minio:9000/?{SECRET}",
        f"http://minio:9000/{SECRET}",
        "http://minio:65536",
        "ftp://minio:9000",
    ],
)
def test_invalid_endpoint_rejected_without_echoing_value(url):
    with pytest.raises(ValueError, match=r"HTTP\(S\) origin") as caught:
        _storage(lambda _: httpx2.Response(200), endpoint_url=url)
    assert SECRET not in "".join(traceback.format_exception(caught.value))


def test_local_object_operations_use_dedicated_root_and_refuse_symlinks(tmp_path):
    root = tmp_path / "objects"
    storage: ObjectStorage = LocalObjectStorage(root)
    with pytest.raises(FileNotFoundError):
        storage.probe_health()
    assert not root.exists()
    storage.put_bytes("nested/key", b"initial")
    storage.put_bytes("nested/key", b"new")
    storage.probe_health()
    assert storage.get_bytes("nested/key") == b"new"
    storage.delete("nested/key")
    storage.delete("nested/key")
    with pytest.raises(FileNotFoundError):
        storage.get_bytes("nested/key")
    outside = tmp_path / "outside"
    outside.write_bytes(b"outside")
    (root / "link").symlink_to(outside)
    with pytest.raises(PathEscapeError):
        storage.put_bytes("link", b"replacement")
    assert outside.read_bytes() == b"outside"
