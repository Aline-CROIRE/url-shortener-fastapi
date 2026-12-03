"""Find another service's address: fixed, or looked up in Consul (Module 9, Phase 7).

Consul is a phone book that only lists HEALTHY instances (it checks each one's
/health every 10 s). We ask it which Preview Service instances are healthy, pick
one at random (client-side load balancing), and remember the list for a few
seconds so we don't ask on every request.

When Consul cannot be reached we keep using the last list ("stale but useful"), or
the fixed PREVIEW_SERVICE_URL if we never had one.
"""

import logging
import random
import time
from collections.abc import Callable, Sequence
from typing import Protocol

import httpx
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

logger = logging.getLogger(__name__)


class ServiceLocator(Protocol):
    """Anything that can tell where a service is right now."""

    async def base_url(self) -> str | None:
        """Return e.g. "http://10.0.0.7:8001", or None if no instance is available."""
        ...


class StaticLocator:
    """Always the same address (PREVIEW_DISCOVERY=static)."""

    def __init__(self, url: str) -> None:
        """Keep the address; empty = none."""
        self._url = url

    async def base_url(self) -> str | None:
        """Return the fixed address."""
        return self._url or None


# ---- the parts of Consul's /v1/health/service/<name> answer that we use ----


class ConsulNode(BaseModel):
    """The machine (Consul agent) an instance runs on."""

    Address: str = ""


class ConsulService(BaseModel):
    """One registered instance."""

    Address: str = ""
    Port: int = Field(ge=1, le=65535)


class ConsulEntry(BaseModel):
    """One element of the answer list."""

    Node: ConsulNode = ConsulNode()
    Service: ConsulService


CONSUL_ANSWER = TypeAdapter(list[ConsulEntry])


def instance_url(entry: ConsulEntry) -> str:
    """Build http://host:port; the node's address if the service gave none."""
    host = entry.Service.Address or entry.Node.Address
    if ":" in host:  # IPv6 needs brackets in a URL
        host = f"[{host}]"
    return f"http://{host}:{entry.Service.Port}"


class ConsulLocator:
    """Healthy instances from Consul, chosen at random, cached for a few seconds."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        consul_url: str,
        service: str,
        *,
        token: str = "",
        cache_seconds: float = 10,
        fallback_url: str = "",
        clock: Callable[[], float] = time.monotonic,
        choose: Callable[[Sequence[str]], str] = random.choice,
    ) -> None:
        """Keep the settings; clock and choose are replaceable in tests."""
        self._client = client
        self._endpoint = f"{consul_url.rstrip('/')}/v1/health/service/{service}"
        self._headers = {"X-Consul-Token": token} if token else {}
        self._cache_seconds = cache_seconds
        self._fallback_url = fallback_url or None
        self._clock = clock
        self._choose = choose
        self._known: list[str] | None = None  # None = Consul never answered
        self._next_check = 0.0

    async def base_url(self) -> str | None:
        """Return one healthy instance, the fallback, or None."""
        if self._clock() >= self._next_check:
            await self._refresh()
        if self._known is None:  # Consul never answered: the fixed address, if any
            return self._fallback_url
        return self._choose(self._known) if self._known else None

    async def _refresh(self) -> None:
        """Ask Consul again; on failure keep the old list. Wait cache_seconds either way."""
        self._next_check = self._clock() + self._cache_seconds  # don't hammer a dead Consul
        try:
            response = await self._client.get(
                self._endpoint, params={"passing": "true"}, headers=self._headers
            )
            response.raise_for_status()
            entries = CONSUL_ANSWER.validate_json(response.content)
        except (httpx.HTTPError, ValidationError) as error:
            logger.warning(
                "Consul unavailable (%s): using %s",
                type(error).__name__,
                "the last known instances" if self._known is not None else "the fallback address",
            )
            return
        self._known = [instance_url(entry) for entry in entries]
