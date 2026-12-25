"""Path-style S3 byte storage with SigV4 and a synchronous HTTP transport."""

import re
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from hmac import digest
from math import isfinite
from urllib.parse import quote, urlsplit

import httpx2

from src.infrastructure.storage.protocol import ObjectStorage, StorageError, validate_object_key

_ALGORITHM = "AWS4-HMAC-SHA256"


class S3ErrorCode(StrEnum):
    ACCESS_DENIED = "access_denied"
    NOT_FOUND = "not_found"
    SERVER_ERROR = "server_error"
    TIMEOUT = "timeout"
    TRANSPORT_ERROR = "transport_error"
    UNEXPECTED_STATUS = "unexpected_status"


class S3StorageError(StorageError):
    """Safe diagnostics for a failed request."""

    def __init__(self, code: S3ErrorCode, status_code: int | None = None) -> None:
        self.code = code
        self.status_code = status_code
        status = f" (HTTP {status_code})" if status_code is not None else ""
        super().__init__(f"S3 {code}{status}")


def _status_error(status: int) -> S3StorageError:
    if status in {401, 403}:
        code = S3ErrorCode.ACCESS_DENIED
    elif status == 404:
        code = S3ErrorCode.NOT_FOUND
    elif 500 <= status < 600:
        code = S3ErrorCode.SERVER_ERROR
    else:
        code = S3ErrorCode.UNEXPECTED_STATUS
    return S3StorageError(code, status)


def _endpoint(value: str) -> httpx2.URL:
    try:
        parts = urlsplit(value)
        if (
            parts.scheme in {"http", "https"}
            and parts.hostname
            and parts.username is None
            and (parts.port is None or parts.port > 0)
            and parts.path in {"", "/"}
            and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
            and not any(char in value for char in "?#\\")
        ):
            return httpx2.URL(value)
    except (ValueError, httpx2.InvalidURL):
        pass
    raise ValueError("S3 endpoint must be an HTTP(S) origin")


def _authorization(
    method: str,
    path: str,
    headers: dict[str, str],
    *,
    region: str,
    access_key_id: str,
    secret_access_key: str,
) -> str:
    names = sorted(headers)
    signed_headers = ";".join(names)
    canonical_headers = "".join(f"{name}:{headers[name]}\n" for name in names)
    canonical = "\n".join(
        (method, path, "", canonical_headers, signed_headers, headers["x-amz-content-sha256"])
    )
    timestamp = headers["x-amz-date"]
    date = timestamp[:8]
    scope = f"{date}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        (_ALGORITHM, timestamp, scope, sha256(canonical.encode()).hexdigest())
    )
    signing_key = ("AWS4" + secret_access_key).encode()
    for component in (date, region, "s3", "aws4_request"):
        signing_key = digest(signing_key, component.encode(), "sha256")
    signature = digest(signing_key, string_to_sign.encode(), "sha256").hex()
    return (
        f"{_ALGORITHM} Credential={access_key_id}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )


class S3Storage(ObjectStorage):
    """Caller-owned storage adapter. Close it when the transport is no longer needed."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        region: str = "us-east-1",
        timeout: float = 5.0,
        transport: httpx2.BaseTransport | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._endpoint = _endpoint(endpoint_url)
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket) or ".." in bucket:
            raise ValueError("invalid S3 bucket")
        if not re.fullmatch(r"[a-z0-9-]+", region):
            raise ValueError("invalid S3 region")
        if (
            not re.fullmatch(r"[A-Za-z0-9_.-]+", access_key_id)
            or not secret_access_key
            or not secret_access_key.isascii()
        ):
            raise ValueError("invalid S3 credentials")
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("S3 timeout must be positive and finite")

        self._bucket_path = "/" + bucket
        self._region = region
        self._access_key_id = access_key_id
        self._secret_access_key = secret_access_key
        self._timeout = httpx2.Timeout(timeout)
        self._transport = (
            transport if transport is not None else httpx2.HTTPTransport(trust_env=False, retries=0)
        )
        self._now = now

    def _object_path(self, key: str) -> str:
        validate_object_key(key)
        return self._bucket_path + "/" + quote(key, safe="/")

    def _request(self, method: str, path: str, expected_status: int, data: bytes = b"") -> bytes:
        now = datetime.now(UTC) if self._now is None else self._now().astimezone(UTC)
        headers = {
            "host": self._endpoint.netloc.decode("ascii"),
            "x-amz-content-sha256": sha256(data).hexdigest(),
            "x-amz-date": now.strftime("%Y%m%dT%H%M%SZ"),
        }
        headers["authorization"] = _authorization(
            method,
            path,
            headers,
            region=self._region,
            access_key_id=self._access_key_id,
            secret_access_key=self._secret_access_key,
        )
        request = httpx2.Request(
            method,
            self._endpoint.copy_with(raw_path=path.encode("ascii")),
            headers=headers,
            content=data,
            extensions={"timeout": self._timeout.as_dict()},
        )
        # Send exactly once. Use the transport directly to keep response metadata and
        # request URLs out of HTTP client logs, and to avoid redirect/cookie handling.
        try:
            response = self._transport.handle_request(request)
            try:
                if response.status_code != expected_status:
                    error = _status_error(response.status_code)
                elif method == "GET":
                    # S3 Content-Encoding can describe the object itself. Preserve wire bytes.
                    return (
                        response.content
                        if response.is_stream_consumed
                        else b"".join(response.iter_raw())
                    )
                else:
                    return b""
            finally:
                response.close()
        except httpx2.TimeoutException:
            error = S3StorageError(S3ErrorCode.TIMEOUT)
        except Exception:
            # An injected transport can raise errors containing raw request/response details.
            error = S3StorageError(S3ErrorCode.TRANSPORT_ERROR)
        raise error

    def put_bytes(self, key: str, data: bytes) -> None:
        self._request("PUT", self._object_path(key), 200, data)

    def get_bytes(self, key: str) -> bytes:
        return self._request("GET", self._object_path(key), 200)

    def delete(self, key: str) -> None:
        self._request("DELETE", self._object_path(key), 204)

    def probe_health(self) -> None:
        self._request("HEAD", self._bucket_path, 200)

    def close(self) -> None:
        self._transport.close()
