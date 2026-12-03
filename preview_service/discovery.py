"""Register this Preview Service instance in Consul (Module 9, Phase 7).

Consul is a phone book of services. Each instance writes its own entry (name,
address, port) plus a health check. Consul then calls GET /health every 10 s and
only shows HEALTHY instances to callers. Nothing here may stop the service: if
Consul is down we keep trying in the background and log a warning.

Uses Consul's HTTP API directly (no client library):
    PUT /v1/agent/service/register
    PUT /v1/agent/service/deregister/<id>
"""

import asyncio
import logging
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Self

import httpx

from preview_service.config import PreviewSettings

logger = logging.getLogger(__name__)

CHECK_INTERVAL = "10s"  # how often Consul calls /health
CHECK_TIMEOUT = "2s"  # an answer slower than this counts as unhealthy
DEREGISTER_AFTER = "1m"  # unhealthy this long = removed (a crashed instance)
RETRY_SECONDS = 2.0  # Consul not reachable yet: try again soon

Sleep = Callable[[float], Awaitable[None]]


def own_address() -> str:
    """Return this container's IP on its network (what other containers can reach)."""
    return socket.gethostbyname(socket.gethostname())


def host_for_url(address: str) -> str:
    """Put an IPv6 address in brackets, as URLs require (fd00::5 -> [fd00::5])."""
    return f"[{address}]" if ":" in address else address


@dataclass(frozen=True)
class Registration:
    """This instance's entry in Consul's phone book."""

    service_id: str  # unique per instance, e.g. preview-<container id>
    name: str  # what callers look up: "preview"
    address: str
    port: int

    @classmethod
    def from_settings(cls, settings: PreviewSettings, hostname: str | None = None) -> Self:
        """Build the entry; the container's hostname (its id) makes the ID unique."""
        hostname = hostname or socket.gethostname()
        return cls(
            service_id=f"{settings.service_name}-{hostname}",
            name=settings.service_name,
            address=settings.advertise_address or own_address(),
            port=settings.advertise_port,
        )

    def payload(self) -> dict[str, Any]:
        """Return the JSON body Consul's register endpoint expects."""
        return {
            "ID": self.service_id,
            "Name": self.name,
            "Address": self.address,
            "Port": self.port,
            "Check": {
                "HTTP": f"http://{host_for_url(self.address)}:{self.port}/health",
                "Interval": CHECK_INTERVAL,
                "Timeout": CHECK_TIMEOUT,
                "DeregisterCriticalServiceAfter": DEREGISTER_AFTER,
            },
        }


class ConsulRegistrar:
    """Writes (and removes) this instance's entry in Consul. Never raises."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        consul_url: str,
        registration: Registration,
        *,
        token: str = "",
        refresh_seconds: float = 30,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        """Keep what is needed to talk to Consul; sleep is replaceable in tests."""
        self._client = client
        self._consul = consul_url.rstrip("/")
        self._registration = registration
        self._headers = {"X-Consul-Token": token} if token else {}
        self._refresh_seconds = refresh_seconds
        self._sleep = sleep

    async def register(self) -> bool:
        """Write our entry (PUT is idempotent: the same entry again changes nothing)."""
        try:
            response = await self._client.put(
                f"{self._consul}/v1/agent/service/register",
                json=self._registration.payload(),
                headers=self._headers,
            )
            response.raise_for_status()
        except httpx.HTTPError as error:
            logger.warning("Consul registration failed: %s", type(error).__name__)
            return False
        return True

    async def deregister(self) -> None:
        """Remove our entry at shutdown, so callers stop at once (not after 1 minute)."""
        service_id = self._registration.service_id
        try:
            await self._client.put(
                f"{self._consul}/v1/agent/service/deregister/{service_id}",
                headers=self._headers,
            )
        except httpx.HTTPError as error:
            logger.warning("Consul deregistration failed: %s", type(error).__name__)

    async def keep_registered(self) -> None:
        """Register now and again every refresh_seconds, forever (a background task).

        Consul started after us, or restarted and forgot us (dev mode keeps nothing
        on disk): the next round writes the entry again.
        """
        registered = False
        while True:
            ok = await self.register()
            if ok and not registered:
                logger.info("Registered in Consul as %s", self._registration.service_id)
            registered = ok
            await self._sleep(self._refresh_seconds if ok else RETRY_SECONDS)
