"""The shortener finds the Preview Service through Consul (Module 9, Phase 7).

- Ask Consul for HEALTHY instances only, pick one at random (client-side load balancing).
- Remember the answer for a few seconds (Consul is not asked on every request).
- Consul unreachable: keep using the last answer, or fall back to PREVIEW_SERVICE_URL.
"""

from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.clients.discovery import ConsulLocator, StaticLocator
from app.clients.preview_client import Fault, HttpPreviewClient, RetryPolicy
from app.core.config import Settings
from app.models.url import PreviewStatus

CONSUL = "http://consul.test:8500"
HEALTH = f"{CONSUL}/v1/health/service/preview"
GOOD_ANSWER = {"title": "About Python", "fetched_at": "2026-12-02T10:00:00Z"}

pytestmark = pytest.mark.anyio


def entry(address: str, port: int = 8001, node_address: str = "10.0.0.1") -> dict[str, Any]:
    """One healthy instance, shaped like Consul's /v1/health/service answer."""
    return {
        "Node": {"Node": "node-1", "Address": node_address},
        "Service": {
            "ID": f"preview-{address}",
            "Service": "preview",
            "Address": address,
            "Port": port,
        },
        "Checks": [{"Status": "passing"}],
    }


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def mock_consul() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


def locator(
    http: httpx.AsyncClient, clock: FakeClock | None = None, **options: Any
) -> ConsulLocator:
    return ConsulLocator(http, CONSUL, "preview", clock=clock or FakeClock(), **options)


# ------------------------------------------------------------------ asking Consul


async def test_static_discovery_is_just_the_configured_address() -> None:
    assert await StaticLocator("http://preview:8001").base_url() == "http://preview:8001"
    assert await StaticLocator("").base_url() is None


async def test_only_healthy_instances_are_asked_for(
    http: httpx.AsyncClient, mock_consul: respx.MockRouter
) -> None:
    route = mock_consul.get(HEALTH).respond(200, json=[entry("10.0.0.7")])

    assert await locator(http).base_url() == "http://10.0.0.7:8001"
    assert route.calls.last.request.url.params["passing"] == "true"


async def test_calls_are_spread_over_all_healthy_instances(
    http: httpx.AsyncClient, mock_consul: respx.MockRouter
) -> None:
    mock_consul.get(HEALTH).respond(200, json=[entry("10.0.0.7"), entry("10.0.0.8")])
    finder = locator(http)

    seen = {await finder.base_url() for _ in range(50)}

    assert seen == {"http://10.0.0.7:8001", "http://10.0.0.8:8001"}


async def test_the_node_address_is_used_when_the_service_has_none(
    http: httpx.AsyncClient, mock_consul: respx.MockRouter
) -> None:
    mock_consul.get(HEALTH).respond(200, json=[entry("", node_address="10.0.0.3")])

    assert await locator(http).base_url() == "http://10.0.0.3:8001"


async def test_ipv6_addresses_get_brackets(
    http: httpx.AsyncClient, mock_consul: respx.MockRouter
) -> None:
    mock_consul.get(HEALTH).respond(200, json=[entry("fd00::7")])

    assert await locator(http).base_url() == "http://[fd00::7]:8001"


async def test_the_token_is_sent_when_set(
    http: httpx.AsyncClient, mock_consul: respx.MockRouter
) -> None:
    route = mock_consul.get(HEALTH).respond(200, json=[entry("10.0.0.7")])

    await locator(http, token="s3cret").base_url()

    assert route.calls.last.request.headers["x-consul-token"] == "s3cret"


async def test_no_healthy_instance_means_no_address(
    http: httpx.AsyncClient, mock_consul: respx.MockRouter
) -> None:
    # Consul answered: there is NO healthy Preview Service. The fallback address
    # would only point at a broken one, so it is not used
    mock_consul.get(HEALTH).respond(200, json=[])

    assert await locator(http, fallback_url="http://preview:8001").base_url() is None


# ------------------------------------------------------------------ remembering


async def test_the_answer_is_remembered_for_a_few_seconds(
    http: httpx.AsyncClient, mock_consul: respx.MockRouter
) -> None:
    route = mock_consul.get(HEALTH).respond(200, json=[entry("10.0.0.7")])
    clock = FakeClock()
    finder = locator(http, clock, cache_seconds=10)

    for _ in range(5):
        await finder.base_url()
    assert route.call_count == 1  # not one Consul call per URL creation

    clock.now += 11
    await finder.base_url()
    assert route.call_count == 2


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("down"),
        httpx.Response(500),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json=[{"Service": {"Port": "x"}}]),  # wrong shape
        httpx.Response(200, json=[entry("10.0.0.7", port=70000)]),  # impossible port
    ],
)
async def test_consul_down_keeps_the_last_known_instances(
    http: httpx.AsyncClient, mock_consul: respx.MockRouter, failure: Any
) -> None:
    mock_consul.get(HEALTH).mock(
        side_effect=[httpx.Response(200, json=[entry("10.0.0.7")]), failure]
    )
    clock = FakeClock()
    finder = locator(http, clock, cache_seconds=10)
    await finder.base_url()
    clock.now += 11

    assert await finder.base_url() == "http://10.0.0.7:8001"  # stale, but better than nothing


async def test_consul_down_from_the_start_uses_the_fallback_address(
    http: httpx.AsyncClient, mock_consul: respx.MockRouter
) -> None:
    mock_consul.get(HEALTH).mock(side_effect=httpx.ConnectError("down"))

    assert (
        await locator(http, fallback_url="http://preview:8001").base_url() == "http://preview:8001"
    )
    assert await locator(http).base_url() is None


async def test_consul_down_is_not_asked_again_on_every_request(
    http: httpx.AsyncClient, mock_consul: respx.MockRouter
) -> None:
    route = mock_consul.get(HEALTH).mock(side_effect=httpx.ConnectError("down"))
    finder = locator(http, cache_seconds=10)

    for _ in range(5):
        await finder.base_url()

    assert route.call_count == 1


# ------------------------------------------------------------------ the preview client


async def test_no_instance_is_a_service_failure_without_any_call(
    http: httpx.AsyncClient, mock_consul: respx.MockRouter
) -> None:
    mock_consul.get(HEALTH).respond(200, json=[])
    client = HttpPreviewClient(http, locator(http), timeout_seconds=1)

    outcome = await client.fetch("https://www.python.org/")

    assert outcome.status is PreviewStatus.FAILED
    assert outcome.fault is Fault.SERVICE  # counts for the service's circuit breaker


async def test_a_retry_can_go_to_another_instance(
    http: httpx.AsyncClient, mock_consul: respx.MockRouter
) -> None:
    mock_consul.get(HEALTH).respond(200, json=[entry("10.0.0.7"), entry("10.0.0.8")])
    sick = mock_consul.post("http://10.0.0.7:8001/api/v1/preview").respond(503)
    healthy = mock_consul.post("http://10.0.0.8:8001/api/v1/preview").respond(200, json=GOOD_ANSWER)
    picks = iter(["http://10.0.0.7:8001", "http://10.0.0.8:8001"])
    finder = locator(http, choose=lambda urls: next(picks))
    client = HttpPreviewClient(http, finder, timeout_seconds=1, retry=RetryPolicy(3, 0.01, 0.02))

    outcome = await client.fetch("https://www.python.org/")

    assert outcome.status is PreviewStatus.OK
    assert (sick.call_count, healthy.call_count) == (1, 1)


# ------------------------------------------------------------------ settings and the app


def settings(**values: object) -> Settings:
    return Settings(_env_file=None, jwt_secret_key="x" * 32, **values)  # type: ignore[arg-type]


def test_discovery_is_static_by_default() -> None:
    assert settings().preview_discovery == "static"


def test_consul_discovery_needs_the_consul_address() -> None:
    with pytest.raises(ValidationError, match="CONSUL_URL"):
        settings(preview_mode="sync", preview_discovery="consul")


def test_consul_discovery_does_not_need_a_fixed_address() -> None:
    config = settings(preview_mode="sync", preview_discovery="consul", consul_url=CONSUL)

    assert config.preview_service_url == ""
    assert config.consul_token.get_secret_value() == ""  # a secret: hidden when printed


@pytest.fixture
def test_settings(test_settings: Settings) -> Settings:
    return test_settings.model_copy(
        update={
            "preview_mode": "sync",
            "preview_discovery": "consul",
            "consul_url": CONSUL,
            "preview_timeout_seconds": 0.5,
        }
    )


def test_a_new_url_gets_its_preview_from_a_discovered_instance(
    db_client: TestClient, owner_id: int, mock_consul: respx.MockRouter
) -> None:
    mock_consul.get(HEALTH).respond(200, json=[entry("10.0.0.7")])
    route = mock_consul.post("http://10.0.0.7:8001/api/v1/preview").respond(200, json=GOOD_ANSWER)

    response = db_client.post("/api/v1/urls/", json={"original_url": "https://www.python.org/"})

    assert response.status_code == 201
    assert response.json()["preview_status"] == "ok"
    assert route.called
