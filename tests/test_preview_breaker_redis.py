"""With REDIS_URL set, the preview circuit breakers keep their state in Redis.

That is what makes the breaker work in production: every Gunicorn worker and every
copy of the app sees the SAME breaker, so one tripped breaker protects them all.
"""

import os
from collections.abc import Iterator

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.config import Settings

PREVIEW_SERVICE = "http://preview.test:8001"
ENDPOINT = f"{PREVIEW_SERVICE}/api/v1/preview"
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")


@pytest.fixture
def redis_db() -> Iterator[Redis]:
    client = Redis.from_url(TEST_REDIS_URL, decode_responses=True, socket_connect_timeout=0.5)
    try:
        client.ping()
    except RedisConnectionError:  # pragma: no cover - only when no Redis runs
        pytest.skip(f"No Redis at {TEST_REDIS_URL}")
    client.flushdb()
    yield client
    client.flushdb()
    client.close()


@pytest.fixture
def test_settings(test_settings: Settings, redis_db: Redis) -> Settings:
    return test_settings.model_copy(
        update={
            "redis_url": TEST_REDIS_URL,
            "preview_mode": "sync",
            "preview_service_url": PREVIEW_SERVICE,
            "preview_timeout_seconds": 0.5,
            "preview_retry_attempts": 1,
            "preview_breaker_failures": 2,
        }
    )


def test_a_tripped_breaker_is_stored_in_redis_for_every_worker(
    db_client: TestClient, owner_id: int, redis_db: Redis
) -> None:
    with respx.mock(assert_all_called=False) as router:
        router.post(ENDPOINT).mock(side_effect=httpx.ConnectError("down"))
        for number in range(2):
            db_client.post("/api/v1/urls/", json={"original_url": f"https://site{number}.example/"})

        response = db_client.post("/api/v1/urls/", json={"original_url": "https://x.example/"})

    assert response.json()["preview_status"] == "skipped"
    # The state lives in Redis, with a TTL: Redis itself ends the OPEN state
    assert redis_db.get("cb:preview-service:open") == "1"
    assert 0 < redis_db.pttl("cb:preview-service:open") <= 30_000
    assert redis_db.exists("cb:preview-service:tripped")
