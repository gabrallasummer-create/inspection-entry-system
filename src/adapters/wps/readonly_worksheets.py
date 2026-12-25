"""Fixed-endpoint, metadata-only probe for the four user-approved old sheets."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx2

from src.adapters.wps.local_setup_protocol import MAX_BODY, SetupFailure, unique_json

SHEET_NAMES = (
    "示例DEMO-A-500",
    "示例DEMO-A-350",
    "示例DEMO-B-500",
    "示例DEMO-B-450",
)


@dataclass(frozen=True)
class VerifiedTarget:
    """Caller must verify source in official UI/API; this type cannot certify it."""

    file_id: str
    source_description: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.file_id, str)
            or not 1 <= len(self.file_id) <= 128
            or not self.file_id.isascii()
            or not all(c.isalnum() or c in "_-" for c in self.file_id)
            or not isinstance(self.source_description, str)
            or not self.source_description.strip()
            or len(self.source_description) > 512
        ):
            raise SetupFailure()


@dataclass(frozen=True)
class SheetMetadata:
    name: str
    sheet_id: str
    max_row: int
    max_col: int
    area: tuple[int, int, int, int] | None


def nonnegative(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 2147483647:
        raise SetupFailure()
    return value


def parse_metadata(data: Any) -> tuple[SheetMetadata, ...]:
    if not isinstance(data, dict) or type(data.get("code")) is not int or data["code"] != 0:
        raise SetupFailure()
    content = data.get("data")
    if not isinstance(content, dict) or not isinstance(content.get("sheets"), list):
        raise SetupFailure()
    sheets = content["sheets"]
    if len(sheets) > 512:
        raise SetupFailure()
    found: dict[str, SheetMetadata] = {}
    ids: set[str] = set()
    for row in sheets:
        if not isinstance(row, dict):
            raise SetupFailure()
        name = row.get("name")
        if not isinstance(name, str):
            raise SetupFailure()
        if name not in SHEET_NAMES:
            continue  # Never expose names or metadata of unrelated sheets.
        raw_id = row.get("sheet_id")
        if type(raw_id) is int and 0 <= raw_id <= 9223372036854775807:
            sheet_id = str(raw_id)
        elif isinstance(raw_id, str) and 1 <= len(raw_id) <= 128 and raw_id.isascii():
            if not all(c.isalnum() or c in "_-" for c in raw_id):
                raise SetupFailure()
            sheet_id = raw_id
        else:
            raise SetupFailure()
        if name in found or sheet_id in ids or row.get("resource_type") != "et":
            raise SetupFailure()
        if type(row.get("hidden")) is not bool or type(row.get("empty")) is not bool:
            raise SetupFailure()
        if row["hidden"] or row["empty"]:
            raise SetupFailure()
        max_row, max_col = nonnegative(row.get("max_row")), nonnegative(row.get("max_col"))
        if max_row == 0 or max_col == 0:
            raise SetupFailure()
        area = row.get("active_area")
        if not isinstance(area, dict):
            raise SetupFailure()
        bounds = tuple(
            nonnegative(area.get(k)) for k in ("row_from", "row_to", "col_from", "col_to")
        )
        if not (bounds[0] <= bounds[1] < max_row and bounds[2] <= bounds[3] < max_col):
            raise SetupFailure()
        found[name] = SheetMetadata(
            name,
            sheet_id,
            max_row,
            max_col,
            (bounds[0], bounds[1], bounds[2], bounds[3]),
        )
        ids.add(sheet_id)
    if set(found) != set(SHEET_NAMES):
        raise SetupFailure()
    return tuple(found[name] for name in SHEET_NAMES)


def read_metadata(
    client: httpx2.Client, target: VerifiedTarget, token: str
) -> tuple[SheetMetadata, ...]:
    return parse_metadata(read_wps_json(client, f"/v7/sheets/{target.file_id}/worksheets", token))


def read_wps_json(
    client: httpx2.Client, path: str, token: str, *, params: dict[str, int] | None = None
) -> Any:
    if (
        not token
        or not token.isascii()
        or len(token) > 16384
        or any(ord(c) <= 32 or ord(c) == 127 for c in token)
    ):
        raise SetupFailure()
    request = httpx2.Request(
        "GET",
        httpx2.URL(scheme="https", host="openapi.wps.cn", path=path),
        params=params,
        headers={"Authorization": "Bearer " + token},
    )
    request.extensions["timeout"] = httpx2.Timeout(10).as_dict()
    try:
        response = client.send(request, stream=True, auth=None, follow_redirects=False)
        try:
            if response.status_code != 200:
                raise SetupFailure()
            body = bytearray()
            for chunk in response.iter_bytes():
                if len(body) + len(chunk) > MAX_BODY:
                    raise SetupFailure()
                body.extend(chunk)
            return json.loads(body, object_pairs_hook=unique_json)
        finally:
            response.close()
    except Exception:
        raise SetupFailure() from None
