"""Circuit breakers in front of the Preview Service client (Module 9, Phase 6).

CircuitBreakingPreviewClient is itself a PreviewClient that wraps another one (the
decorator pattern): the URL service does not know breakers exist.

Two kinds of breakers:
- "preview-service": the Preview Service itself is broken -> skip ALL previews;
- "preview-domain:<host>": ONE website keeps failing -> skip only that website.
An open breaker answers "skipped" at once: no network call, no waiting user.
"""

import logging
from urllib.parse import urlsplit

from app.clients.preview_client import Fault, PreviewClient, PreviewOutcome
from app.models.url import PreviewStatus
from app.resilience.circuit_breaker import BreakerPolicy, BreakerStore, CircuitBreaker

logger = logging.getLogger(__name__)

SERVICE_BREAKER = "preview-service"
DOMAIN_BREAKER_PREFIX = "preview-domain:"
MAX_HOST_LENGTH = 253  # the longest valid DNS name


def host_of(url: str) -> str | None:
    """Return the URL's host in lower case (one breaker per website), or None."""
    try:
        host = urlsplit(url).hostname  # already lower case
    except ValueError:
        return None
    return host if host and len(host) <= MAX_HOST_LENGTH else None


class CircuitBreakingPreviewClient:
    """A PreviewClient that skips calls while the service or the website is failing."""

    def __init__(self, inner: PreviewClient, store: BreakerStore, policy: BreakerPolicy) -> None:
        """Wrap the real client; the breakers keep their state in store (Redis)."""
        self._inner = inner
        self._store = store
        self._policy = policy
        self._service = CircuitBreaker(store, SERVICE_BREAKER, policy)

    async def fetch(self, url: str) -> PreviewOutcome:
        """Ask for the preview, unless a breaker says not to."""
        host = host_of(url)
        domain = self._domain_breaker(host) if host else None
        # The website's breaker first: a known-bad website must not use up the
        # service's one trial call when the service is HALF_OPEN
        if domain is not None and not await domain.allow():
            logger.info("Preview skipped: circuit open for %s", host)
            return PreviewOutcome.skipped()
        if not await self._service.allow():
            logger.info("Preview skipped: circuit open for the Preview Service")
            return PreviewOutcome.skipped()

        outcome = await self._inner.fetch(url)
        await self._record(outcome, domain)
        return outcome

    def _domain_breaker(self, host: str) -> CircuitBreaker:
        """Return the breaker of one website (cheap: its state lives in the store)."""
        return CircuitBreaker(self._store, DOMAIN_BREAKER_PREFIX + host, self._policy)

    async def _record(self, outcome: PreviewOutcome, domain: CircuitBreaker | None) -> None:
        """Tell each breaker how the call went (only the one to blame gets a failure)."""
        if outcome.fault is Fault.SERVICE:
            await self._service.record_failure()  # we learned nothing about the website
            return
        await self._service.record_success()  # the service answered properly
        if domain is None:
            return
        if outcome.fault is Fault.TARGET:
            await domain.record_failure()
        elif outcome.status is PreviewStatus.OK:
            await domain.record_success()
