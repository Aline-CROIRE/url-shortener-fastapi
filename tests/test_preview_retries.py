"""Retries with backoff when calling the Preview Service (Module 9, Phase 5).

Rules under test:
- only TEMPORARY problems are tried again: 502/503/504 answers and dropped or refused
  connections. A decision (4xx), a bug (500), a strange answer or a timeout is not;
- the waits grow (exponential backoff), are random (jitter) and are capped;
- everything, waits included, stays inside the one time budget (PREVIEW_TIMEOUT_SECONDS).
"""

import asyncio
import logging
from collections.abc import AsyncIterator

import httpx
import pytest
import respx
from pydantic import ValidationError

from app.clients.preview_client import HttpPreviewClient, RetryPolicy
from app.core.config import Settings
from app.core.logging import request_id_var
from app.models.url import PreviewStatus

PREVIEW_SERVICE = "http://preview.test:8001"
ENDPOINT = f"{PREVIEW_SERVICE}/api/v1/preview"
TARGET = "https://www.python.org/about/"
GOOD_ANSWER = {"title": "About Python", "fetched_at": "2026-12-02T10:00:00Z"}
FAST = RetryPolicy(attempts=3, base_seconds=0.01, max_seconds=0.02)

pytestmark = pytest.mark.anyio


@pytest.fixture
def mock_preview() -> AsyncIterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


def answers(*statuses: int) -> list[httpx.Response]:
    """One fake answer per attempt, in order (200 = a good preview)."""
    return [
        httpx.Response(200, json=GOOD_ANSWER) if status == 200 else httpx.Response(status)
        for status in statuses
    ]


# ------------------------------------------------------------- what is retried


@pytest.mark.parametrize("status", [502, 503, 504])
async def test_a_temporary_error_is_tried_again(
    http: httpx.AsyncClient, mock_preview: respx.MockRouter, status: int
) -> None:
    route = mock_preview.post(ENDPOINT).mock(side_effect=answers(status, 200))
    client = HttpPreviewClient(http, PREVIEW_SERVICE, timeout_seconds=2, retry=FAST)

    outcome = await client.fetch(TARGET)

    assert outcome.status is PreviewStatus.OK
    assert route.call_count == 2


@pytest.mark.parametrize(
    "error", [httpx.ConnectError("refused"), httpx.RemoteProtocolError("dropped")]
)
async def test_a_refused_or_dropped_connection_is_tried_again(
    http: httpx.AsyncClient, mock_preview: respx.MockRouter, error: Exception
) -> None:
    # The Preview Service is restarting: the next try a moment later usually works
    route = mock_preview.post(ENDPOINT).mock(
        side_effect=[error, httpx.Response(200, json=GOOD_ANSWER)]
    )
    client = HttpPreviewClient(http, PREVIEW_SERVICE, timeout_seconds=2, retry=FAST)

    assert (await client.fetch(TARGET)).status is PreviewStatus.OK
    assert route.call_count == 2


@pytest.mark.parametrize("status", [400, 404, 422, 500])
async def test_a_decision_or_a_bug_is_not_tried_again(
    http: httpx.AsyncClient, mock_preview: respx.MockRouter, status: int
) -> None:
    # 422 blocked_url gives the same answer every time; a 500 is a bug, not bad luck
    route = mock_preview.post(ENDPOINT).mock(side_effect=answers(status, 200))
    client = HttpPreviewClient(http, PREVIEW_SERVICE, timeout_seconds=2, retry=FAST)

    assert (await client.fetch(TARGET)).status is PreviewStatus.FAILED
    assert route.call_count == 1


async def test_a_strange_answer_is_not_tried_again(
    http: httpx.AsyncClient, mock_preview: respx.MockRouter
) -> None:
    route = mock_preview.post(ENDPOINT).respond(200, content=b"not json")
    client = HttpPreviewClient(http, PREVIEW_SERVICE, timeout_seconds=2, retry=FAST)

    assert (await client.fetch(TARGET)).status is PreviewStatus.FAILED
    assert route.call_count == 1


async def test_a_timeout_is_not_tried_again(
    http: httpx.AsyncClient, mock_preview: respx.MockRouter
) -> None:
    # A slow service under load gets slower if every caller sends the work twice
    route = mock_preview.post(ENDPOINT).mock(side_effect=httpx.ReadTimeout("slow"))
    client = HttpPreviewClient(http, PREVIEW_SERVICE, timeout_seconds=2, retry=FAST)

    assert (await client.fetch(TARGET)).status is PreviewStatus.FAILED
    assert route.call_count == 1


# ------------------------------------------------------------- how often, how long


async def test_it_gives_up_after_the_last_attempt(
    http: httpx.AsyncClient, mock_preview: respx.MockRouter
) -> None:
    route = mock_preview.post(ENDPOINT).respond(503)
    client = HttpPreviewClient(http, PREVIEW_SERVICE, timeout_seconds=2, retry=FAST)

    assert (await client.fetch(TARGET)).status is PreviewStatus.FAILED
    assert route.call_count == 3  # FAST.attempts, never more


async def test_one_attempt_means_no_retry(
    http: httpx.AsyncClient, mock_preview: respx.MockRouter
) -> None:
    route = mock_preview.post(ENDPOINT).mock(side_effect=answers(503, 200))
    client = HttpPreviewClient(
        http, PREVIEW_SERVICE, timeout_seconds=2, retry=RetryPolicy(attempts=1)
    )

    assert (await client.fetch(TARGET)).status is PreviewStatus.FAILED
    assert route.call_count == 1


async def test_the_waits_grow_and_are_capped(
    http: httpx.AsyncClient, mock_preview: respx.MockRouter
) -> None:
    waits: list[float] = []

    async def record(seconds: float) -> None:  # a fake clock: the test stays instant
        waits.append(seconds)

    mock_preview.post(ENDPOINT).respond(503)
    policy = RetryPolicy(attempts=5, base_seconds=0.1, max_seconds=0.3)
    client = HttpPreviewClient(
        http, PREVIEW_SERVICE, timeout_seconds=30, retry=policy, sleep=record
    )

    await client.fetch(TARGET)

    # 4 waits between 5 attempts. Full jitter: a random wait between 0 and the ceiling,
    # and the ceiling doubles each time (0.1, 0.2, 0.4 -> capped at 0.3, 0.3)
    assert len(waits) == 4
    for wait, ceiling in zip(waits, [0.1, 0.2, 0.3, 0.3], strict=True):
        assert 0 <= wait <= ceiling


async def test_the_waits_are_random(
    http: httpx.AsyncClient, mock_preview: respx.MockRouter
) -> None:
    # Jitter: if 1000 callers failed at the same moment, they must NOT all come back
    # at the same moment (a "thundering herd" that knocks the service down again)
    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    mock_preview.post(ENDPOINT).respond(503)
    policy = RetryPolicy(attempts=2, base_seconds=1, max_seconds=1)
    client = HttpPreviewClient(
        http, PREVIEW_SERVICE, timeout_seconds=30, retry=policy, sleep=record
    )

    for _ in range(20):
        await client.fetch(TARGET)

    assert len(set(waits)) > 1


async def test_retries_never_go_past_the_time_budget(
    http: httpx.AsyncClient, mock_preview: respx.MockRouter
) -> None:
    # Hacker view: a service that always answers 503 must not keep the user waiting
    mock_preview.post(ENDPOINT).respond(503)
    policy = RetryPolicy(attempts=5, base_seconds=1, max_seconds=1)
    client = HttpPreviewClient(http, PREVIEW_SERVICE, timeout_seconds=0.3, retry=policy)

    loop = asyncio.get_running_loop()
    start = loop.time()
    outcome = await client.fetch(TARGET)

    assert outcome.status is PreviewStatus.FAILED
    assert loop.time() - start < 0.6


async def test_every_attempt_carries_the_same_request_id(
    http: httpx.AsyncClient, mock_preview: respx.MockRouter
) -> None:
    route = mock_preview.post(ENDPOINT).mock(side_effect=answers(503, 503, 200))
    client = HttpPreviewClient(http, PREVIEW_SERVICE, timeout_seconds=2, retry=FAST)
    token = request_id_var.set("req-retry-1")
    try:
        await client.fetch(TARGET)
    finally:
        request_id_var.reset(token)

    assert [call.request.headers["x-request-id"] for call in route.calls] == ["req-retry-1"] * 3


async def test_each_retry_is_logged(
    http: httpx.AsyncClient, mock_preview: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    mock_preview.post(ENDPOINT).mock(side_effect=answers(503, 200))
    client = HttpPreviewClient(http, PREVIEW_SERVICE, timeout_seconds=2, retry=FAST)

    with caplog.at_level(logging.WARNING, logger="app.clients.preview_client"):
        await client.fetch(TARGET)

    assert "attempt 1 of 3" in caplog.text
    assert "503" in caplog.text


# ------------------------------------------------------------- settings


def settings(**values: object) -> Settings:
    return Settings(_env_file=None, jwt_secret_key="x" * 32, **values)  # type: ignore[arg-type]


def test_retry_defaults_fit_inside_the_default_budget() -> None:
    config = settings()

    assert config.preview_retry_attempts == 3
    assert config.preview_retry_base_seconds == 0.1
    assert config.preview_retry_max_seconds == 1.0
    assert RetryPolicy.from_settings(config) == RetryPolicy(3, 0.1, 1.0)


@pytest.mark.parametrize(
    "values",
    [
        {"preview_retry_attempts": 0},
        {"preview_retry_attempts": 6},  # more would only hammer a sick service
        {"preview_retry_base_seconds": 0},
        {"preview_retry_max_seconds": 0},
        {"preview_retry_base_seconds": 2, "preview_retry_max_seconds": 1},
    ],
)
def test_bad_retry_settings_refuse_to_start(values: dict[str, float]) -> None:
    with pytest.raises(ValidationError):
        settings(**values)
