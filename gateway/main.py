"""Build the gateway app: one shared HTTP client, its own health check, a catch-all route."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from starlette.responses import Response

from gateway.config import GatewaySettings, get_settings
from gateway.proxy import ReverseProxy
from gateway.request_log import RequestIdMiddleware, setup_logging

# Every method a client may use; OPTIONS for CORS preflights, HEAD for link checkers
METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


def build_http_client(settings: GatewaySettings) -> httpx.AsyncClient:
    """Create the client used for every call to the shortener (one, kept open)."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(settings.timeout, connect=settings.connect_timeout),
        # A redirect is the shortener's ANSWER (a short link!): give it to the client
        follow_redirects=False,
        # Internal call: never through an HTTP proxy from the environment
        trust_env=False,
    )


def create_app(settings: GatewaySettings | None = None) -> FastAPI:
    """Create the gateway.

    Args:
        settings: Settings to use; None = read GATEWAY_* variables and .env.
    """
    settings = settings or get_settings()
    setup_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with build_http_client(settings) as client:
            app.state.proxy = ReverseProxy(
                client, str(settings.upstream_url), settings.max_body_bytes
            )
            yield

    # No docs of its own: /docs and /openapi.json are the shortener's, passed through
    app = FastAPI(
        title="URL Shortener gateway",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(RequestIdMiddleware)

    @app.get("/gateway/health")
    async def health() -> dict[str, str]:
        """Answer if the gateway itself runs (Docker's healthcheck; checks nothing else)."""
        return {"status": "ok", "service": "gateway"}

    @app.api_route("/{path:path}", methods=METHODS, include_in_schema=False)
    async def pass_on(request: Request) -> Response:
        """Everything else goes to the shortener (unless it is internal-only)."""
        proxy: ReverseProxy = request.app.state.proxy
        return await proxy.forward(request)

    return app


# No "app = create_app()" here: GATEWAY_UPSTREAM_URL is required, so the app is built
# only when the server starts: uvicorn gateway.main:create_app --factory
