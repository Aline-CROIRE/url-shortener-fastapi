"""The shortener's client for the Preview Service: it never raises, it reports an outcome."""

import asyncio
from collections.abc import AsyncIterator

import httpx
import pytest
import respx

from app.clients.preview_client import HttpPreviewClient
from app.core.logging import request_id_var
from app.models.url import PreviewStatus

PREVIEW_SERVICE = "http://preview.test:8001"
ENDPOINT = f"{PREVIEW_SERVICE}/api/v1/preview"
TARGET = "https://www.python.org/about/"
GOOD_ANSWER = {
    "url": TARGET,
    "title": "About Python",
    "description": "The official home of Python",
    "favicon": "https://www.python.org/favicon.ico",
    "fetched_at": "2026-12-02T10:00:00Z",
}

pytestmark = pytest.mark.anyio


@pytest.fixture
def mock_preview() -> AsyncIterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
async def preview_client() -> AsyncIterator[HttpPreviewClient]:
    async with httpx.AsyncClient() as client:
        yield HttpPreviewClient(client, PREVIEW_SERVICE, timeout_seconds=0.5)


async def test_a_good_answer_becomes_an_ok_outcome(
    preview_client: HttpPreviewClient, mock_preview: respx.MockRouter
) -> None:
    route = mock_preview.post(ENDPOINT).respond(200, json=GOOD_ANSWER)

    outcome = await preview_client.fetch(TARGET)

    assert outcome.status is PreviewStatus.OK
    assert outcome.title == "About Python"
    assert outcome.description == "The official home of Python"
    assert outcome.favicon == "https://www.python.org/favicon.ico"
    assert outcome.fetched_at is not None
    assert route.calls.last.request.read() == b'{"url":"https://www.python.org/about/"}'


async def test_the_request_id_travels_to_the_preview_service(
    preview_client: HttpPreviewClient, mock_preview: respx.MockRouter
) -> None:
    route = mock_preview.post(ENDPOINT).respond(200, json=GOOD_ANSWER)
    token = request_id_var.set("req-123")
    try:
        await preview_client.fetch(TARGET)
    finally:
        request_id_var.reset(token)

    # The same id in both services' logs: one request, followed across services
    assert route.calls.last.request.headers["x-request-id"] == "req-123"


async def test_without_a_request_id_no_header_is_sent(
    preview_client: HttpPreviewClient, mock_preview: respx.MockRouter
) -> None:
    route = mock_preview.post(ENDPOINT).respond(200, json=GOOD_ANSWER)

    await preview_client.fetch(TARGET)

    assert "x-request-id" not in route.calls.last.request.headers


@pytest.mark.parametrize("status", [422, 500, 502, 503, 504])
async def test_an_error_answer_is_a_failed_outcome(
    preview_client: HttpPreviewClient, mock_preview: respx.MockRouter, status: int
) -> None:
    mock_preview.post(ENDPOINT).respond(
        status, json={"error": {"code": "x", "message": "y", "details": None}}
    )

    outcome = await preview_client.fetch(TARGET)

    # Who is to blame (fault) is checked in test_preview_breaker.py
    assert outcome.status is PreviewStatus.FAILED
    assert (outcome.title, outcome.description, outcome.favicon) == (None, None, None)


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("bad")],
)
async def test_a_network_problem_is_a_failed_outcome(
    preview_client: HttpPreviewClient, mock_preview: respx.MockRouter, error: Exception
) -> None:
    mock_preview.post(ENDPOINT).mock(side_effect=error)

    assert (await preview_client.fetch(TARGET)).status is PreviewStatus.FAILED


async def test_a_slow_service_is_cut_off_by_the_time_budget(
    preview_client: HttpPreviewClient, mock_preview: respx.MockRouter
) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)  # far longer than the 0.5 s budget
        return httpx.Response(200, json=GOOD_ANSWER)

    mock_preview.post(ENDPOINT).mock(side_effect=slow)

    loop = asyncio.get_running_loop()
    start = loop.time()
    outcome = await preview_client.fetch(TARGET)

    assert outcome.status is PreviewStatus.FAILED
    assert loop.time() - start < 2  # the user did not wait 5 seconds


@pytest.mark.parametrize(
    "answer",
    [
        b"not json",
        b'{"title": 5}',  # wrong types
        b"[]",
        b'{"fetched_at": "yesterday"}',
    ],
)
async def test_a_strange_answer_is_a_failed_outcome(
    preview_client: HttpPreviewClient, mock_preview: respx.MockRouter, answer: bytes
) -> None:
    mock_preview.post(ENDPOINT).respond(200, content=answer)

    assert (await preview_client.fetch(TARGET)).status is PreviewStatus.FAILED


async def test_values_are_cut_to_the_column_sizes(
    preview_client: HttpPreviewClient, mock_preview: respx.MockRouter
) -> None:
    # We never trust another service's data blindly: it must fit our columns
    mock_preview.post(ENDPOINT).respond(
        200, json={**GOOD_ANSWER, "title": "t" * 900, "description": "d" * 5000}
    )

    outcome = await preview_client.fetch(TARGET)

    assert len(outcome.title or "") == 255
    assert len(outcome.description or "") == 1000


async def test_empty_values_become_null(
    preview_client: HttpPreviewClient, mock_preview: respx.MockRouter
) -> None:
    mock_preview.post(ENDPOINT).respond(200, json={**GOOD_ANSWER, "title": "", "description": ""})

    outcome = await preview_client.fetch(TARGET)

    assert (outcome.title, outcome.description) == (None, None)


@pytest.mark.parametrize(
    "favicon", ["javascript:alert(1)", "data:image/png;base64,AAAA", "/relative.ico", "x" * 3000]
)
async def test_a_favicon_that_is_not_a_web_url_is_dropped(
    preview_client: HttpPreviewClient, mock_preview: respx.MockRouter, favicon: str
) -> None:
    # A frontend shows it as <img src="...">: only absolute http(s) URLs are safe
    mock_preview.post(ENDPOINT).respond(200, json={**GOOD_ANSWER, "favicon": favicon})

    outcome = await preview_client.fetch(TARGET)

    assert outcome.status is PreviewStatus.OK
    assert outcome.favicon is None
