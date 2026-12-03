"""The Preview Service registers itself in Consul (Module 9, Phase 7).

- At startup: PUT /v1/agent/service/register with its address, port and a health
  check (Consul calls GET /health every 10 s).
- Every 30 s again (heals a Consul restart or a Consul that started later).
- At shutdown: PUT /v1/agent/service/deregister/<id>.
- Consul problems never stop the Preview Service itself.
"""

import json
from collections.abc import Iterator

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from preview_service.config import PreviewSettings
from preview_service.discovery import ConsulRegistrar, Registration, own_address
from preview_service.main import create_app
from preview_service.tests.conftest import FakeResolver

CONSUL = "http://consul.test:8500"
REGISTER = f"{CONSUL}/v1/agent/service/register"
REGISTRATION = Registration(
    service_id="preview-abc123", name="preview", address="10.0.0.7", port=8001
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def mock_consul() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        yield router


class StopLoop(Exception):
    """Ends keep_registered() in a test (it runs forever in production)."""


def stop_after(waits: int, record: list[float]):  # type: ignore[no-untyped-def]
    async def sleep(seconds: float) -> None:
        record.append(seconds)
        if len(record) >= waits:
            raise StopLoop

    return sleep


def test_the_registration_carries_a_health_check() -> None:
    payload = REGISTRATION.payload()

    assert payload["ID"] == "preview-abc123"
    assert payload["Name"] == "preview"
    assert (payload["Address"], payload["Port"]) == ("10.0.0.7", 8001)
    # Consul itself calls /health: an instance that stops answering is hidden from
    # callers, and removed after a minute (a crashed instance never deregisters)
    assert payload["Check"] == {
        "HTTP": "http://10.0.0.7:8001/health",
        "Interval": "10s",
        "Timeout": "2s",
        "DeregisterCriticalServiceAfter": "1m",
    }


def test_the_registration_comes_from_the_settings() -> None:
    settings = PreviewSettings(_env_file=None, advertise_address="10.0.0.9", advertise_port=9001)

    registration = Registration.from_settings(settings, hostname="c0ffee")

    assert registration == Registration("preview-c0ffee", "preview", "10.0.0.9", 9001)


def test_without_an_address_the_containers_own_ip_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("preview_service.discovery.own_address", lambda: "172.18.0.5")

    registration = Registration.from_settings(PreviewSettings(_env_file=None), hostname="c0ffee")

    assert registration.address == "172.18.0.5"


def test_own_address_is_the_ip_of_this_containers_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("socket.gethostname", lambda: "c0ffee")
    monkeypatch.setattr("socket.gethostbyname", {"c0ffee": "172.18.0.5"}.__getitem__)

    assert own_address() == "172.18.0.5"


def test_ipv6_addresses_get_brackets_in_the_health_check_url() -> None:
    registration = Registration("preview-1", "preview", "fd00::5", 8001)

    assert registration.payload()["Check"]["HTTP"] == "http://[fd00::5]:8001/health"


async def test_register_puts_the_payload_with_the_token(mock_consul: respx.MockRouter) -> None:
    route = mock_consul.put(REGISTER).respond(200)
    async with httpx.AsyncClient() as client:
        registrar = ConsulRegistrar(client, CONSUL, REGISTRATION, token="s3cret")

        assert await registrar.register()

    request = route.calls.last.request
    assert json.loads(request.content) == REGISTRATION.payload()
    assert request.headers["x-consul-token"] == "s3cret"


async def test_no_token_header_without_a_token(mock_consul: respx.MockRouter) -> None:
    route = mock_consul.put(REGISTER).respond(200)
    async with httpx.AsyncClient() as client:
        await ConsulRegistrar(client, CONSUL, REGISTRATION).register()

    assert "x-consul-token" not in route.calls.last.request.headers


@pytest.mark.parametrize("failure", [httpx.ConnectError("down"), httpx.Response(500)])
async def test_a_consul_problem_is_reported_not_raised(
    mock_consul: respx.MockRouter, failure: Exception | httpx.Response
) -> None:
    mock_consul.put(REGISTER).mock(side_effect=[failure])
    async with httpx.AsyncClient() as client:
        assert not await ConsulRegistrar(client, CONSUL, REGISTRATION).register()


async def test_deregister_removes_this_instance(mock_consul: respx.MockRouter) -> None:
    route = mock_consul.put(f"{CONSUL}/v1/agent/service/deregister/preview-abc123").respond(200)
    async with httpx.AsyncClient() as client:
        await ConsulRegistrar(client, CONSUL, REGISTRATION, token="s3cret").deregister()

    assert route.called
    assert route.calls.last.request.headers["x-consul-token"] == "s3cret"


async def test_deregister_never_raises(mock_consul: respx.MockRouter) -> None:
    mock_consul.put(url__startswith=f"{CONSUL}/v1/agent/service/deregister/").mock(
        side_effect=httpx.ConnectError("down")
    )
    async with httpx.AsyncClient() as client:
        await ConsulRegistrar(client, CONSUL, REGISTRATION).deregister()


async def test_it_keeps_trying_until_consul_answers_then_refreshes_slowly(
    mock_consul: respx.MockRouter,
) -> None:
    # Consul starts after us: try again soon; once registered, refresh every 30 s
    route = mock_consul.put(REGISTER).mock(
        side_effect=[httpx.ConnectError("not up yet"), httpx.Response(200), httpx.Response(200)]
    )
    waits: list[float] = []
    async with httpx.AsyncClient() as client:
        registrar = ConsulRegistrar(
            client, CONSUL, REGISTRATION, refresh_seconds=30, sleep=stop_after(3, waits)
        )
        with pytest.raises(StopLoop):
            await registrar.keep_registered()

    assert route.call_count == 3
    assert waits == [2, 30, 30]


# ------------------------------------------------------------------ the app's lifespan


def make_client(settings: PreviewSettings) -> TestClient:
    return TestClient(create_app(settings, resolver=FakeResolver({})))


def test_the_service_registers_at_startup_and_deregisters_at_shutdown(
    mock_consul: respx.MockRouter,
) -> None:
    register = mock_consul.put(REGISTER).respond(200)
    deregister = mock_consul.put(url__startswith=f"{CONSUL}/v1/agent/service/deregister/").respond(
        200
    )
    settings = PreviewSettings(_env_file=None, consul_url=CONSUL, advertise_address="10.0.0.7")

    with make_client(settings) as client:
        assert client.get("/health").status_code == 200

    assert register.called
    assert json.loads(register.calls.last.request.content)["Address"] == "10.0.0.7"
    assert deregister.called


def test_without_consul_nothing_is_registered(mock_consul: respx.MockRouter) -> None:
    route = mock_consul.route(host="consul.test")

    with make_client(PreviewSettings(_env_file=None)) as client:
        assert client.get("/health").status_code == 200

    assert not route.called


def test_consul_down_does_not_stop_the_service(mock_consul: respx.MockRouter) -> None:
    mock_consul.route(host="consul.test").mock(side_effect=httpx.ConnectError("down"))
    settings = PreviewSettings(_env_file=None, consul_url=CONSUL, advertise_address="10.0.0.7")

    with make_client(settings) as client:
        assert client.get("/health").status_code == 200
