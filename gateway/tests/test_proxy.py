"""The API gateway (Module 9, Phase 8): ONE public entry in front of the shortener.

User view: everything works through the gateway exactly as before.
Hacker view: internal endpoints stay unreachable, headers can't be forged, huge
bodies are refused at the door.
Reviewer view: proxy details (hop-by-hop headers, redirects, raw bodies) are right.
"""

import gzip
import json
import logging

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import ValidationError

from gateway.config import GatewaySettings

# ------------------------------------------------------------------ passing requests on


def test_a_request_is_passed_on_with_its_path_and_query(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    route = shortener.get("/api/v1/urls/").respond(200, json={"items": []})

    response = client.get("/api/v1/urls/?limit=5&sort=-created_at")

    assert response.status_code == 200
    assert response.json() == {"items": []}
    sent = route.calls.last.request
    assert sent.url.params["limit"] == "5"
    assert sent.url.params["sort"] == "-created_at"


def test_a_body_and_the_token_are_passed_on_unchanged(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    route = shortener.post("/api/v1/urls/").respond(201, json={"short_code": "abc1234"})
    body = b'{"original_url": "https://www.python.org/"}'

    response = client.post(
        "/api/v1/urls/",
        content=body,
        headers={"Content-Type": "application/json", "Authorization": "Bearer t0ken"},
    )

    assert response.status_code == 201
    sent = route.calls.last.request
    assert sent.content == body
    assert sent.headers["content-type"] == "application/json"
    assert sent.headers["authorization"] == "Bearer t0ken"


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
def test_every_api_method_is_passed_on(
    client: TestClient, shortener: respx.MockRouter, method: str
) -> None:
    shortener.route(method=method, path="/api/v1/urls/7").respond(204)

    assert client.request(method, "/api/v1/urls/7").status_code == 204


def test_a_cors_preflight_reaches_the_shortener(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    # CORS stays in ONE place (the shortener); the gateway just carries it
    route = shortener.options("/api/v1/urls/").respond(
        200, headers={"Access-Control-Allow-Origin": "http://localhost:5173"}
    )

    response = client.options(
        "/api/v1/urls/",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST"},
    )

    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert route.calls.last.request.headers["origin"] == "http://localhost:5173"


def test_a_short_link_redirect_is_given_back_not_followed(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    shortener.get("/abc1234").respond(302, headers={"Location": "https://www.python.org/"})

    response = client.get("/abc1234")

    assert response.status_code == 302
    assert response.headers["location"] == "https://www.python.org/"


def test_swagger_is_the_shortener_s_not_the_gateway_s(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    route = shortener.get("/docs").respond(200, html="<title>Url Shortener</title>")

    assert "Url Shortener" in client.get("/docs").text
    assert route.called


def test_every_cookie_is_given_back(client: TestClient, shortener: respx.MockRouter) -> None:
    shortener.get("/api/v1/me").mock(
        return_value=httpx.Response(
            200, headers=[("Set-Cookie", "a=1; HttpOnly"), ("Set-Cookie", "b=2; HttpOnly")]
        )
    )

    response = client.get("/api/v1/me")

    assert response.headers.get_list("set-cookie") == ["a=1; HttpOnly", "b=2; HttpOnly"]


def test_a_compressed_answer_is_passed_on_byte_for_byte(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    packed = gzip.compress(b'{"items": []}')
    shortener.get("/api/v1/urls/").respond(
        200,
        content=packed,
        headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
    )

    response = client.get("/api/v1/urls/")

    assert response.headers["content-encoding"] == "gzip"
    assert response.json() == {"items": []}  # still a valid gzip body


# ------------------------------------------------------------------ headers


def test_hop_by_hop_headers_are_not_passed_on(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    # They describe ONE connection (client <-> gateway), not the whole journey
    route = shortener.get("/api/v1/urls/").respond(
        200, headers={"Keep-Alive": "timeout=5", "X-Debug-Hop": "1", "Connection": "X-Debug-Hop"}
    )

    response = client.get(
        "/api/v1/urls/",
        headers={
            "Connection": "X-Secret-Hop",
            "X-Secret-Hop": "drop me",
            "Proxy-Authorization": "Basic Zm9vOmJhcg==",
            "TE": "trailers",
        },
    )

    sent = route.calls.last.request.headers
    for name in ("x-secret-hop", "proxy-authorization", "te"):
        assert name not in sent
    assert "keep-alive" not in response.headers
    assert "x-debug-hop" not in response.headers


def test_the_shortener_is_asked_with_its_own_host_name(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    route = shortener.get("/api/v1/urls/").respond(200)

    client.get("/api/v1/urls/", headers={"Host": "sho.rt"})

    sent = route.calls.last.request.headers
    assert sent["host"] == "app.test:8000"
    assert sent["x-forwarded-host"] == "sho.rt"


def test_a_forged_forwarded_for_is_replaced_by_the_real_client_address(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    # Hacker view: "X-Forwarded-For: 1.2.3.4" would dodge the per-IP rate limits.
    # The gateway is the edge: it alone says who the client is
    route = shortener.post("/api/v1/auth/login").respond(401)

    client.post("/api/v1/auth/login", headers={"X-Forwarded-For": "1.2.3.4"})

    sent = route.calls.last.request.headers
    assert sent["x-forwarded-for"] == "testclient"  # TestClient's client address
    assert sent["x-forwarded-proto"] == "http"


# ------------------------------------------------------------------ request ids, logs


def test_a_request_id_is_made_sent_on_and_returned(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    route = shortener.get("/api/v1/urls/").respond(200)

    response = client.get("/api/v1/urls/")

    request_id = response.headers["x-request-id"]
    assert len(request_id) == 32
    assert route.calls.last.request.headers["x-request-id"] == request_id


@pytest.mark.parametrize(
    ("incoming", "kept"), [("trace-42", True), ("bad id\nwith newline", False), ("x" * 200, False)]
)
def test_only_a_plain_request_id_from_the_client_is_kept(
    client: TestClient, shortener: respx.MockRouter, incoming: str, kept: bool
) -> None:
    route = shortener.get("/api/v1/urls/").respond(200)

    response = client.get("/api/v1/urls/", headers={"X-Request-ID": incoming})

    assert (response.headers["x-request-id"] == incoming) is kept
    assert route.calls.last.request.headers["x-request-id"] == response.headers["x-request-id"]


def test_each_request_is_logged_as_json_with_its_id(
    client: TestClient, shortener: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    shortener.get("/api/v1/urls/").respond(200)

    with caplog.at_level(logging.INFO, logger="gateway.requests"):
        client.get("/api/v1/urls/?secret=query", headers={"X-Request-ID": "trace-7"})

    record = next(r for r in caplog.records if r.name == "gateway.requests")
    assert record.getMessage() == "GET /api/v1/urls/ 200"  # the query may hold secrets
    assert record.request_id == "trace-7"  # type: ignore[attr-defined]


# ------------------------------------------------------------------ what stays internal


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/preview",  # internal only (Aline's decision): never a free web fetcher
        "/api/v1/preview/",
        "/metrics",  # Prometheus scrapes the app directly, inside the network
        "/metrics/",
        "/api/../metrics",  # dot segments: httpx itself turns this into /metrics
        "/x/../api/v1/preview",
        "/api/%2e%2e/metrics",  # ENCODED dots: httpx sends them as they are, but
        "/api/%2E%2E/metrics",  # another server could decode them to /metrics
        "/metrics%2f",  # an encoded slash
        "/api/v1/%70review",  # an encoded letter (p)
    ],
)
def test_internal_endpoints_are_never_reachable(
    client: TestClient, shortener: respx.MockRouter, path: str
) -> None:
    upstream = shortener.route().respond(200)

    response = client.get(path)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert not upstream.called


def test_the_gateway_has_its_own_health_check(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    upstream = shortener.route().respond(200)

    response = client.get("/gateway/health")

    assert response.json() == {"status": "ok", "service": "gateway"}
    assert not upstream.called


# ------------------------------------------------------------------ failures and limits


def test_a_shortener_that_is_down_gives_a_502(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    shortener.get("/api/v1/urls/").mock(side_effect=httpx.ConnectError("refused"))

    response = client.get("/api/v1/urls/")

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_unavailable"
    assert "x-request-id" in response.headers


def test_a_shortener_that_is_too_slow_gives_a_504(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    shortener.get("/api/v1/urls/").mock(side_effect=httpx.ReadTimeout("slow"))

    response = client.get("/api/v1/urls/")

    assert response.status_code == 504
    assert response.json()["error"]["code"] == "upstream_timeout"


def test_a_too_large_body_is_refused_at_the_door(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    upstream = shortener.route().respond(201)

    response = client.post("/api/v1/urls/", content=b"x" * (64 * 1024 + 1))

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"
    assert not upstream.called


def test_a_too_large_body_without_a_length_is_refused_too(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    # Hacker view: no Content-Length (chunked) to sneak past a header-only check
    upstream = shortener.route().respond(201)

    def chunks():  # type: ignore[no-untyped-def]
        for _ in range(20):
            yield b"x" * 8192

    response = client.post("/api/v1/urls/", content=chunks())

    assert response.status_code == 413
    assert not upstream.called


def test_a_body_at_the_limit_is_accepted(client: TestClient, shortener: respx.MockRouter) -> None:
    route = shortener.post("/api/v1/urls/").respond(201)

    assert client.post("/api/v1/urls/", content=b"x" * (64 * 1024)).status_code == 201
    assert len(route.calls.last.request.content) == 64 * 1024


# ------------------------------------------------------------------ settings


def test_settings_come_from_gateway_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_UPSTREAM_URL", "http://app:8000")
    monkeypatch.setenv("GATEWAY_TIMEOUT", "12")

    settings = GatewaySettings(_env_file=None)

    assert str(settings.upstream_url) == "http://app:8000/"  # HttpUrl: checked, normalized
    assert settings.timeout == 12


def test_the_upstream_address_is_required() -> None:
    with pytest.raises(ValidationError):
        GatewaySettings(_env_file=None)


def test_the_error_shape_is_the_shortener_s(
    client: TestClient, shortener: respx.MockRouter
) -> None:
    shortener.get("/api/v1/urls/").mock(side_effect=httpx.ConnectError("refused"))

    body = json.loads(client.get("/api/v1/urls/").content)

    assert set(body["error"]) == {"code", "message", "details"}
