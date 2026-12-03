"""The hand-written circuit breaker (Module 9, Phase 6).

CLOSED -> (N failures inside the window) -> OPEN -> (open time over) -> HALF-OPEN
HALF-OPEN: ONE trial call. It works -> CLOSED; it fails -> OPEN again.

The logic is tested with the in-memory store and a fake clock (instant, exact).
The Redis store is tested against a REAL Redis (atomic commands, real TTLs).
"""

import asyncio
import logging
import os
from collections.abc import AsyncIterator

import pytest
from pydantic import ValidationError
from redis.asyncio import Redis

from app.core.config import Settings
from app.resilience.circuit_breaker import (
    BreakerPolicy,
    BreakerState,
    BreakerStore,
    BreakerStoreError,
    CircuitBreaker,
    MemoryBreakerStore,
    RedisBreakerStore,
)

pytestmark = pytest.mark.anyio

POLICY = BreakerPolicy(failure_threshold=3, window_seconds=60, open_seconds=30, trial_seconds=5)
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")


class FakeClock:
    """Time that only moves when the test says so."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(clock: FakeClock) -> MemoryBreakerStore:
    return MemoryBreakerStore(clock=clock)


@pytest.fixture
def breaker(store: MemoryBreakerStore) -> CircuitBreaker:
    return CircuitBreaker(store, "preview-service", POLICY)


async def fail(breaker: CircuitBreaker, times: int) -> None:
    for _ in range(times):
        await breaker.record_failure()


# ------------------------------------------------------------------ CLOSED


async def test_a_new_breaker_is_closed_and_lets_calls_through(breaker: CircuitBreaker) -> None:
    assert await breaker.state() is BreakerState.CLOSED
    assert await breaker.allow()


async def test_fewer_failures_than_the_threshold_keep_it_closed(breaker: CircuitBreaker) -> None:
    await fail(breaker, 2)

    assert await breaker.state() is BreakerState.CLOSED
    assert await breaker.allow()


async def test_a_success_starts_the_count_again(breaker: CircuitBreaker) -> None:
    # Only failures IN A ROW mean "broken"; one success shows it works
    await fail(breaker, 2)
    await breaker.record_success()
    await fail(breaker, 2)

    assert await breaker.state() is BreakerState.CLOSED


async def test_old_failures_are_forgotten_after_the_window(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    await fail(breaker, 2)
    clock.advance(61)  # the 60 s window is over: those 2 no longer count
    await fail(breaker, 2)

    assert await breaker.state() is BreakerState.CLOSED


# ------------------------------------------------------------------ OPEN


async def test_enough_failures_open_it_and_calls_are_refused(breaker: CircuitBreaker) -> None:
    await fail(breaker, 3)

    assert await breaker.state() is BreakerState.OPEN
    assert not await breaker.allow()


async def test_it_stays_open_for_the_open_time(breaker: CircuitBreaker, clock: FakeClock) -> None:
    await fail(breaker, 3)
    clock.advance(29)

    assert not await breaker.allow()


# ------------------------------------------------------------------ HALF-OPEN


async def test_after_the_open_time_exactly_one_trial_is_allowed(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    await fail(breaker, 3)
    clock.advance(31)

    assert await breaker.state() is BreakerState.HALF_OPEN
    # 10 requests arrive together: only ONE may test the sick service
    allowed = [await breaker.allow() for _ in range(10)]
    assert allowed.count(True) == 1


async def test_a_successful_trial_closes_it(breaker: CircuitBreaker, clock: FakeClock) -> None:
    await fail(breaker, 3)
    clock.advance(31)
    assert await breaker.allow()

    await breaker.record_success()

    assert await breaker.state() is BreakerState.CLOSED
    assert all([await breaker.allow() for _ in range(5)])


async def test_a_failed_trial_opens_it_again_at_once(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    await fail(breaker, 3)
    clock.advance(31)
    assert await breaker.allow()

    await breaker.record_failure()  # ONE failure is enough in HALF-OPEN

    assert await breaker.state() is BreakerState.OPEN
    clock.advance(29)
    assert not await breaker.allow()
    clock.advance(2)
    assert await breaker.allow()  # the next trial


async def test_a_trial_that_never_reports_back_does_not_block_forever(
    breaker: CircuitBreaker, clock: FakeClock
) -> None:
    # The worker running the trial crashed: after trial_seconds another may try
    await fail(breaker, 3)
    clock.advance(31)
    assert await breaker.allow()
    assert not await breaker.allow()

    clock.advance(6)

    assert await breaker.allow()


# ------------------------------------------------------------------ isolation, safety


async def test_breakers_with_different_names_are_independent(store: MemoryBreakerStore) -> None:
    broken = CircuitBreaker(store, "preview-domain:slow.example", POLICY)
    healthy = CircuitBreaker(store, "preview-domain:python.org", POLICY)

    await fail(broken, 3)

    assert not await broken.allow()
    assert await healthy.allow()


class BrokenStore:
    """A store whose backend (Redis) is down: every call fails."""

    async def get_many(self, keys: list[str]) -> list[str | None]:
        raise BreakerStoreError("down")

    async def incr_with_ttl(self, key: str, seconds: float) -> int:
        raise BreakerStoreError("down")

    async def set(self, key: str, seconds: float) -> None:
        raise BreakerStoreError("down")

    async def set_if_absent(self, key: str, seconds: float) -> bool:
        raise BreakerStoreError("down")

    async def delete(self, *keys: str) -> None:
        raise BreakerStoreError("down")


async def test_when_its_store_is_down_the_breaker_lets_calls_through() -> None:
    # A safety device must never become a new way to fail ("fail open")
    breaker = CircuitBreaker(BrokenStore(), "preview-service", POLICY)

    assert await breaker.allow()
    await breaker.record_failure()  # no exception
    await breaker.record_success()
    assert await breaker.state() is BreakerState.CLOSED


async def test_opening_and_closing_are_logged(
    breaker: CircuitBreaker, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="app.resilience.circuit_breaker"):
        await fail(breaker, 3)
        clock.advance(31)
        await breaker.allow()
        await breaker.record_success()

    assert "preview-service OPEN" in caplog.text
    assert "preview-service CLOSED" in caplog.text


async def test_the_memory_store_forgets_expired_keys(clock: FakeClock) -> None:
    # Many websites, each with its own breaker: memory must not grow forever
    store = MemoryBreakerStore(clock=clock, max_keys=10)
    for number in range(10):
        await store.set(f"key-{number}", 1)
    clock.advance(2)

    await store.set("one-more", 1)

    assert store.size() == 1


# ------------------------------------------------------------------ the policy


def settings(**values: object) -> Settings:
    return Settings(_env_file=None, jwt_secret_key="x" * 32, **values)  # type: ignore[arg-type]


def test_the_policy_comes_from_the_settings() -> None:
    config = settings(preview_timeout_seconds=2.5)

    assert BreakerPolicy.from_settings(config) == BreakerPolicy(
        failure_threshold=5, window_seconds=60, open_seconds=30, trial_seconds=2.5
    )


@pytest.mark.parametrize(
    "values",
    [
        {"preview_breaker_failures": 0},
        {"preview_breaker_window_seconds": 0},
        {"preview_breaker_open_seconds": 0},
    ],
)
def test_bad_breaker_settings_refuse_to_start(values: dict[str, float]) -> None:
    with pytest.raises(ValidationError):
        settings(**values)


# ------------------------------------------------------------------ the stores (contract)


@pytest.fixture
async def redis_client() -> AsyncIterator[Redis]:
    client = Redis.from_url(TEST_REDIS_URL, decode_responses=True, socket_connect_timeout=0.5)
    try:
        await client.ping()
    except OSError:  # pragma: no cover - only when no Redis runs
        pytest.skip(f"No Redis at {TEST_REDIS_URL}")
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


@pytest.fixture(params=["memory", "redis"])
def any_store(request: pytest.FixtureRequest) -> BreakerStore:
    if request.param == "memory":
        return MemoryBreakerStore()
    return RedisBreakerStore(request.getfixturevalue("redis_client"))


async def test_a_store_counts_and_forgets_after_the_ttl(any_store: BreakerStore) -> None:
    assert await any_store.incr_with_ttl("count", 0.3) == 1
    assert await any_store.incr_with_ttl("count", 0.3) == 2

    await asyncio.sleep(0.4)

    assert await any_store.incr_with_ttl("count", 0.3) == 1


async def test_a_store_keeps_the_first_ttl_of_a_counter(any_store: BreakerStore) -> None:
    # Fixed window: later failures must not push the window's end further away
    await any_store.incr_with_ttl("count", 0.3)
    await asyncio.sleep(0.2)
    await any_store.incr_with_ttl("count", 0.3)
    await asyncio.sleep(0.2)

    assert await any_store.incr_with_ttl("count", 0.3) == 1


async def test_a_store_sets_reads_and_deletes_flags(any_store: BreakerStore) -> None:
    await any_store.set("open", 5)

    assert await any_store.get_many(["open", "missing"]) == ["1", None]
    assert not await any_store.set_if_absent("open", 5)
    assert await any_store.set_if_absent("trial", 5)

    await any_store.delete("open", "trial")

    assert await any_store.get_many(["open", "trial"]) == [None, None]


async def test_a_flag_disappears_after_its_ttl(any_store: BreakerStore) -> None:
    await any_store.set("open", 0.2)
    await asyncio.sleep(0.3)

    assert await any_store.get_many(["open"]) == [None]


async def test_only_one_of_many_parallel_callers_gets_the_trial(redis_client: Redis) -> None:
    # Many Gunicorn workers at the same moment: Redis' SET NX lets exactly one win
    store = RedisBreakerStore(redis_client)

    wins = await asyncio.gather(*[store.set_if_absent("trial", 5) for _ in range(20)])

    assert wins.count(True) == 1


async def test_parallel_failures_are_all_counted(redis_client: Redis) -> None:
    store = RedisBreakerStore(redis_client)

    await asyncio.gather(*[store.incr_with_ttl("count", 5) for _ in range(20)])

    assert await store.incr_with_ttl("count", 5) == 21


async def test_a_redis_error_becomes_a_store_error() -> None:
    dead = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.2)
    store = RedisBreakerStore(dead)
    try:
        for call in (
            store.get_many(["a"]),
            store.incr_with_ttl("a", 1),
            store.set("a", 1),
            store.set_if_absent("a", 1),
            store.delete("a"),
        ):
            with pytest.raises(BreakerStoreError):
                await call
    finally:
        await dead.aclose()
