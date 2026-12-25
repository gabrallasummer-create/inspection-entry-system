"""Live WPS 365 ET workbook adapter for controlled append + readback verification.

Implements the frozen four-method ``SheetAdapter`` protocol (never provides
``overwrite``, ``clear``, or ``delete_rows``). Enforces explicit ``wps_mode='live'``,
registered ``file_id`` / ``sheet_id`` allowlist, HTTPS host/port policy, OFF-only
signing, client-side rate limiting, safe ``LiveHttpxBindingClient`` transport
guards, redacted ``__repr__``, and conservative ``possibly_delivered=True``
error classification on write failures.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx2

from src.adapters.wps.errors import (
    ErrorCode,
    TransportCode,
    WpsCapabilityUnverified,
    WpsSyncError,
    WpsTransportError,
    WpsUsageError,
)
from src.adapters.wps.et_http_policy import (
    SignatureState,
    TimeoutPolicy,
    build_signature_policy,
    validate_base_target,
)
from src.adapters.wps.et_http_transport import EvidenceCode, InjectedTransportError
from src.adapters.wps.live_http_client import LiveHttpxBindingClient
from src.adapters.wps.ports import (
    VIA_RANGE_WRITE,
    Cell,
    SyncStatus,
    Worksheet,
    WriteReceipt,
)
from src.adapters.wps.ratelimit import TokenBucket

__all__ = (
    "LiveEtWriteTarget",
    "LiveEtWriteAdapter",
    "build_live_et_write_adapter",
)

_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_POS_INT_STR = re.compile(r"^[1-9][0-9]{0,9}$")
_RECT_LOCATOR = re.compile(
    r"^([1-9][0-9]{0,9}):([1-9][0-9]{0,9}):([1-9][0-9]{0,9}):([1-9][0-9]{0,9})$"
)
_INDEX_LOCATOR = re.compile(r"^index:([1-9][0-9]{0,9})$")
_DEFAULT_TIMEOUT = TimeoutPolicy(connect=5.0, read=30.0, write=30.0, pool=5.0)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate json key")
        result[key] = value
    return result


def _strict_pos_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise WpsUsageError(ErrorCode.USAGE_ERROR, f"{label} 必须为正整数")
    return value


@dataclass(frozen=True, slots=True)
class LiveEtWriteTarget:
    """Explicitly allowlisted live WPS 365 ET sheet target and column mapping."""

    file_id: str
    sheet_id: str
    column_indices: tuple[int, ...]
    first_data_row: int = 2
    max_scan_rows: int = 1000

    def __post_init__(self) -> None:
        if not isinstance(self.file_id, str) or _SAFE_SEGMENT.fullmatch(self.file_id) is None:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "file_id 格式非法")
        if not isinstance(self.sheet_id, str) or _POS_INT_STR.fullmatch(self.sheet_id) is None:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "sheet_id 必须为正整数字符串")
        if not self.column_indices or len(set(self.column_indices)) != len(self.column_indices):
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "column_indices 必须非空且不重复")
        for col in self.column_indices:
            _strict_pos_int(col, "column_index")
        _strict_pos_int(self.first_data_row, "first_data_row")
        _strict_pos_int(self.max_scan_rows, "max_scan_rows")
        if self.first_data_row > self.max_scan_rows:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "first_data_row 不能大于 max_scan_rows")


class LiveEtWriteAdapter:
    """Live WPS 365 ET ``SheetAdapter`` (append + readback only; no update_rows)."""

    def __init__(
        self,
        *,
        wps_mode: str,
        targets: Sequence[LiveEtWriteTarget],
        token_provider: Callable[[], str],
        limiter: TokenBucket,
        base_url: str = "https://openapi.wps.cn",
        host_whitelist: frozenset[str] = frozenset({"openapi.wps.cn"}),
        allowed_ports: frozenset[int] = frozenset({443}),
        timeout: TimeoutPolicy | None = None,
        max_body_bytes: int = 1_048_576,
        max_rows_per_call: int = 50,
        signature_state: SignatureState = SignatureState.OFF,
        has_signer_capability: bool = False,
        client: httpx2.Client | None = None,
    ) -> None:
        if wps_mode != "live":
            raise WpsUsageError(
                ErrorCode.USAGE_ERROR,
                f"LiveEtWriteAdapter 仅接受 wps_mode='live'，实际 {wps_mode!r}",
            )
        if not callable(token_provider):
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "token_provider 必须可调用")
        if not targets:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "targets 白名单不能为空")
        _strict_pos_int(max_rows_per_call, "max_rows_per_call")
        _strict_pos_int(max_body_bytes, "max_body_bytes")
        validated_base = validate_base_target(base_url, host_whitelist, allowed_ports)
        build_signature_policy(signature_state, has_signer_capability)

        target_map: dict[tuple[str, str], LiveEtWriteTarget] = {}
        allowed_files: set[str] = set()
        for item in targets:
            if not isinstance(item, LiveEtWriteTarget):
                raise WpsUsageError(ErrorCode.USAGE_ERROR, "targets 元素必须是 LiveEtWriteTarget")
            key = (item.file_id, item.sheet_id)
            if key in target_map:
                raise WpsUsageError(ErrorCode.USAGE_ERROR, "targets 含重复 (file_id, sheet_id)")
            target_map[key] = item
            allowed_files.add(item.file_id)

        self._base_url = validated_base.raw.rstrip("/")
        self._targets = target_map
        self._allowed_files = frozenset(allowed_files)
        self._token_provider = token_provider
        self._limiter = limiter
        self._timeout = timeout if timeout is not None else _DEFAULT_TIMEOUT
        self._max_rows_per_call = max_rows_per_call
        self._binding = LiveHttpxBindingClient(client=client, max_body_bytes=max_body_bytes)

    def __repr__(self) -> str:
        return "LiveEtWriteAdapter(<redacted>)"

    def close(self) -> None:
        """Close the owned ``httpx2.Client`` if any (idempotent)."""
        self._binding.close()

    def _require_file(self, file_id: str) -> None:
        if file_id not in self._allowed_files:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "file_id 不在允许写入白名单内")

    def _require_target(self, file_id: str, sheet_id: str) -> LiveEtWriteTarget:
        target = self._targets.get((file_id, sheet_id))
        if target is None:
            raise WpsUsageError(ErrorCode.USAGE_ERROR, "(file_id, sheet_id) 不在允许写入白名单内")
        return target

    def _bearer_token(self) -> str:
        token = self._token_provider()
        if (
            not isinstance(token, str)
            or not token
            or len(token) > 16384
            or any(ord(c) <= 32 or ord(c) >= 127 for c in token)
        ):
            raise WpsSyncError(ErrorCode.AUTH_FAILED, "WPS access token 无效或缺失")
        return token

    def _transport_code(self, code: EvidenceCode) -> TransportCode:
        if code is EvidenceCode.TIMEOUT:
            return TransportCode.TIMEOUT
        if code is EvidenceCode.CONNECTION_REFUSED:
            return TransportCode.CONNECTION_REFUSED
        return TransportCode.SERVER_ERROR

    def _send_json(
        self,
        method: str,
        path: str,
        *,
        query: Sequence[tuple[str, str]] = (),
        payload: dict[str, Any] | None = None,
        is_write: bool = False,
    ) -> dict[str, Any]:
        token = self._bearer_token()
        self._limiter.acquire()
        headers = {"Authorization": f"Bearer {token}"}
        body: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            raw = self._binding.send(
                method,
                self._base_url + path,
                query=query,
                headers=headers,
                timeout=self._timeout,
                follow_redirects=False,
                body=body,
            )
        except InjectedTransportError as exc:
            raise WpsTransportError(
                self._transport_code(exc.evidence_code),
                possibly_delivered=True if is_write else exc.possibly_delivered,
                evidence=exc.evidence_code.value,
            ) from None
        finally:
            del token, headers

        if raw.status_code in (401, 403):
            raise WpsSyncError(
                ErrorCode.AUTH_FAILED if raw.status_code == 401 else ErrorCode.PERMISSION_DENIED,
                f"WPS HTTP {raw.status_code}",
            )
        if raw.status_code == 429:
            raise WpsTransportError(
                TransportCode.SERVER_ERROR,
                possibly_delivered=is_write,
                evidence="HTTP_429",
            )
        if raw.status_code >= 500 or raw.status_code != 200:
            raise WpsTransportError(
                TransportCode.SERVER_ERROR,
                possibly_delivered=is_write,
                evidence=f"HTTP_{raw.status_code}",
            )
        try:
            decoded = json.loads(raw.body.decode("utf-8"), object_pairs_hook=_unique_object)
        except Exception:
            raise WpsTransportError(
                TransportCode.SERVER_ERROR,
                possibly_delivered=is_write,
                evidence="INVALID_JSON",
            ) from None
        if not isinstance(decoded, dict):
            raise WpsTransportError(
                TransportCode.SERVER_ERROR,
                possibly_delivered=is_write,
                evidence="JSON_NOT_OBJECT",
            )
        if type(decoded.get("code")) is not int or decoded["code"] != 0:
            raw_code = decoded.get("code")
            code_tag = str(raw_code) if type(raw_code) is int else "INVALID"
            raise WpsTransportError(
                TransportCode.SERVER_ERROR,
                possibly_delivered=is_write,
                evidence=f"WPS_CODE_{code_tag}",
            )
        return decoded

    def list_worksheets(self, file_id: str) -> tuple[Worksheet, ...]:
        self._require_file(file_id)
        body = self._send_json("GET", f"/v7/sheets/{file_id}/worksheets", is_write=False)
        data = body.get("data")
        sheets = data.get("sheets") if isinstance(data, dict) else None
        if not isinstance(sheets, list):
            raise WpsTransportError(
                TransportCode.SERVER_ERROR,
                possibly_delivered=False,
                evidence="SHEETS_MISSING",
            )
        result: list[Worksheet] = []
        for item in sheets:
            if not isinstance(item, dict):
                continue
            sheet_id = item.get("sheet_id")
            name = item.get("name")
            if (
                isinstance(sheet_id, int)
                and not isinstance(sheet_id, bool)
                and isinstance(name, str)
            ):
                result.append(Worksheet(sheet_id=str(sheet_id), name=name))
        return tuple(result)

    def _parse_locator(self, target: LiveEtWriteTarget, locator: str) -> tuple[int, int, int, int]:
        min_col = min(target.column_indices)
        max_col = max(target.column_indices)
        if locator == "all":
            return target.first_data_row, target.max_scan_rows, min_col, max_col
        idx_match = _INDEX_LOCATOR.fullmatch(locator)
        if idx_match is not None:
            row_idx = int(idx_match.group(1))
            return row_idx, row_idx, min_col, max_col
        rect_match = _RECT_LOCATOR.fullmatch(locator)
        if rect_match is not None:
            row_from, row_to, col_from, col_to = (int(g) for g in rect_match.groups())
            if row_from <= row_to and col_from <= col_to:
                return row_from, row_to, col_from, col_to
        raise WpsUsageError(ErrorCode.USAGE_ERROR, f"不支持的 locator 格式: {locator!r}")

    def find_rows(self, file_id: str, sheet_id: str, locator: str) -> tuple[Cell, ...]:
        target = self._require_target(file_id, sheet_id)
        row_from, row_to, col_from, col_to = self._parse_locator(target, locator)
        body = self._send_json(
            "GET",
            f"/v7/sheets/{file_id}/worksheets/{sheet_id}/range_data",
            query=(
                ("row_from", str(row_from)),
                ("row_to", str(row_to)),
                ("col_from", str(col_from)),
                ("col_to", str(col_to)),
            ),
            is_write=False,
        )
        data = body.get("data")
        entries = data.get("range_data") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise WpsTransportError(
                TransportCode.SERVER_ERROR,
                possibly_delivered=False,
                evidence="RANGE_DATA_MISSING",
            )
        col_index_map = {col: idx for idx, col in enumerate(target.column_indices)}
        cells: list[Cell] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            r_from = entry.get("row_from")
            c_from = entry.get("col_from")
            if (
                isinstance(r_from, bool)
                or not isinstance(r_from, int)
                or isinstance(c_from, bool)
                or not isinstance(c_from, int)
            ):
                continue
            mapped_col = col_index_map.get(c_from)
            if mapped_col is None:
                continue
            raw_val = entry.get("original_cell_value")
            text_val = entry.get("cell_text")
            if isinstance(raw_val, str):
                value = raw_val
            elif isinstance(text_val, str):
                value = text_val
            else:
                value = ""
            display = text_val if isinstance(text_val, str) else None
            cells.append(Cell(row=r_from, col=mapped_col, value=value, display=display))
        return tuple(cells)

    def append_rows(
        self, file_id: str, sheet_id: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        target = self._require_target(file_id, sheet_id)
        if not rows or len(rows) > self._max_rows_per_call:
            raise WpsUsageError(
                ErrorCode.USAGE_ERROR,
                f"rows 数量必须介于 1..{self._max_rows_per_call}",
            )
        flat_values: list[str] = []
        for row in rows:
            if len(row) != len(target.column_indices):
                raise WpsUsageError(ErrorCode.USAGE_ERROR, "行宽与目标 column_indices 不一致")
            for cell_value in row:
                if not isinstance(cell_value, str):
                    raise WpsUsageError(ErrorCode.USAGE_ERROR, "写入单元格值必须为 str")
                flat_values.append(cell_value)

        last_row_index: int | None = None
        for row in rows:
            range_data = [
                {"col": col, "op_type": "cell_operation_type_formula", "formula": value}
                for col, value in zip(target.column_indices, row, strict=True)
            ]
            body = self._send_json(
                "POST",
                f"/v7/sheets/{file_id}/worksheets/{sheet_id}/rows",
                payload={"range_data": range_data},
                is_write=True,
            )
            data = body.get("data")
            if isinstance(data, dict):
                for key in ("row", "row_index", "start_row"):
                    candidate = data.get(key)
                    if (
                        isinstance(candidate, int)
                        and not isinstance(candidate, bool)
                        and candidate > 0
                    ):
                        last_row_index = candidate
                        break

        digest = hashlib.sha256(
            json.dumps(flat_values, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        locator = (
            f"index:{last_row_index}"
            if len(rows) == 1 and last_row_index is not None
            else f"sheets/{file_id}/worksheets/{sheet_id}/rows"
        )
        return WriteReceipt(
            via=VIA_RANGE_WRITE,
            sheet_id=sheet_id,
            target_locator=locator,
            written_values=tuple(flat_values),
            payload_digest=digest,
        )

    def update_rows(
        self, file_id: str, sheet_id: str, row_key: str, rows: Sequence[Sequence[str]]
    ) -> WriteReceipt:
        raise WpsCapabilityUnverified(
            ErrorCode.CAPABILITY_UNVERIFIED,
            "wps365/et 不支持按稳定行键更新",
            disposition=SyncStatus.UNRESOLVED,
        )


def build_live_et_write_adapter(
    *,
    wps_mode: str,
    targets: Sequence[LiveEtWriteTarget],
    token_provider: Callable[[], str],
    limiter: TokenBucket,
    base_url: str = "https://openapi.wps.cn",
    host_whitelist: frozenset[str] = frozenset({"openapi.wps.cn"}),
    allowed_ports: frozenset[int] = frozenset({443}),
    timeout: TimeoutPolicy | None = None,
    max_body_bytes: int = 1_048_576,
    max_rows_per_call: int = 50,
    signature_state: SignatureState = SignatureState.OFF,
    has_signer_capability: bool = False,
    client: httpx2.Client | None = None,
) -> LiveEtWriteAdapter:
    """Explicit factory assembling ``LiveEtWriteAdapter`` for ``WPS_MODE=live``."""
    return LiveEtWriteAdapter(
        wps_mode=wps_mode,
        targets=targets,
        token_provider=token_provider,
        limiter=limiter,
        base_url=base_url,
        host_whitelist=host_whitelist,
        allowed_ports=allowed_ports,
        timeout=timeout,
        max_body_bytes=max_body_bytes,
        max_rows_per_call=max_rows_per_call,
        signature_state=signature_state,
        has_signer_capability=has_signer_capability,
        client=client,
    )
