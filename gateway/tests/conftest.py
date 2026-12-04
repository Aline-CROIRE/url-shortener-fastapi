"""Shared test helpers for the gateway: a fake shortener behind it (respx), no network."""

from collections.abc import Iterator

import pytest
import respx
from fastapi.testclient import TestClient

from gateway.config import GatewaySettings
from gateway.main import create_app

UPSTREAM = "http://app.test:8000"


@pytest.fixture
def settings() -> GatewaySettings:
    # _env_file=None: a local .env never changes the tests
    return GatewaySettings(_env_file=None, upstream_url=UPSTREAM, timeout=1.0)


@pytest.fixture
def client(settings: GatewaySettings) -> Iterator[TestClient]:
    # follow_redirects=False: we must SEE the 302/307 the shortener answers
    with TestClient(create_app(settings), follow_redirects=False) as test_client:
        yield test_client


@pytest.fixture
def shortener() -> Iterator[respx.MockRouter]:
    """The shortener behind the gateway (only app.test is mocked; TestClient is not)."""
    with respx.mock(base_url=UPSTREAM, assert_all_called=False) as router:
        yield router
