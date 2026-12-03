"""A hand-written circuit breaker whose state lives in Redis (shared by every worker).

Like the fuse box at home: when a service keeps failing, the breaker "trips" and
calls are refused at once (no waiting, no load on the sick service). After a pause
ONE trial call is allowed: it works -> back to normal; it fails -> trip again.

    CLOSED --(failure_threshold failures inside window_seconds)--> OPEN
    OPEN --(open_seconds later)--> HALF_OPEN
    HALF_OPEN --(the one trial works)--> CLOSED
    HALF_OPEN --(the trial fails)--> OPEN

State = four small keys per breaker, and their TTLs are the timers:
    cb:<name>:failures  counter, lives window_seconds    (fixed window)
    cb:<name>:open      flag, lives open_seconds         (exists = OPEN)
    cb:<name>:tripped   flag, "must prove itself"        (exists, no open = HALF_OPEN)
    cb:<name>:trial     flag, lives trial_seconds        (who is doing the one trial)
Every step is ONE atomic Redis command (INCR, SET NX...), so many Gunicorn workers
can share a breaker without a lock.

A breaker must never become a new way to fail: if its store (Redis) is down,
it lets calls through ("fail open") and logs a warning.
"""

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, Self

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import Settings

logger = logging.getLogger(__name__)

# How long a tripped breaker remembers that it must prove itself (cleanup only)
TRIPPED_SECONDS = 24 * 60 * 60


class BreakerState(StrEnum):
    """The three states of a circuit breaker."""

    CLOSED = "closed"  # normal: calls go through, failures are counted
    OPEN = "open"  # tripped: calls are refused at once
    HALF_OPEN = "half_open"  # testing: one trial call at a time


@dataclass(frozen=True)
class BreakerPolicy:
    """When a breaker trips and how long it stays open (PREVIEW_BREAKER_* settings)."""

    failure_threshold: int = 5  # failures in a row (inside the window) that trip it
    window_seconds: float = 60  # failures older than this are forgotten
    open_seconds: float = 30  # how long calls are refused before a trial
    trial_seconds: float = 5  # how long one trial may take before another may try

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        """Build the policy; a trial gets as long as one preview call may take."""
        return cls(
            failure_threshold=settings.preview_breaker_failures,
            window_seconds=settings.preview_breaker_window_seconds,
            open_seconds=settings.preview_breaker_open_seconds,
            trial_seconds=settings.preview_timeout_seconds,
        )


class BreakerStoreError(Exception):
    """The breaker's store (Redis) could not be reached."""


class BreakerStore(Protocol):
    """The five small operations a breaker needs. Values are strings ("1", "3")."""

    async def get_many(self, keys: list[str]) -> list[str | None]:
        """Return each key's value, or None if it does not exist (or expired)."""
        ...

    async def incr_with_ttl(self, key: str, seconds: float) -> int:
        """Add 1 and return the new count; a NEW counter expires after seconds."""
        ...

    async def set(self, key: str, seconds: float) -> None:
        """Set a flag that disappears after seconds."""
        ...

    async def set_if_absent(self, key: str, seconds: float) -> bool:
        """Set a flag only if it does not exist yet; True = we set it (we won)."""
        ...

    async def delete(self, *keys: str) -> None:
        """Remove the keys (missing keys are fine)."""
        ...


class CircuitBreaker:
    """One named breaker, e.g. "preview-service" or "preview-domain:example.com"."""

    def __init__(self, store: BreakerStore, name: str, policy: BreakerPolicy) -> None:
        """Keep the store and the policy; build this breaker's key names."""
        self.name = name
        self._store = store
        self._policy = policy
        prefix = f"cb:{name}"
        self._failures = f"{prefix}:failures"
        self._open = f"{prefix}:open"
        self._tripped = f"{prefix}:tripped"
        self._trial = f"{prefix}:trial"

    async def allow(self) -> bool:
        """Return True if a call may go out now."""
        try:
            is_open, tripped = await self._store.get_many([self._open, self._tripped])
            if is_open:
                return False
            if tripped:  # HALF_OPEN: only the caller that wins the trial flag may try
                return await self._store.set_if_absent(self._trial, self._policy.trial_seconds)
            return True
        except BreakerStoreError:
            logger.warning("Circuit %s: store unavailable, call let through", self.name)
            return True

    async def record_success(self) -> None:
        """Record a call that worked: forget the failures; a good trial closes the breaker."""
        try:
            (tripped,) = await self._store.get_many([self._tripped])
            await self._store.delete(self._failures, self._tripped, self._trial)
        except BreakerStoreError:
            logger.warning("Circuit %s: store unavailable, success not recorded", self.name)
            return
        if tripped:
            logger.info("Circuit %s CLOSED: the trial call worked", self.name)

    async def record_failure(self) -> None:
        """Record a failed call: count it; trip at the threshold (or after a failed trial)."""
        try:
            (tripped,) = await self._store.get_many([self._tripped])
            if tripped:  # HALF_OPEN and the trial failed: straight back to OPEN
                await self._store.set(self._open, self._policy.open_seconds)
                await self._store.delete(self._trial)
                logger.warning(
                    "Circuit %s OPEN again for %s s: the trial call failed",
                    self.name,
                    self._policy.open_seconds,
                )
                return
            failures = await self._store.incr_with_ttl(self._failures, self._policy.window_seconds)
            if failures >= self._policy.failure_threshold:
                await self._trip(failures)
        except BreakerStoreError:
            logger.warning("Circuit %s: store unavailable, failure not recorded", self.name)

    async def state(self) -> BreakerState:
        """Return the current state (CLOSED when the store cannot be read)."""
        try:
            is_open, tripped = await self._store.get_many([self._open, self._tripped])
        except BreakerStoreError:
            return BreakerState.CLOSED
        if is_open:
            return BreakerState.OPEN
        return BreakerState.HALF_OPEN if tripped else BreakerState.CLOSED

    async def _trip(self, failures: int) -> None:
        """Trip (CLOSED -> OPEN): refuse calls for open_seconds, then allow one trial."""
        await self._store.set(self._open, self._policy.open_seconds)
        await self._store.set(self._tripped, TRIPPED_SECONDS)
        await self._store.delete(self._failures)
        logger.warning(
            "Circuit %s OPEN for %s s after %d failures",
            self.name,
            self._policy.open_seconds,
            failures,
        )


# ---------------------------------------------------------------------- stores


def milliseconds(seconds: float) -> int:
    """Seconds -> whole milliseconds for Redis PX/PEXPIRE (at least 1)."""
    return max(1, round(seconds * 1000))


@contextmanager
def store_errors() -> Iterator[None]:
    """Turn any Redis problem into a BreakerStoreError (the breaker then fails open)."""
    try:
        yield
    except (RedisError, OSError) as error:
        raise BreakerStoreError(str(error)) from error


class RedisBreakerStore:
    """Breaker state in Redis: shared by every worker and every copy of the app."""

    def __init__(self, client: Redis) -> None:
        """Use the app's Redis client (the redirect cache's, DB 0)."""
        self._client = client

    async def get_many(self, keys: list[str]) -> list[str | None]:
        """MGET: all the keys in one round trip (as text, whatever the client returns)."""
        with store_errors():
            values: list[bytes | str | None] = await self._client.mget(keys)
        return [value.decode() if isinstance(value, bytes) else value for value in values]

    async def incr_with_ttl(self, key: str, seconds: float) -> int:
        """INCR + PEXPIRE NX in one transaction (MULTI/EXEC).

        NX: only a NEW counter gets a TTL, so later failures never push the end of
        the window further away (a fixed window).
        """
        with store_errors():
            async with self._client.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.pexpire(key, milliseconds(seconds), nx=True)
                count, _ = await pipe.execute()
            return int(count)

    async def set(self, key: str, seconds: float) -> None:
        """SET key 1 PX ms: Redis deletes the flag by itself when the time is up."""
        with store_errors():
            await self._client.set(key, "1", px=milliseconds(seconds))

    async def set_if_absent(self, key: str, seconds: float) -> bool:
        """SET key 1 NX PX ms: atomic, so exactly ONE of many callers wins."""
        with store_errors():
            return bool(await self._client.set(key, "1", px=milliseconds(seconds), nx=True))

    async def delete(self, *keys: str) -> None:
        """DEL the keys."""
        with store_errors():
            await self._client.delete(*keys)


class MemoryBreakerStore:
    """Breaker state in this process only (no REDIS_URL, and the tests).

    Each worker then has its own breaker: fine for development, not for production.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic, max_keys: int = 10_000) -> None:
        """Keep values with their expiry time; clock is replaceable in tests."""
        self._clock = clock
        self._max_keys = max_keys
        self._values: dict[str, tuple[int, float]] = {}  # key -> (value, expires at)

    def size(self) -> int:
        """Return how many keys are stored (expired ones included until cleaned)."""
        return len(self._values)

    def _get(self, key: str) -> int | None:
        entry = self._values.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at <= self._clock():
            del self._values[key]
            return None
        return value

    def _put(self, key: str, value: int, seconds: float) -> None:
        if len(self._values) >= self._max_keys:  # one breaker per website: keep it small
            now = self._clock()
            self._values = {k: v for k, v in self._values.items() if v[1] > now}
        self._values[key] = (value, self._clock() + seconds)

    async def get_many(self, keys: list[str]) -> list[str | None]:
        """Return each live key's value as a string, like Redis."""
        return [None if (value := self._get(key)) is None else str(value) for key in keys]

    async def incr_with_ttl(self, key: str, seconds: float) -> int:
        """Add 1; only a new counter gets an expiry (fixed window)."""
        current = self._get(key)
        if current is None:
            self._put(key, 1, seconds)
            return 1
        self._values[key] = (current + 1, self._values[key][1])
        return current + 1

    async def set(self, key: str, seconds: float) -> None:
        """Set a flag that expires after seconds."""
        self._put(key, 1, seconds)

    async def set_if_absent(self, key: str, seconds: float) -> bool:
        """Set a flag only if it is not there yet."""
        if self._get(key) is not None:
            return False
        self._put(key, 1, seconds)
        return True

    async def delete(self, *keys: str) -> None:
        """Remove the keys."""
        for key in keys:
            self._values.pop(key, None)
