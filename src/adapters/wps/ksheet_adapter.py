"""Offline-only adapter for the KDocs KSheet v1 records contract.

The endpoint shapes are intentionally exercised only with an injected
``httpx2.MockTransport``. Live API schema and write semantics remain unverified.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import cast
from urllib.parse import urlsplit

import httpx2

from src.adapters.wps.errors import ErrorCode, WpsIdentityError, WpsUsageError
from src.adapters.wps.identity import FileToken, LinkId
from src.adapters.wps.ports import (
    VIA_NATIVE_APPEND,
    Capability,
    Cell,
    Worksheet,
    WriteReceipt,
    require_capability,
)
from src.adapters.wps.ratelimit import TokenBucket


@dataclass(frozen=True)
class KSheetTargets:
    """Immutable file-to-sheet allowlist."""

    sheets_by_file: Mapping[str, frozenset[str]]

    def __post_init__(self) -> None:
        if not self.sheets_by_file:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "KSheet targets must not be empty")
        snapshot: dict[str, frozenset[str]] = {}
        for file_id, sheet_ids in self.sheets_by_file.items():
            if not isinstance(file_id, str) or not file_id.strip():
                raise WpsUsageError(ErrorCode.USAGE_ERROR, "file_id must not be empty")
            ids = frozenset(sheet_ids)
            if not ids or any(
                not isinstance(sheet_id, str) or not sheet_id.strip() for sheet_id in ids
            ):
                raise WpsUsageError(ErrorCode.USAGE_ERROR, "sheet_id targets must not be empty")
            snapshot[file_id] = ids
        object.__setattr__(self, "sheets_by_file", MappingProxyType(snapshot))

    def allows_file(self, file_id: str) -> bool:
        return file_id in self.sheets_by_file

    def allows_sheet(self, file_id: str, sheet_id: str) -> bool:
        return sheet_id in self.sheets_by_file.get(file_id, frozenset())


class KSheetAdapter:
    """KSheet adapter whose client is hard-limited to MockTransport."""

    def __init__(
        self,
        *,
        targets: KSheetTargets,
        client: httpx2.Client,
        base_url: str,
        limiter: TokenBucket,
        headers: Mapping[str, str],
        host_whitelist: frozenset[str] = frozenset({"developer.kdocs.cn"}),
        max_rows_per_call: int = 200,
    ) -> None:
        if not isinstance(getattr(client, "_transport", None), httpx2.MockTransport):
            raise WpsUsageError(
                ErrorCode.USAGE_ERROR, "KSheet offline adapter requires MockTransport"
            )
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.hostname not in host_whitelist:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "base_url must use an allowed HTTPS host")
        if not headers or any(
            not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
            for k, v in headers.items()
        ):
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "non-empty HTTP headers are required")
        if max_rows_per_call < 1:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "max_rows_per_call must be positive")
        if not isinstance(targets, KSheetTargets):
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "targets must be KSheetTargets")
        self._targets = targets
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._limiter = limiter
        self._headers = dict(headers)
        self._max_rows = max_rows_per_call

    def list_worksheets(self, file_id: str) -> tuple[Worksheet, ...]:
        self._validate_file(file_id)
        payload = self._request("GET", "/sheets", file_id)
        data = payload.get("data")
        items = data.get("sheets") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise WpsUsageError(ErrorCode.BAD_REQUEST, "KSheet response data.sheets must be a list")
        try:
            return tuple(
                Worksheet(sheet_id=str(item["sheet_id"]), name=str(item["name"]))
                for item in items
                if isinstance(item, dict)
            )
        except (KeyError, TypeError) as exc:
            raise WpsUsageError(ErrorCode.BAD_REQUEST, "invalid worksheet item") from exc

    def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple[Cell, ...]:
        self._validate_sheet(file_id, sheet_id)
        if not isinstance(locator, str) or not locator.strip():
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "locator must not be blank")
        require_capability("kdocs", "ksheet_v1", Capability.STABLE_ROW_LOCATE)
        payload = self._request(
            "GET", f"/sheets/{sheet_id}/records", file_id, params={"range": locator}
        )
        data = payload.get("data")
        records = data.get("records") if isinstance(data, dict) else None
        if not isinstance(records, list):
            raise WpsUsageError(
                ErrorCode.BAD_REQUEST, "KSheet response data.records must be a list"
            )
        return tuple(
            Cell(row=int(r["row"]), col=int(r["col"]), value=str(r.get("value", "")))
            for r in records
            if isinstance(r, dict)
        )

    def append_rows(
        self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        self._validate_sheet(file_id, sheet_id)
        normalized = self._validate_rows(rows)
        require_capability("kdocs", "ksheet_v1", Capability.ROW_APPEND)
        payload = self._request(
            "POST", f"/sheets/{sheet_id}/records", file_id, json_body={"records": normalized}
        )
        raw_data = payload.get("data")
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        return WriteReceipt(
            VIA_NATIVE_APPEND,
            sheet_id,
            str(data.get("target_locator", data.get("locator", "append"))),
            tuple(v for row in normalized for v in row),
            self._digest(normalized),
            self._optional_string(data.get("row_key")),
        )

    def update_rows(
        self, file_id: str, sheet_id: str, row_key: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        self._validate_sheet(file_id, sheet_id)
        if not isinstance(row_key, str) or not row_key.strip():
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "row_key must not be blank")
        normalized = self._validate_rows(rows)
        require_capability("kdocs", "ksheet_v1", Capability.UPDATE_BY_ROW_KEY)
        payload = self._request(
            "PATCH",
            f"/sheets/{sheet_id}/records/{row_key}",
            file_id,
            json_body={"records": normalized},
        )
        raw_data = payload.get("data")
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        return WriteReceipt(
            VIA_NATIVE_APPEND,
            sheet_id,
            str(data.get("target_locator", row_key)),
            tuple(v for row in normalized for v in row),
            self._digest(normalized),
            row_key,
        )

    def _validate_file(self, file_id: str) -> None:
        self._check_identity(file_id)
        if (
            not isinstance(file_id, str)
            or not file_id.strip()
            or not self._targets.allows_file(file_id)
        ):
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "file_id is not in the KSheet allowlist")

    def _validate_sheet(self, file_id: str, sheet_id: str) -> None:
        self._check_identity(file_id)
        if (
            not isinstance(file_id, str)
            or not file_id.strip()
            or not self._targets.allows_file(file_id)
        ):
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "file_id is not in the KSheet allowlist")
        if (
            not isinstance(sheet_id, str)
            or not sheet_id.strip()
            or not self._targets.allows_sheet(file_id, sheet_id)
        ):
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "sheet_id is not in the KSheet allowlist")

    @staticmethod
    def _check_identity(file_id: object) -> None:
        if isinstance(file_id, (LinkId, FileToken)):
            raise WpsIdentityError(
                ErrorCode.IDENTITY_TYPE_ERROR, f"file_id must not be {type(file_id).__name__}"
            )

    def _validate_rows(self, rows: Sequence[Sequence[str]]) -> list[list[str]]:
        normalized = [list(row) for row in rows]
        if not normalized or len(normalized) > self._max_rows or any(not row for row in normalized):
            raise WpsUsageError(
                ErrorCode.USAGE_ERROR, "rows must be non-empty and within max_rows_per_call"
            )
        if any(not isinstance(value, str) for row in normalized for value in row):
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "row values must be strings")
        return normalized

    def _request(
        self,
        method: str,
        path: str,
        file_id: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: object = None,
    ) -> dict[str, object]:
        self._limiter.acquire()
        url = f"{self._base_url}/api/v1/openapi/ksheet/{file_id}{path}"
        response = self._client.request(
            method, url, params=params, json=json_body, headers=self._headers
        )
        status = response.status_code
        if status in (401, 403, 429) or status >= 500 or status < 200 or status >= 300:
            code = (
                ErrorCode.AUTH_FAILED
                if status == 401
                else ErrorCode.PERMISSION_DENIED
                if status == 403
                else ErrorCode.RATE_LIMITED
                if status == 429
                else ErrorCode.SERVER_ERROR
                if status >= 500
                else ErrorCode.BAD_REQUEST
            )
            raise WpsUsageError(code, f"KSheet HTTP status {status}")
        try:
            body = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise WpsUsageError(ErrorCode.BAD_REQUEST, "KSheet response is not JSON") from exc
        if not isinstance(body, dict) or body.get("code") != 0:
            raise WpsUsageError(
                ErrorCode.BAD_REQUEST, "KSheet response must be an object with code 0"
            )
        return body

    @staticmethod
    def _digest(rows: list[list[str]]) -> str:
        encoded = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _optional_string(value: object) -> str | None:
        return value if isinstance(value, str) and value else None
