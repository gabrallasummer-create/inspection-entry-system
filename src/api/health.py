"""M1 probes: explicitly application-only, never a claim of business readiness.

``/readyz`` now reports the **real** capability state of the three integrations this
milestone actually assembles (database / ocr / storage). Anything not implemented stays
``not_implemented`` / ``disabled`` — a green ``/readyz`` means "the app is up and its
demo database matches the migration head", never "the business is ready".

Storage therefore gets no hard-coded value: the composition root publishes a probe on
``app.state`` and this module executes it per request (defect F3), so a root that has
stopped being usable reports its real reason instead of a stale ``ready``.
"""

from collections.abc import Callable
from typing import Literal, cast

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

router = APIRouter()

READY = "ready"
NOT_READY = "not_ready"
NOT_CHECKED = "not_checked"


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    service: str = "inspection-entry"
    milestone: str = "M1"


class ReadyResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    scope: Literal["application_skeleton"] = "application_skeleton"
    external_calls_enabled: bool = False
    integrations: dict[str, str]


@router.get("/healthz", response_model=HealthResponse)
def health() -> HealthResponse:
    return HealthResponse()


def storage_state(state: object) -> str:
    """The storage integration's state **as re-probed for this request**.

    The probe is handed over through ``app.state`` (never imported from ``main`` — that
    would be a cycle, because ``main`` imports this router). No probe means no evidence,
    which falls back to ``not_checked``; it is never allowed to become ``ready``.
    """
    checker = cast("Callable[[], str] | None", getattr(state, "storage_checker", None))
    if checker is None:
        return NOT_CHECKED
    try:
        return str(checker())
    except Exception as exc:  # a probe that blows up is itself evidence, not a 500
        return f"{NOT_READY}:probe_raised:{type(exc).__name__}"


def redis_state(state: object) -> str:
    """The Redis integration's state as re-probed for this request."""
    checker = cast("Callable[[], str] | None", getattr(state, "redis_checker", None))
    if checker is None:
        return NOT_CHECKED
    try:
        return str(checker())
    except Exception as exc:  # a probe that blows up is itself evidence, not a 500
        return f"{NOT_READY}:probe_raised:{type(exc).__name__}"


@router.get("/readyz", response_model=ReadyResponse, responses={503: {"model": ReadyResponse}})
def ready(request: Request, response: Response) -> ReadyResponse:
    initialized = bool(getattr(request.app.state, "initialized", False))
    has_redis_checker = getattr(request.app.state, "redis_checker", None) is not None
    wps_mode = getattr(request.app.state, "wps_mode", "mock")
    is_live_wps = wps_mode == "live"
    integrations = {
        "database": NOT_CHECKED,
        "ocr": "not_implemented",
        "wps": NOT_CHECKED if is_live_wps else "not_implemented",
        "llm": "disabled",
        "storage": NOT_CHECKED,
    }
    if initialized:
        resources = getattr(request.app.state, "resources", None)
        if resources is not None:
            integrations["database"] = str(resources.database_status)
            integrations["ocr"] = f"{resources.provider.name}@{resources.provider.version}"
        integrations["storage"] = storage_state(request.app.state)
        if is_live_wps and getattr(request.app.state, "login_service", None) is not None:
            integrations["wps"] = "live_oauth_configured"
        if has_redis_checker:
            integrations["redis"] = redis_state(request.app.state)
    elif has_redis_checker:
        integrations["redis"] = NOT_CHECKED
    # Branch B (§10.5b): the app is listening but the answer is only "ready" when every
    # integration it actually assembles said so — including a freshly probed storage root.
    is_ready = (
        initialized
        and integrations["storage"] == READY
        and (not has_redis_checker or integrations.get("redis") == READY)
    )
    if not is_ready:
        response.status_code = 503
    return ReadyResponse(
        status=READY if is_ready else NOT_READY,
        external_calls_enabled=is_live_wps,
        integrations=integrations,
    )
