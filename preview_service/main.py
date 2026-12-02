"""Build the Preview Service app: settings, one shared HTTP client, routes, error answers."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from preview_service.api import health, preview
from preview_service.config import PreviewSettings, get_settings
from preview_service.request_log import RequestIdMiddleware, setup_logging
from preview_service.services.errors import PreviewError
from preview_service.services.fetcher import PageFetcher
from preview_service.services.url_safety import Resolver, UrlGuard, system_resolver


def build_http_client(settings: PreviewSettings) -> httpx.AsyncClient:
    """Create the httpx client used for every outgoing request."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(
            connect=settings.connect_timeout,
            read=settings.read_timeout,
            write=settings.read_timeout,
            pool=settings.connect_timeout,
        ),
        # We follow redirects ourselves, so each new address is checked first
        follow_redirects=False,
        # Ignore HTTP_PROXY / HTTPS_PROXY variables: a proxy would undo the IP pinning
        trust_env=False,
        # No kept-alive connections: every fetch is to a different, untrusted site,
        # and a reused connection would skip the checks of a new request
        limits=httpx.Limits(max_keepalive_connections=0),
        headers={
            "User-Agent": settings.user_agent,
            "Accept": "text/html,application/xhtml+xml",
            # Uncompressed answers: a small gzip "bomb" cannot expand to gigabytes
            "Accept-Encoding": "identity",
        },
    )


def error_response(
    status_code: int, code: str, message: str, details: object = None
) -> JSONResponse:
    """Return an error in the same JSON shape as the shortener uses."""
    body = {"error": {"code": code, "message": message, "details": details}}
    return JSONResponse(status_code=status_code, content=jsonable_encoder(body))


def create_app(
    settings: PreviewSettings | None = None, resolver: Resolver = system_resolver
) -> FastAPI:
    """Create the Preview Service.

    Args:
        settings: Settings to use; None = read PREVIEW_* variables and .env.
        resolver: How host names become IPs; tests pass a fake one (no network).
    """
    settings = settings or get_settings()
    setup_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # ONE client for the whole life of the app: creating one per request would
        # throw away its connection pool and TLS setup every time
        async with build_http_client(settings) as client:
            app.state.fetcher = PageFetcher(client, UrlGuard(resolver), settings)
            yield  # the app handles requests here
        # Leaving "async with" closes the client and its connections

    app = FastAPI(
        title=settings.app_name,
        version="1.0.0",
        summary="Fetch a web page's title, description and favicon.",
        lifespan=lifespan,
    )

    app.add_middleware(RequestIdMiddleware)

    @app.exception_handler(PreviewError)
    async def preview_error_handler(request: Request, error: PreviewError) -> JSONResponse:
        return error_response(error.http_status, error.code, error.message)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        return error_response(422, "validation_error", "Invalid request.", error.errors())

    app.include_router(health.router)
    app.include_router(preview.router)
    return app


app = create_app()
