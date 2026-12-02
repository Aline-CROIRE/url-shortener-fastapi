"""POST /api/v1/preview: fetch a page and return its title, description and favicon."""

import logging
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request

from preview_service.schemas import ErrorResponse, PreviewRequest, PreviewResponse
from preview_service.services.errors import PreviewError
from preview_service.services.fetcher import PageFetcher
from preview_service.services.parser import parse_metadata

logger = logging.getLogger("preview_service.api")
router = APIRouter(prefix="/api/v1", tags=["Preview"])


def get_fetcher(request: Request) -> PageFetcher:
    """Return the one PageFetcher made in the lifespan (it holds the shared httpx client)."""
    fetcher: PageFetcher = request.app.state.fetcher
    return fetcher


FetcherDep = Annotated[PageFetcher, Depends(get_fetcher)]

ERRORS: dict[int | str, dict[str, object]] = {
    422: {"model": ErrorResponse, "description": "Invalid, blocked, unknown or non-HTML address"},
    502: {"model": ErrorResponse, "description": "The website is down or answered 5xx"},
    504: {"model": ErrorResponse, "description": "The website was too slow"},
}


@router.post("/preview/", include_in_schema=False)  # same endpoint with the slash
@router.post(
    "/preview",
    summary="Preview a web page",
    description=(
        "Fetches the page (only public http/https sites; every redirect is checked) "
        "and returns its title, description and favicon. Missing values are null."
    ),
    responses=ERRORS,
)
async def preview(payload: PreviewRequest, fetcher: FetcherDep) -> PreviewResponse:
    """Fetch the page, then read its metadata."""
    url = str(payload.url)
    try:
        page = await fetcher.fetch(url)
    except PreviewError as error:
        # The host only: a full URL can carry secrets (?token=...) into the logs
        logger.info("No preview for %s: %s", payload.url.host, error.code)
        raise  # the app's error handler turns it into the JSON answer
    metadata = parse_metadata(page.body, page.url, page.encoding)
    return PreviewResponse(
        url=url,
        title=metadata.title,
        description=metadata.description,
        favicon=metadata.favicon,
        fetched_at=datetime.now(UTC),
    )
