"""Talk to the URL Preview Service (a separate app) over HTTP.

The URL service depends on the PreviewClient INTERFACE (a Protocol), not on httpx:
tests can pass a fake, and Phase 7 can swap how the service is found, without
touching the URL service (dependency inversion, the "D" of SOLID).
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, Self
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ValidationError

from app.core.logging import request_id_var
from app.core.middleware import REQUEST_ID_HEADER
from app.models.url import PreviewStatus

logger = logging.getLogger(__name__)

PREVIEW_PATH = "/api/v1/preview"
# Our column sizes: another service's data is cut to fit, never trusted blindly
TITLE_MAX_LENGTH = 255
DESCRIPTION_MAX_LENGTH = 1000
FAVICON_MAX_LENGTH = 2048


@dataclass(frozen=True)
class PreviewOutcome:
    """The result of asking for a preview. A failure is a value, not an exception."""

    status: PreviewStatus
    title: str | None = None
    description: str | None = None
    favicon: str | None = None
    fetched_at: datetime | None = None

    @classmethod
    def failed(cls) -> Self:
        """No preview: the service or the website failed. The URL is created anyway."""
        return cls(status=PreviewStatus.FAILED)


class PreviewClient(Protocol):
    """Anything that can get a preview for a URL."""

    async def fetch(self, url: str) -> PreviewOutcome:
        """Return the page's preview. Must never raise: a preview is a nice extra."""
        ...


class PreviewAnswer(BaseModel):
    """The Preview Service's JSON answer (only the fields we use)."""

    title: str | None = None
    description: str | None = None
    favicon: str | None = None
    fetched_at: datetime


def cut(text: str | None, max_length: int) -> str | None:
    """Cut text to max_length; empty -> None."""
    if not text:
        return None
    return text[:max_length]


def safe_favicon(url: str | None) -> str | None:
    """Keep only an absolute http(s) URL that fits the column.

    A frontend shows it as <img src="...">: "javascript:" or "data:" URLs are dropped.
    """
    if not url or len(url) > FAVICON_MAX_LENGTH:
        return None
    parts = urlsplit(url)
    return url if parts.scheme in ("http", "https") and parts.netloc else None


class HttpPreviewClient:
    """PreviewClient that calls POST /api/v1/preview on the Preview Service."""

    def __init__(self, client: httpx.AsyncClient, base_url: str, timeout_seconds: float) -> None:
        """Use the shared httpx client (made once, in the app's lifespan)."""
        self._client = client
        self._endpoint = base_url.rstrip("/") + PREVIEW_PATH
        self._timeout = timeout_seconds

    async def fetch(self, url: str) -> PreviewOutcome:
        """Ask the Preview Service; any problem gives a FAILED outcome (and a log line)."""
        # Same request id as the user's request: both services' logs can be matched
        request_id = request_id_var.get()
        headers = {REQUEST_ID_HEADER: request_id} if request_id else {}
        try:
            # One deadline for the whole call, whatever the service or network does
            async with asyncio.timeout(self._timeout):
                response = await self._client.post(
                    self._endpoint, json={"url": url}, headers=headers
                )
        except (TimeoutError, httpx.HTTPError) as error:
            logger.warning("Preview Service unreachable: %s", type(error).__name__)
            return PreviewOutcome.failed()

        if response.status_code != httpx.codes.OK:
            logger.info("No preview: the Preview Service answered %s", response.status_code)
            return PreviewOutcome.failed()
        try:
            answer = PreviewAnswer.model_validate_json(response.content)
        except ValidationError:
            logger.warning("Preview Service sent an answer we do not understand")
            return PreviewOutcome.failed()
        return PreviewOutcome(
            status=PreviewStatus.OK,
            title=cut(answer.title, TITLE_MAX_LENGTH),
            description=cut(answer.description, DESCRIPTION_MAX_LENGTH),
            favicon=safe_favicon(answer.favicon),
            fetched_at=answer.fetched_at,
        )
