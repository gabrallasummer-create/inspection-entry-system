"""Shared bounded JSON/error contract for the isolated local read-only probe."""

from typing import Any

MAX_BODY = 65536


class SetupFailure(Exception):
    def __init__(self) -> None:
        super().__init__("WPS_LOCAL_SETUP_FAILED")


def unique_json(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SetupFailure()
        result[key] = value
    return result
