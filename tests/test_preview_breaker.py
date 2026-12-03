"""Circuit breakers around the Preview Service calls (Module 9, Phase 6).

- Who is to blame? The SERVICE (down, 500, 503, bad JSON) or the TARGET website
  (502, 504, too slow). A decision (422) blames nobody.
- The service breaker protects everyone from a broken Preview Service.
- One breaker per website: one bad site can't stop previews for all the others.
- An open breaker answers "skipped" at once, without any network call.
"""

from collections.abc import AsyncIterator

import httpx
import pytest
import respx

from app.clients.preview_breaker import SERVICE_BREAKER, CircuitBreakingPreviewClient, host_of
from app.clients.preview_client import Fault, HttpPreviewClient, PreviewOutcome, RetryPolicy
from app.models.url import PreviewStatus
from app.resilience.circuit_breaker import (
    BreakerPolicy,
    BreakerStoreError,
    CircuitBreaker,
    MemoryBreakerStore,
)

PREVIEW_SERVICE = "http://preview.test:8001"
ENDPOINT = f"{PREVIEW_SERVICE}/api/v1/preview"
GOOD_ANSWER = {"title": "About Python", "fetched_at": "2026-12-02T10:00:00Z"}
NO_RETRY = RetryPolicy(attempts=1)
POLICY = BreakerPolicy(failure_threshold=3, window_seconds=60, open_seconds=30, trial_seconds=5)
OK = PreviewOutcome(status=PreviewStatus.OK, title="t")

pytestmark = pytest.mark.anyio


# ------------------------------------------------------------------ who is to blame


@pytest.fixture
def mock_preview() -> AsyncIterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
async def http_client() -> AsyncIterator[HttpPreviewClient]:
    async with httpx.AsyncClient() as http:
        yield HttpPreviewClient(http, PREVIEW_SERVICE, timeout_seconds=0.5, retry=NO_RETRY)


@pytest.mark.parametrize(
    ("answer", "fault"),
    [
        (httpx.Response(500), Fault.SERVICE),  # the Preview Service has a bug
        (httpx.Response(503), Fault.SERVICE),  # it is overloaded or starting
        (httpx.Response(200, content=b"not json"), Fault.SERVICE),  # broken contract
        (httpx.ConnectError("refused"), Fault.SERVICE),  # it is down
        (httpx.ConnectTimeout("no answer"), Fault.SERVICE),  # it is down (or its DNS)
        (httpx.Response(502), Fault.TARGET),  # the WEBSITE failed
        (httpx.Response(504), Fault.TARGET),  # the WEBSITE was too slow
        (httpx.ReadTimeout("slow"), Fault.TARGET),  # connected fine; the page is slow
        (httpx.Response(422), None),  # a decision (blocked_url): nobody is broken
        (httpx.Response(200, json=GOOD_ANSWER), None),
    ],
)
async def test_each_failure_names_who_is_to_blame(
    http_client: HttpPreviewClient,
    mock_preview: respx.MockRouter,
    answer: httpx.Response | Exception,
    fault: Fault | None,
) -> None:
    mock_preview.post(ENDPOINT).mock(side_effect=[answer])

    outcome = await http_client.fetch("https://www.python.org/")

    assert outcome.fault is fault


# ------------------------------------------------------------------ the guarded client


class ScriptedClient:
    """A fake Preview Service client: returns the outcomes it was given, in order."""

    def __init__(self, *outcomes: PreviewOutcome) -> None:
        self.outcomes = list(outcomes)
        self.urls: list[str] = []

    async def fetch(self, url: str) -> PreviewOutcome:
        self.urls.append(url)
        return self.outcomes.pop(0) if self.outcomes else OK


def guarded(inner: ScriptedClient, store: MemoryBreakerStore) -> CircuitBreakingPreviewClient:
    return CircuitBreakingPreviewClient(inner, store, POLICY)


async def test_a_broken_service_is_not_called_again_while_the_breaker_is_open() -> None:
    down = PreviewOutcome.failed(Fault.SERVICE)
    inner = ScriptedClient(down, down, down)
    client = guarded(inner, MemoryBreakerStore())

    for site in ("https://a.example/", "https://b.example/", "https://c.example/"):
        await client.fetch(site)
    outcome = await client.fetch("https://d.example/")

    assert outcome == PreviewOutcome.skipped()  # instant, no 3 s wait
    assert len(inner.urls) == 3  # the 4th call never left the app


async def test_a_broken_website_does_not_stop_previews_of_other_websites() -> None:
    slow_site = PreviewOutcome.failed(Fault.TARGET)
    inner = ScriptedClient(slow_site, slow_site, slow_site)
    client = guarded(inner, MemoryBreakerStore())
    for page in ("a", "b", "c"):
        await client.fetch(f"https://slow.example/{page}")

    skipped = await client.fetch("https://SLOW.example/other")  # same host, any case
    fine = await client.fetch("https://www.python.org/")

    assert skipped.status is PreviewStatus.SKIPPED
    assert fine.status is PreviewStatus.OK
    assert inner.urls[-1] == "https://www.python.org/"


async def test_website_failures_do_not_count_against_the_service() -> None:
    # The Preview Service did its job: it reported that the WEBSITE failed
    store = MemoryBreakerStore()
    inner = ScriptedClient(*[PreviewOutcome.failed(Fault.TARGET)] * 3)
    client = guarded(inner, store)
    for site in ("a", "b", "c"):
        await client.fetch(f"https://{site}.example/")

    service = CircuitBreaker(store, SERVICE_BREAKER, POLICY)
    assert await service.allow()


async def test_a_decision_counts_against_nobody() -> None:
    store = MemoryBreakerStore()
    inner = ScriptedClient(*[PreviewOutcome.failed()] * 5)  # e.g. 422 blocked_url
    client = guarded(inner, store)
    for _ in range(5):
        await client.fetch("https://blocked.example/")

    assert (await client.fetch("https://blocked.example/")).status is PreviewStatus.OK
    assert len(inner.urls) == 6


async def test_a_success_closes_a_half_open_breaker() -> None:
    store = MemoryBreakerStore()
    down = PreviewOutcome.failed(Fault.SERVICE)
    inner = ScriptedClient(down, down, down)
    client = guarded(inner, store)
    for _ in range(3):
        await client.fetch("https://a.example/")
    service = CircuitBreaker(store, SERVICE_BREAKER, POLICY)
    await store.delete(f"cb:{SERVICE_BREAKER}:open")  # the open time is over

    assert (await client.fetch("https://a.example/")).status is PreviewStatus.OK  # the trial
    assert await service.allow()  # CLOSED again: everyone may call


async def test_a_url_without_a_host_still_uses_the_service_breaker() -> None:
    inner = ScriptedClient()
    client = guarded(inner, MemoryBreakerStore())

    assert (await client.fetch("not a url")).status is PreviewStatus.OK


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("https://WWW.Python.org:443/about", "www.python.org"),
        ("http://[::1", None),  # a broken IPv6 address: urlsplit raises ValueError
        ("https://" + "a" * 254 + "/", None),  # longer than any real DNS name
        ("not a url", None),
    ],
)
def test_the_website_breaker_is_keyed_by_the_lower_case_host(url: str, host: str | None) -> None:
    assert host_of(url) == host


class DownStore(MemoryBreakerStore):
    """Redis is down: every breaker call fails."""

    async def get_many(self, keys: list[str]) -> list[str | None]:
        raise BreakerStoreError("down")


async def test_previews_still_work_when_the_breaker_store_is_down() -> None:
    inner = ScriptedClient()
    client = guarded(inner, DownStore())

    assert (await client.fetch("https://www.python.org/")).status is PreviewStatus.OK
