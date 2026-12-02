"""Shared test helpers for the Preview Service (no network, no database)."""

import ipaddress
from collections.abc import Iterator

import pytest
import respx
from fastapi.testclient import TestClient

from preview_service.config import PreviewSettings
from preview_service.main import create_app

# A public address (documentation range is not global, so a real public IP is used).
# DNS is faked: no test ever leaves this computer.
PUBLIC_IP = "93.184.215.14"
PUBLIC_IP_2 = "93.184.215.15"


class FakeResolver:
    """Tests only: a DNS answer book. Unknown names fail like a missing domain."""

    def __init__(self, answers: dict[str, list[str]]) -> None:
        self.answers = answers
        self.asked: list[str] = []

    async def __call__(self, host: str, port: int) -> list[str]:
        self.asked.append(host)
        try:  # like real DNS: an IP address "resolves" to itself
            return [str(ipaddress.ip_address(host))]
        except ValueError:
            pass
        if host not in self.answers:
            raise OSError(f"no such host: {host}")
        return self.answers[host]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def settings() -> PreviewSettings:
    # Small limits keep the tests fast; _env_file=None ignores any local .env
    return PreviewSettings(
        _env_file=None,
        max_bytes=10_000,
        max_redirects=3,
        connect_timeout=1.0,
        read_timeout=1.0,
        total_timeout=1.0,
    )


@pytest.fixture
def resolver() -> FakeResolver:
    return FakeResolver(
        {
            "localhost": ["127.0.0.1", "::1"],
            "example.com": [PUBLIC_IP],
            "www.example.com": [PUBLIC_IP_2],
            # A domain that points to our own computer (a classic SSRF trick)
            "evil.test": ["127.0.0.1"],
            # One public and one private answer: must be refused as a whole
            "mixed.test": [PUBLIC_IP, "10.0.0.5"],
        }
    )


@pytest.fixture
def mock_web() -> Iterator[respx.MockRouter]:
    """Fake websites: every outgoing httpx call is answered by respx (TestClient is not)."""
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
def client(
    settings: PreviewSettings, resolver: FakeResolver, mock_web: respx.MockRouter
) -> Iterator[TestClient]:
    with TestClient(create_app(settings, resolver=resolver)) as test_client:
        yield test_client
