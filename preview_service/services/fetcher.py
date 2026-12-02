"""Download a web page safely: checked addresses, few redirects, small size, short time."""

import asyncio
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx

from preview_service.config import PreviewSettings
from preview_service.services.errors import (
    NotHtmlError,
    TargetStatusError,
    TargetTimeoutError,
    TargetUnreachableError,
    TooManyRedirectsError,
)
from preview_service.services.url_safety import UrlGuard

# Content types we parse; everything else (images, PDFs, JSON, ...) is refused
HTML_TYPES = ("text/html", "application/xhtml+xml")


@dataclass(frozen=True)
class FetchedPage:
    """The start of a page: its final URL (after redirects), bytes and declared charset."""

    url: str
    body: bytes
    encoding: str | None


class PageFetcher:
    """Fetch pages with ONE shared httpx client (created in the app's lifespan)."""

    def __init__(self, client: httpx.AsyncClient, guard: UrlGuard, settings: PreviewSettings):
        """Keep the shared client, the SSRF guard and the limits."""
        self._client = client
        self._guard = guard
        self._settings = settings

    async def fetch(self, url: str) -> FetchedPage:
        """Fetch the page within the total time budget.

        Raises:
            PreviewError: A subclass that says what went wrong (see errors.py).
        """
        try:
            # One deadline for EVERYTHING: redirects, connecting and reading. The read
            # timeout alone is per chunk, so a page sending 1 byte a second never hits it.
            async with asyncio.timeout(self._settings.total_timeout):
                return await self._follow_redirects(url)
        except TimeoutError as error:  # the total budget ran out
            raise TargetTimeoutError() from error
        except httpx.TimeoutException as error:  # connect or read timeout
            raise TargetTimeoutError() from error
        except httpx.TransportError as error:  # refused, reset, TLS failure, ...
            raise TargetUnreachableError() from error

    async def _follow_redirects(self, url: str) -> FetchedPage:
        """Request the URL; on a redirect, check the next address and go again."""
        for _ in range(self._settings.max_redirects + 1):
            target = await self._guard.check(url)  # every hop is checked (SSRF)
            request = self._client.build_request(
                "GET",
                target.pinned_url,  # connect to the IP we checked...
                headers={"Host": target.host_header},  # ...but ask for the real site
                extensions={"sni_hostname": target.sni_hostname},  # TLS checks the real name
            )
            response = await self._client.send(request, stream=True)
            try:
                location = response.headers.get("Location")
                if response.is_redirect and location:
                    # Relative locations ("/new") are relative to the CURRENT url
                    url = urljoin(url, location)
                    continue
                return await self._read_page(url, response)
            finally:
                await response.aclose()  # free the connection (we may not read it all)
        raise TooManyRedirectsError()

    async def _read_page(self, url: str, response: httpx.Response) -> FetchedPage:
        """Check the status and type, then read at most max_bytes of the body."""
        if response.status_code >= 300:  # an error, or a 3xx without a Location
            raise TargetStatusError(response.status_code)
        content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type not in HTML_TYPES:
            raise NotHtmlError()
        body = await self._read_limited(response)
        charset = response.charset_encoding  # from "Content-Type: text/html; charset=..."
        return FetchedPage(url=url, body=body, encoding=charset.lower() if charset else None)

    async def _read_limited(self, response: httpx.Response) -> bytes:
        """Read the body piece by piece and stop at max_bytes (a huge page never fills memory)."""
        limit = self._settings.max_bytes
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():
            piece = chunk[: limit - size]
            chunks.append(piece)
            size += len(piece)
            if size >= limit:
                break
        return b"".join(chunks)
