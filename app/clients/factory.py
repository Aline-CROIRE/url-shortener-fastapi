"""Build the Preview Service client: one recipe for the API (sync mode) and the worker.

The client is a stack, each layer wrapping the next:
    CircuitBreakingPreviewClient   skip calls while the service or a website keeps failing
      HttpPreviewClient            retries with backoff, one time budget, failures as values
        ConsulLocator / Static     where the Preview Service is right now
"""

import httpx
from redis.asyncio import Redis

from app.clients.discovery import ConsulLocator, ServiceLocator, StaticLocator
from app.clients.preview_breaker import CircuitBreakingPreviewClient
from app.clients.preview_client import HttpPreviewClient, PreviewClient, RetryPolicy
from app.core.config import Settings
from app.resilience.circuit_breaker import (
    BreakerPolicy,
    BreakerStore,
    MemoryBreakerStore,
    RedisBreakerStore,
)

# Seconds to OPEN a connection to the Preview Service (inside our own network)
PREVIEW_CONNECT_TIMEOUT_SECONDS = 1.0


def build_preview_http(settings: Settings, timeout_seconds: float) -> httpx.AsyncClient:
    """Create the ONE httpx client for calls to the Preview Service (and Consul).

    trust_env=False: an internal call must never go through an HTTP proxy.
    A short CONNECT timeout: on our own network a live service accepts in
    milliseconds, so "no connection after 1 s" means it is down.
    """
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_seconds, connect=PREVIEW_CONNECT_TIMEOUT_SECONDS),
        trust_env=False,
    )


def build_locator(settings: Settings, http: httpx.AsyncClient) -> ServiceLocator:
    """Where is the Preview Service? Consul (healthy instances) or a fixed address."""
    if settings.preview_discovery == "consul":
        return ConsulLocator(
            http,
            settings.consul_url,
            settings.preview_consul_service,
            token=settings.consul_token.get_secret_value(),
            cache_seconds=settings.preview_discovery_cache_seconds,
            fallback_url=settings.preview_service_url,
        )
    return StaticLocator(settings.preview_service_url)


def build_preview_client(
    settings: Settings, http: httpx.AsyncClient, redis: Redis | None, *, timeout_seconds: float
) -> PreviewClient:
    """Return the full stack: breakers around retries around discovery.

    timeout_seconds: the API uses the user-facing 3 s; the worker, where nobody
    waits, gives the Preview Service its whole budget.
    """
    http_client = HttpPreviewClient(
        http,
        build_locator(settings, http),
        timeout_seconds,
        retry=RetryPolicy.from_settings(settings),
    )
    # Circuit breakers in Redis, shared by every worker (memory without Redis)
    store: BreakerStore = RedisBreakerStore(redis) if redis else MemoryBreakerStore()
    return CircuitBreakingPreviewClient(http_client, store, BreakerPolicy.from_settings(settings))
