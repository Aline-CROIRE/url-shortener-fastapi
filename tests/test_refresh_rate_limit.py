"""Refresh and logout are rate limited too: REFRESH_RATE_LIMIT per client (30/minute).

A refresh token cannot be guessed (it is signed), and a fake one is refused
before any database work. But a flood of them still costs CPU, connections and
log lines (OWASP API4: unrestricted resource consumption). A real app refreshes
about once every ACCESS_TOKEN_MINUTES (15), so 30 a minute never blocks a real
user and stops a flood.

- Counted per client IP, like login, in the shared storage (Redis in production).
- Refresh and logout have their OWN counters: a refresh flood never stops logout.
- They do not use the login budget, and login does not use theirs.
- The limit is checked BEFORE the token: even a valid token gets 429 after it.
"""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings

AUTH = "/api/v1/auth"
LIMIT = 30
FAKE = {"refresh_token": "not-a-real-token"}
EMAIL = "aline@example.com"
PASSWORD = "a-long-passphrase"


def refresh(client: TestClient, path: str = f"{AUTH}/refresh/") -> int:
    return client.post(path, json=FAKE).status_code


def logout(client: TestClient) -> int:
    return client.post(f"{AUTH}/logout/", json=FAKE).status_code


def test_the_31st_refresh_in_a_minute_is_429(db_client: TestClient) -> None:
    assert [refresh(db_client) for _ in range(LIMIT)] == [401] * LIMIT

    response = db_client.post(f"{AUTH}/refresh/", json=FAKE)

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "too_many_requests"
    assert 1 <= int(response.headers["retry-after"]) <= 60


def test_a_valid_token_does_not_get_past_the_limit(db_client: TestClient) -> None:
    db_client.post(f"{AUTH}/register/", json={"email": EMAIL, "password": PASSWORD})
    tokens = db_client.post(f"{AUTH}/login/", data={"username": EMAIL, "password": PASSWORD}).json()
    for _ in range(LIMIT):
        refresh(db_client)

    response = db_client.post(f"{AUTH}/refresh/", json={"refresh_token": tokens["refresh_token"]})

    assert response.status_code == 429  # checked before the token is even read


def test_both_refresh_paths_share_one_counter(db_client: TestClient) -> None:
    codes = [refresh(db_client, f"{AUTH}/refresh") for _ in range(LIMIT // 2)]
    codes += [refresh(db_client) for _ in range(LIMIT - LIMIT // 2)]

    assert codes == [401] * LIMIT
    assert refresh(db_client, f"{AUTH}/refresh") == 429


def test_logout_is_limited_too(db_client: TestClient) -> None:
    assert [logout(db_client) for _ in range(LIMIT)] == [401] * LIMIT
    assert logout(db_client) == 429


def test_a_refresh_flood_does_not_block_logout(db_client: TestClient) -> None:
    for _ in range(LIMIT + 1):
        refresh(db_client)

    assert logout(db_client) == 401  # its own counter: still answered, not 429


def test_refreshes_do_not_use_the_login_budget(db_client: TestClient) -> None:
    for _ in range(LIMIT + 1):
        refresh(db_client)

    response = db_client.post(f"{AUTH}/login/", data={"username": EMAIL, "password": "wrong"})

    assert response.status_code == 401  # login still answered, not 429


def test_the_limit_comes_from_the_settings() -> None:
    assert Settings(_env_file=None).refresh_rate_limit == "30/minute"  # type: ignore[call-arg]
    assert Settings(refresh_rate_limit="10/minute").refresh_rate_limit == "10/minute"


@pytest.mark.parametrize("value", ["", "lots", "0/minute"])
def test_a_broken_limit_stops_the_app_at_startup(value: str) -> None:
    with pytest.raises(ValidationError, match="REFRESH_RATE_LIMIT"):
        Settings(refresh_rate_limit=value)
