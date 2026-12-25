"""Registered synthetic demo pages (scope §5.1b / §7).

The frontend "加载合成演示页" button reads from here, so the bytes a user uploads are
always the bytes the server registered — which is what makes the mock output coherent
evidence instead of a fabricated fallback.
"""

from fastapi import APIRouter, Response
from pydantic import BaseModel

from src.api.errors import ApiError
from src.infrastructure.ocr.synthetic_pages import SyntheticPage, all_pages, page_bytes

router = APIRouter(prefix="/api/v1")


class SyntheticPageOut(BaseModel):
    key: str
    file_name: str
    extension: str
    width: int
    height: int
    page_digest: str
    generation_version: str
    bytes_url: str


def _to_out(page: SyntheticPage) -> SyntheticPageOut:
    return SyntheticPageOut(
        key=page.key,
        file_name=page.file_name,
        extension=page.extension,
        width=page.width,
        height=page.height,
        page_digest=page.page_digest,
        generation_version=page.generation_version,
        bytes_url=f"/api/v1/synthetic-pages/{page.key}/bytes",
    )


@router.get("/synthetic-pages", response_model=list[SyntheticPageOut])
def list_synthetic_pages() -> list[SyntheticPageOut]:
    """Metadata for every registered page (no filesystem paths are exposed)."""
    return [_to_out(page) for page in all_pages()]


@router.get("/synthetic-pages/{key}/bytes")
def synthetic_page_bytes(key: str) -> Response:
    """The registered page image itself. Unknown keys are a 404, never a fallback image."""
    try:
        data = page_bytes(key)
    except KeyError as exc:
        raise ApiError(404, "SYNTHETIC_PAGE_NOT_FOUND", "未注册的合成页") from exc
    return Response(content=data, media_type="image/png")
