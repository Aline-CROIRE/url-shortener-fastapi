"""Request IDs and JSON logs for the Preview Service.

The shortener sends its X-Request-ID with every call. We keep it, put it in every
log line and send it back, so one user request can be followed in BOTH services'
logs. A small copy of the shortener's version, on purpose: services share
contracts (the header name), not code (docs/adr/0003).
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
request_id_var: ContextVar[str | None] = ContextVar("preview_request_id", default=None)

logger = logging.getLogger("preview_service.requests")


class JsonFormatter(logging.Formatter):
    """Write each log record as one JSON object on one line (easy for log collectors)."""

    def format(self, record: logging.LogRecord) -> str:
        """Return the record as JSON, with the current request id."""
        data = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).strftime(
                "%Y-%m-%dT%H:%M:%S.%f"
            )[:-3]
            + "Z",
            "level": record.levelname,
            "logger": record.name,
            "service": "preview",
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", None) or request_id_var.get(),
        }
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return json.dumps(data)


def setup_logging() -> None:
    """Send our loggers' records to stdout as JSON lines (once, however often called)."""
    service_logger = logging.getLogger("preview_service")
    if service_logger.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    service_logger.addHandler(handler)
    service_logger.setLevel(logging.INFO)


class RequestIdMiddleware(BaseHTTPMiddleware):
    """Keep (or make) the request id, log the request, return the id in the answer."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        """Bind the id for this request's log lines, then log method, path and status."""
        incoming = request.headers.get(REQUEST_ID_HEADER, "")
        request_id = incoming if REQUEST_ID_PATTERN.fullmatch(incoming) else uuid.uuid4().hex
        request_id_var.set(request_id)
        start = time.perf_counter()
        response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = request_id
        logger.info(
            "%s %s %s",
            request.method,
            request.url.path,  # the path of OUR endpoint, never the page being previewed
            response.status_code,
            extra={
                "request_id": request_id,
                "duration_ms": round((time.perf_counter() - start) * 1000, 2),
            },
        )
        return response
