"""A small reverse proxy: pass each public request on to the shortener (Module 9, Phase 8).

Like the reception desk of an office building: every visitor comes in through ONE
door. The desk gives each visit a ticket number (X-Request-ID), writes down who
really came in (X-Forwarded-For: forged badges are thrown away), refuses parcels
that are too big (413), never lets anyone into the server room (/metrics) or the
staff-only lab (/api/v1/preview), and carries the message to the right office.

What a proxy must get right:
- hop-by-hop headers (Connection, Keep-Alive, ...) describe ONE connection and are
  never passed on (RFC 9110, section 7.6.1);
- redirects are given back to the client, never followed by the proxy;
- the body is passed on byte for byte (a gzip answer stays gzip).
"""

import posixpath
from urllib.parse import unquote

import httpx
from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from gateway.request_log import REQUEST_ID_HEADER, request_id_var

# Only reachable INSIDE the network. /api/v1/preview: internal by decision (our
# server must never be a free web fetcher). /metrics: only Prometheus reads it.
INTERNAL_PATHS = ("/api/v1/preview", "/metrics")

# Headers about ONE connection: never passed on, in either direction
HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
# Headers the gateway sets itself: a client's own values are thrown away
SET_BY_GATEWAY = frozenset(
    {
        "host",
        "content-length",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-request-id",
    }
)


class BodyTooLargeError(Exception):
    """The request body is larger than the gateway lets in."""


def error_response(status_code: int, code: str, message: str) -> JSONResponse:
    """Return an error in the same JSON shape as the shortener uses."""
    body = {"error": {"code": code, "message": message, "details": None}}
    return JSONResponse(status_code=status_code, content=jsonable_encoder(body))


def is_internal(path: str) -> bool:
    """Tell whether the path is (or is inside) an internal-only endpoint."""
    path = path.rstrip("/") or "/"
    return any(path == internal or path.startswith(internal + "/") for internal in INTERNAL_PATHS)


def reaches_internal(url: httpx.URL) -> bool:
    """Check the path the request will REALLY reach, two ways.

    1. The path httpx sends (it already resolves "/api/../metrics" to "/metrics").
    2. The same path fully decoded and resolved, as another server might read it
       ("/api/%2e%2e/metrics" -> "/metrics", "/api/v1/%70review" -> "/api/v1/preview").
    """
    decoded = posixpath.normpath(unquote(url.raw_path.split(b"?")[0].decode("latin-1")))
    return is_internal(url.path) or is_internal(decoded)


def connection_named(headers: httpx.Headers) -> set[str]:
    """Header names listed in Connection: they are hop-by-hop too ("Connection: X-Foo")."""
    names = (
        name.strip().lower()
        for value in headers.get_list("connection")
        for name in value.split(",")
    )
    return {name for name in names if name}


def headers_to_pass_on(headers: httpx.Headers, also_drop: frozenset[str]) -> list[tuple[str, str]]:
    """Copy the headers, without hop-by-hop ones and without those in also_drop."""
    drop = HOP_BY_HOP | also_drop | connection_named(headers)
    return [(name, value) for name, value in headers.multi_items() if name.lower() not in drop]


async def read_body(request: Request, limit: int) -> bytes:
    """Read the request body, stopping as soon as it passes limit bytes.

    Content-Length can be missing (chunked upload) or a lie, so the bytes are
    counted as they arrive: at most limit bytes are ever held in memory.
    """
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise BodyTooLargeError
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise BodyTooLargeError
    return bytes(body)


class ReverseProxy:
    """Pass requests on to one upstream (the shortener) and give its answers back."""

    def __init__(self, client: httpx.AsyncClient, upstream_url: str, max_body_bytes: int) -> None:
        """Use the shared httpx client (made once, in the gateway's lifespan)."""
        self._client = client
        self._upstream = upstream_url.rstrip("/")
        self._max_body_bytes = max_body_bytes

    def target(self, request: Request) -> httpx.URL:
        """Build the upstream URL from the RAW path and query, as the client sent them."""
        raw_path = request.scope.get("raw_path") or request.url.path.encode()
        query = request.scope.get("query_string", b"")
        path = raw_path.decode("latin-1") + ("?" + query.decode("latin-1") if query else "")
        return httpx.URL(self._upstream + path)

    def upstream_headers(self, request: Request) -> list[tuple[str, str]]:
        """Return the client's headers, cleaned, plus who the client REALLY is."""
        incoming = httpx.Headers(request.headers.raw)
        headers = headers_to_pass_on(incoming, SET_BY_GATEWAY)
        client_host = request.client.host if request.client else "unknown"
        headers += [
            # The gateway is the edge: only it knows the real address. A client's own
            # X-Forwarded-For is thrown away (it would dodge per-IP rate limits)
            ("X-Forwarded-For", client_host),
            ("X-Forwarded-Proto", request.url.scheme),
            ("X-Forwarded-Host", request.headers.get("host", "")),
            (REQUEST_ID_HEADER, request_id_var.get()),
        ]
        return headers

    async def forward(self, request: Request) -> Response:
        """Send the request on and give the answer back, or a JSON error."""
        url = self.target(request)
        if reaches_internal(url):
            return error_response(404, "not_found", "Not found.")
        try:
            body = await read_body(request, self._max_body_bytes)
        except BodyTooLargeError:
            return error_response(
                413,
                "payload_too_large",
                f"The request body is larger than {self._max_body_bytes} bytes.",
            )
        upstream_request = self._client.build_request(
            request.method, url, headers=self.upstream_headers(request), content=body
        )
        try:
            upstream = await self._client.send(upstream_request, stream=True)
        except httpx.TimeoutException:
            return error_response(504, "upstream_timeout", "The service took too long to answer.")
        except httpx.HTTPError:
            return error_response(502, "upstream_unavailable", "The service is not available.")
        try:
            # aiter_raw: the bytes exactly as sent (a gzip body stays gzip)
            content = b"".join([chunk async for chunk in upstream.aiter_raw()])
        finally:
            await upstream.aclose()
        return self.client_response(upstream, content)

    @staticmethod
    def client_response(upstream: httpx.Response, content: bytes) -> Response:
        """Build the answer for the client; repeated headers (Set-Cookie) all survive."""
        response = Response(content=content, status_code=upstream.status_code)
        kept = headers_to_pass_on(upstream.headers, frozenset({"content-length"}))
        response.raw_headers = [
            (b"content-length", str(len(content)).encode()),
            *[(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in kept],
        ]
        return response
