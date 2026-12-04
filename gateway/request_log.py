"""Request IDs and JSON logs for the gateway.

The gateway is where a request ENTERS our system, so this is where its id is born
(or a plain one from the client is kept). The id goes to the shortener, which sends
it on to the Preview Service: one id in every service's logs.
A small copy of the other services' version, on purpose: services share contracts
(the header name), not code (docs/adr/0003).
"""

import json
import logging
import re
import time
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

REQUEST_ID_HEADER = "X-Request-ID"
# Only plain, short ids are kept: anything else could forge or flood our logs
REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,128}")

# One value PER REQUEST, even with many requests running at the same time
request_id_var: ContextVar[str] = ContextVar("gateway_request_id", default="")

logger = logging.getLogger("gateway.requests")


class JsonFormatter(logging.Formatter):
    """Write each log record as one JSON object on one line."""

    def format(self, record: logging.LogRecord) -> str:
        """Return the record as JSON, with the current request id."""
        data = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).strftime(
                "%Y-%m-%dT%H:%M:%S.%f"
            )[:-3]
            + "Z",
            "level": record.levelname,
            "logger": record.name,
            "service": "gateway",
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", None) or request_id_var.get() or None,
            "duration_ms": getattr(record, "duration_ms", None),
        }
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return json.dumps(data)


def setup_logging() -> None:
    """Send the gateway's log records to stdout as JSON lines (once)."""
    gateway_logger = logging.getLogger("gateway")
    if gateway_logger.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    gateway_logger.addHandler(handler)
    gateway_logger.setLevel(logging.INFO)


class RequestIdMiddleware(BaseHTTPMiddleware):
    """Keep (or make) the request id, log the request, return the id in the answer."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        """Bind the id for this request, then log method, path (no query) and status."""
        incoming = request.headers.get(REQUEST_ID_HEADER, "")
        request_id = incoming if REQUEST_ID_PATTERN.fullmatch(incoming) else uuid.uuid4().hex
        request_id_var.set(request_id)
        start = time.perf_counter()
        response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = request_id
        logger.info(
            "%s %s %s",
            request.method,
            request.url.path,  # never the query string: it can hold tokens or emails
            response.status_code,
            extra={
                "request_id": request_id,
                "duration_ms": round((time.perf_counter() - start) * 1000, 2),
            },
        )
        return response
