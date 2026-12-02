"""Fetching a page safely: redirects, size limit, content type, timeouts."""

import asyncio
from collections.abc import AsyncIterator

import httpx
import pytest
import respx

from preview_service.config import PreviewSettings
from preview_service.main import build_http_client
from preview_service.services.errors import (
    BlockedUrlError,
    NotHtmlError,
    TargetStatusError,
    TargetTimeoutError,
    TargetUnreachableError,
    TooManyRedirectsError,
)
from preview_service.services.fetcher import PageFetcher
from preview_service.services.url_safety import UrlGuard

from .conftest import PUBLIC_IP, PUBLIC_IP_2, FakeResolver

HTML = {"Content-Type": "text/html; charset=utf-8"}
pytestmark = pytest.mark.anyio


@pytest.fixture
async def fetcher(
    settings: PreviewSettings, resolver: FakeResolver, mock_web: respx.MockRouter
) -> AsyncIterator[PageFetcher]:
    async with build_http_client(settings) as client:
        yield PageFetcher(client, UrlGuard(resolver), settings)


async def test_fetches_the_page_from_the_checked_ip(
    fetcher: PageFetcher, mock_web: respx.MockRouter
) -> None:
    route = mock_web.get(f"https://{PUBLIC_IP}/post").respond(200, headers=HTML, text="<p>hi")

    page = await fetcher.fetch("https://example.com/post")

    assert page.body == b"<p>hi"
    assert page.url == "https://example.com/post"
    sent = route.calls.last.request
    assert sent.headers["host"] == "example.com"
    # TLS checks the certificate against the real name, not the IP
    assert sent.extensions["sni_hostname"] == "example.com"
    assert sent.headers["user-agent"].startswith("UrlShortenerPreviewBot/")
    # Ask for an uncompressed page: a tiny gzip "bomb" cannot blow up in memory
    assert sent.headers["accept-encoding"] == "identity"


async def test_the_charset_header_is_passed_on(
    fetcher: PageFetcher, mock_web: respx.MockRouter
) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/").respond(
        200, headers={"Content-Type": "text/html; charset=ISO-8859-1"}, content=b"x"
    )

    page = await fetcher.fetch("https://example.com/")

    assert page.encoding == "iso-8859-1"


async def test_follows_a_redirect_and_reports_the_final_url(
    fetcher: PageFetcher, mock_web: respx.MockRouter
) -> None:
    mock_web.get(f"http://{PUBLIC_IP}/old").respond(301, headers={"Location": "/new"})
    mock_web.get(f"http://{PUBLIC_IP}/new").respond(
        302, headers={"Location": "https://www.example.com/final"}
    )
    mock_web.get(f"https://{PUBLIC_IP_2}/final").respond(200, headers=HTML, text="ok")

    page = await fetcher.fetch("http://example.com/old")

    assert page.url == "https://www.example.com/final"
    assert page.body == b"ok"


async def test_a_redirect_to_an_internal_address_is_blocked(
    fetcher: PageFetcher, mock_web: respx.MockRouter
) -> None:
    # The first URL is public; the site then sends us to our own machine
    mock_web.get(f"https://{PUBLIC_IP}/").respond(
        302, headers={"Location": "http://127.0.0.1:6379/"}
    )
    with pytest.raises(BlockedUrlError):
        await fetcher.fetch("https://example.com/")


async def test_a_redirect_to_a_local_file_is_blocked(
    fetcher: PageFetcher, mock_web: respx.MockRouter
) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/").respond(302, headers={"Location": "file:///etc/passwd"})
    with pytest.raises(BlockedUrlError):
        await fetcher.fetch("https://example.com/")


async def test_too_many_redirects_stop(fetcher: PageFetcher, mock_web: respx.MockRouter) -> None:
    route = mock_web.get(url__regex=rf"https://{PUBLIC_IP}/\d").mock(
        side_effect=lambda request: httpx.Response(
            302, headers={"Location": f"/{int(request.url.path[1:]) + 1}"}
        )
    )
    with pytest.raises(TooManyRedirectsError):
        await fetcher.fetch("https://example.com/0")

    # The first request + 3 redirects; the 4th redirect is not followed
    assert route.call_count == 4


async def test_a_redirect_without_location_is_an_error(
    fetcher: PageFetcher, mock_web: respx.MockRouter
) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/").respond(302)
    with pytest.raises(TargetStatusError):
        await fetcher.fetch("https://example.com/")


@pytest.mark.parametrize("content_type", ["application/json", "image/png", "text/plain", ""])
async def test_only_html_is_read(
    fetcher: PageFetcher, mock_web: respx.MockRouter, content_type: str
) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/").respond(
        200, headers={"Content-Type": content_type}, content=b"{}"
    )
    with pytest.raises(NotHtmlError):
        await fetcher.fetch("https://example.com/")


async def test_xhtml_is_html_too(fetcher: PageFetcher, mock_web: respx.MockRouter) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/").respond(
        200, headers={"Content-Type": "application/xhtml+xml"}, content=b"<html/>"
    )
    assert (await fetcher.fetch("https://example.com/")).body == b"<html/>"


async def test_a_huge_page_is_read_only_up_to_the_limit(
    fetcher: PageFetcher, mock_web: respx.MockRouter, settings: PreviewSettings
) -> None:
    sent_chunks = 0

    async def endless_page() -> AsyncIterator[bytes]:
        nonlocal sent_chunks
        while True:  # a hostile server that never stops sending
            sent_chunks += 1
            yield b"x" * 1000

    mock_web.get(f"https://{PUBLIC_IP}/").respond(200, headers=HTML, stream=endless_page())

    page = await fetcher.fetch("https://example.com/")

    assert len(page.body) == settings.max_bytes
    # We stopped reading right after the limit (10 000 bytes = 10 chunks)
    assert sent_chunks <= settings.max_bytes // 1000 + 1


@pytest.mark.parametrize("status", [404, 410, 403])
async def test_a_client_error_page_is_reported(
    fetcher: PageFetcher, mock_web: respx.MockRouter, status: int
) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/").respond(status, headers=HTML, text="nope")
    with pytest.raises(TargetStatusError) as error:
        await fetcher.fetch("https://example.com/")

    assert error.value.http_status == 422  # permanent: the page itself is not there


@pytest.mark.parametrize("status", [500, 502, 503])
async def test_a_server_error_page_is_reported_as_bad_gateway(
    fetcher: PageFetcher, mock_web: respx.MockRouter, status: int
) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/").respond(status)
    with pytest.raises(TargetStatusError) as error:
        await fetcher.fetch("https://example.com/")

    assert error.value.http_status == 502  # the site is broken right now (may recover)


async def test_a_site_that_refuses_the_connection(
    fetcher: PageFetcher, mock_web: respx.MockRouter
) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(TargetUnreachableError):
        await fetcher.fetch("https://example.com/")


async def test_a_site_that_times_out(fetcher: PageFetcher, mock_web: respx.MockRouter) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(TargetTimeoutError):
        await fetcher.fetch("https://example.com/")


async def test_a_slow_drip_page_hits_the_total_time_budget(
    fetcher: PageFetcher, mock_web: respx.MockRouter
) -> None:
    async def slow_page() -> AsyncIterator[bytes]:
        # Each chunk comes in time for the read timeout, but the page never ends
        while True:
            await asyncio.sleep(0.2)
            yield b"<"

    mock_web.get(f"https://{PUBLIC_IP}/").respond(200, headers=HTML, stream=slow_page())

    with pytest.raises(TargetTimeoutError):
        await fetcher.fetch("https://example.com/")


async def test_the_client_never_uses_proxy_settings_or_reuses_connections(
    settings: PreviewSettings,
) -> None:
    async with build_http_client(settings) as client:
        # trust_env=False: an HTTP_PROXY variable cannot redirect our requests
        assert client.trust_env is False
        assert client.follow_redirects is False  # we follow them ourselves, checking each one
