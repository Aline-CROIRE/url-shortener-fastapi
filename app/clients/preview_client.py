"""Talk to the URL Preview Service (a separate app) over HTTP.

The URL service depends on the PreviewClient INTERFACE (a Protocol), not on httpx:
tests can pass a fake, and Phase 7 can swap how the service is found, without
touching the URL service (dependency inversion, the "D" of SOLID).

Retries (Phase 5) live here too, so the URL service never sees them: TEMPORARY
failures are tried again after a short random wait that grows each time
(exponential backoff with full jitter), always inside the one time budget.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol, Self
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ValidationError
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    stop_before_delay,
    wait_random_exponential,
)

from app.clients.discovery import ServiceLocator, StaticLocator
from app.core.config import Settings
from app.core.logging import request_id_var
from app.core.middleware import REQUEST_ID_HEADER
from app.models.url import PreviewStatus

logger = logging.getLogger(__name__)

PREVIEW_PATH = "/api/v1/preview"
# Our column sizes: another service's data is cut to fit, never trusted blindly
TITLE_MAX_LENGTH = 255
DESCRIPTION_MAX_LENGTH = 1000
FAVICON_MAX_LENGTH = 2048
# Answers that mean "try again later": the website (502, 504) or the service (503)
# had a temporary problem. 4xx is a decision and 500 a bug: the same every time
RETRY_STATUSES = frozenset({502, 503, 504})

Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class RetryPolicy:
    """How often and how patiently to try again (see the PREVIEW_RETRY_* settings)."""

    attempts: int = 3  # tries in total; 1 = no retry
    base_seconds: float = 0.1  # ceiling of the first wait; it doubles each time
    max_seconds: float = 1.0  # no wait is ever longer than this

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        """Build the policy from the app's settings."""
        return cls(
            attempts=settings.preview_retry_attempts,
            base_seconds=settings.preview_retry_base_seconds,
            max_seconds=settings.preview_retry_max_seconds,
        )


class RetryableAnswerError(Exception):
    """The Preview Service answered 502/503/504: worth one more try."""

    def __init__(self, response: httpx.Response) -> None:
        """Keep the answer, so the last one can still be reported."""
        super().__init__(f"Preview Service answered {response.status_code}")
        self.response = response


class NoInstanceError(Exception):
    """Service discovery knows no healthy Preview Service instance right now."""


def is_temporary(error: BaseException) -> bool:
    """Tell whether a second try a moment later can fix this failure.

    A refused or dropped connection (the service is restarting) or a 502/503/504
    answer. NOT a timeout: a slow service only gets slower if callers send the
    same work again.
    """
    if isinstance(error, httpx.TimeoutException):
        return False
    return isinstance(error, RetryableAnswerError | httpx.TransportError)


def describe(error: BaseException | None) -> str:
    """Describe a failure in a few safe words for the logs."""
    if isinstance(error, RetryableAnswerError):
        return str(error)  # "Preview Service answered 503"
    return type(error).__name__  # "ConnectError"


class Fault(StrEnum):
    """Who is to blame for a failed preview (each one has its own circuit breaker)."""

    SERVICE = "service"  # the Preview Service: down, 500, 503, a broken answer
    TARGET = "target"  # the website: it failed (502) or was too slow (504, timeout)


@dataclass(frozen=True)
class PreviewOutcome:
    """The result of asking for a preview. A failure is a value, not an exception."""

    status: PreviewStatus
    title: str | None = None
    description: str | None = None
    favicon: str | None = None
    fetched_at: datetime | None = None
    fault: Fault | None = None  # None: success, or a decision like 422 blocked_url

    @classmethod
    def failed(cls, fault: Fault | None = None) -> Self:
        """No preview: the service or the website failed. The URL is created anyway."""
        return cls(status=PreviewStatus.FAILED, fault=fault)

    @classmethod
    def skipped(cls) -> Self:
        """Not even tried: a circuit breaker is open (the service or website is failing)."""
        return cls(status=PreviewStatus.SKIPPED)


def fault_of_status(status_code: int) -> Fault | None:
    """Blame for a non-200 answer: 502/504 = the website, 4xx = nobody, else the service."""
    if status_code in (httpx.codes.BAD_GATEWAY, httpx.codes.GATEWAY_TIMEOUT):
        return Fault.TARGET
    if 400 <= status_code < 500:  # a decision (blocked_url, not_html...): same every time
        return None
    return Fault.SERVICE  # 500 (a bug), 503 (overloaded), or anything unexpected


def fault_of_error(error: Exception) -> Fault:
    """Blame for a call that got no answer at all.

    Could not CONNECT (refused, or no answer within the short connect timeout):
    the Preview Service is down. Connected, but the answer was too slow: the
    service was busy fetching the website, so the website is to blame.
    """
    if isinstance(error, httpx.ConnectError | httpx.ConnectTimeout):
        return Fault.SERVICE
    if isinstance(error, TimeoutError | httpx.TimeoutException):
        return Fault.TARGET
    return Fault.SERVICE  # dropped connection, broken HTTP: the service misbehaved


class PreviewClient(Protocol):
    """Anything that can get a preview for a URL."""

    async def fetch(self, url: str) -> PreviewOutcome:
        """Return the page's preview. Must never raise: a preview is a nice extra."""
        ...


class PreviewAnswer(BaseModel):
    """The Preview Service's JSON answer (only the fields we use)."""

    title: str | None = None
    description: str | None = None
    favicon: str | None = None
    fetched_at: datetime


def cut(text: str | None, max_length: int) -> str | None:
    """Cut text to max_length; empty -> None."""
    if not text:
        return None
    return text[:max_length]


def safe_favicon(url: str | None) -> str | None:
    """Keep only an absolute http(s) URL that fits the column.

    A frontend shows it as <img src="...">: "javascript:" or "data:" URLs are dropped.
    """
    if not url or len(url) > FAVICON_MAX_LENGTH:
        return None
    parts = urlsplit(url)
    return url if parts.scheme in ("http", "https") and parts.netloc else None


class HttpPreviewClient:
    """PreviewClient that calls POST /api/v1/preview on the Preview Service."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        service: str | ServiceLocator,
        timeout_seconds: float,
        retry: RetryPolicy | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        """Use the shared httpx client (made once, in the app's lifespan).

        Args:
            client: The shared httpx client.
            service: Where the Preview Service is: a fixed address such as
                http://preview:8001, or a locator (e.g. Consul) asked on every attempt.
            timeout_seconds: The whole budget: every attempt AND every wait.
            retry: How to try again; default RetryPolicy().
            sleep: How to wait (tests pass a fake to stay instant).
        """
        self._client = client
        self._locator = StaticLocator(service) if isinstance(service, str) else service
        self._timeout = timeout_seconds
        self._retry = retry or RetryPolicy()
        self._sleep = sleep

    async def fetch(self, url: str) -> PreviewOutcome:
        """Ask the Preview Service; any problem gives a FAILED outcome (and a log line)."""
        # Same request id as the user's request: both services' logs can be matched
        request_id = request_id_var.get()
        headers = {REQUEST_ID_HEADER: request_id} if request_id else {}
        try:
            # One deadline for the whole call: all attempts and all waits together
            async with asyncio.timeout(self._timeout):
                response: httpx.Response = await self._retrying()(self._post, url, headers)
        except RetryableAnswerError as error:  # still 502/503/504 after the last try
            response = error.response
        except NoInstanceError:
            logger.warning("No healthy Preview Service instance to call")
            return PreviewOutcome.failed(Fault.SERVICE)
        except (TimeoutError, httpx.HTTPError) as error:
            logger.warning("Preview Service unreachable: %s", type(error).__name__)
            return PreviewOutcome.failed(fault_of_error(error))

        if response.status_code != httpx.codes.OK:
            logger.info("No preview: the Preview Service answered %s", response.status_code)
            return PreviewOutcome.failed(fault_of_status(response.status_code))
        try:
            answer = PreviewAnswer.model_validate_json(response.content)
        except ValidationError:
            logger.warning("Preview Service sent an answer we do not understand")
            return PreviewOutcome.failed(Fault.SERVICE)  # it broke our contract
        return PreviewOutcome(
            status=PreviewStatus.OK,
            title=cut(answer.title, TITLE_MAX_LENGTH),
            description=cut(answer.description, DESCRIPTION_MAX_LENGTH),
            favicon=safe_favicon(answer.favicon),
            fetched_at=answer.fetched_at,
        )

    async def _post(self, url: str, headers: dict[str, str]) -> httpx.Response:
        """ONE attempt. A 502/503/504 answer is raised, so tenacity can retry it.

        The address is looked up on EVERY attempt: with several instances, a retry
        can go to a different (healthy) one.
        """
        base_url = await self._locator.base_url()
        if base_url is None:
            raise NoInstanceError
        endpoint = base_url.rstrip("/") + PREVIEW_PATH
        response = await self._client.post(endpoint, json={"url": url}, headers=headers)
        if response.status_code in RETRY_STATUSES:
            raise RetryableAnswerError(response)
        return response

    def _retrying(self) -> AsyncRetrying:
        """Build the retry rules (a fresh object per call: it counts this call's attempts)."""
        return AsyncRetrying(
            # Stop at the last attempt, or earlier if the next wait would end past
            # the budget (no point sleeping when there is no time left to try)
            stop=stop_after_attempt(self._retry.attempts) | stop_before_delay(self._timeout),
            # Full jitter: random between 0 and base x 2^n, capped at max
            wait=wait_random_exponential(
                multiplier=self._retry.base_seconds, max=self._retry.max_seconds
            ),
            retry=retry_if_exception(is_temporary),
            before_sleep=self._log_retry,
            sleep=self._sleep,
            reraise=True,  # give back the real last error, not tenacity's RetryError
        )

    def _log_retry(self, state: RetryCallState) -> None:
        """One log line before each wait (with the request id, like every log line)."""
        error = state.outcome.exception() if state.outcome else None
        wait = state.next_action.sleep if state.next_action else 0.0
        logger.warning(
            "Preview Service attempt %d of %d failed (%s); trying again in %.2f s",
            state.attempt_number,
            self._retry.attempts,
            describe(error),
            wait,
        )
