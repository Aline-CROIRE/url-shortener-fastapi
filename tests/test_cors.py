"""CORS: which browser pages (origins) may call the API from JavaScript.

A browser sends "Origin: <page's site>" with cross-site calls, and for anything
beyond a simple GET it first asks permission with a "preflight" OPTIONS request.
The server answers with Access-Control-Allow-* headers. No header = not allowed.
"""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.core.middleware import MAX_BODY_BYTES
from app.main import create_app

FRONTEND = "http://localhost:5173"
OTHER_SITE = "https://evil.example"


def preflight(client: TestClient, path: str, origin: str, method: str = "POST") -> object:
    """Send the OPTIONS request a browser sends before a cross-site POST with a JSON body."""
    return client.options(
        path,
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": "authorization, content-type",
        },
    )


@pytest.fixture
def cors_client(test_settings: Settings) -> Iterator[TestClient]:
    settings = test_settings.model_copy(update={"cors_allowed_origins": [FRONTEND]})
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        yield client


# ------------------------------------------------------------------ settings


def test_no_origin_is_allowed_by_default() -> None:
    assert Settings(_env_file=None, jwt_secret_key="x" * 32).cors_allowed_origins == []


def test_origins_are_read_from_a_comma_separated_list() -> None:
    settings = Settings(
        _env_file=None,
        jwt_secret_key="x" * 32,
        cors_allowed_origins=" http://localhost:5173 , HTTPS://App.Example.com/ ,",
    )
    # Browsers send the origin lowercase and without a trailing slash
    assert settings.cors_allowed_origins == ["http://localhost:5173", "https://app.example.com"]


@pytest.mark.parametrize(
    "origin",
    [
        "localhost:5173",  # no scheme
        "ftp://files.example",  # not a web page
        "https://app.example.com/login",  # an origin has no path
        "https://app.example.com?x=1",  # ... and no query
    ],
)
def test_a_value_that_is_not_an_origin_is_refused(origin: str) -> None:
    with pytest.raises(ValidationError, match="CORS_ALLOWED_ORIGINS"):
        Settings(_env_file=None, jwt_secret_key="x" * 32, cors_allowed_origins=origin)


def test_star_together_with_credentials_is_refused() -> None:
    # "Every site, with the user's cookies" would let any site act as the user
    with pytest.raises(ValidationError, match="credentials"):
        Settings(
            _env_file=None,
            jwt_secret_key="x" * 32,
            cors_allowed_origins="*",
            cors_allow_credentials=True,
        )


def test_origins_of_the_wrong_type_are_refused() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, jwt_secret_key="x" * 32, cors_allowed_origins=5)


def test_star_without_credentials_is_accepted() -> None:
    settings = Settings(_env_file=None, jwt_secret_key="x" * 32, cors_allowed_origins="*")
    assert settings.cors_allowed_origins == ["*"]


# ------------------------------------------------------------------ preflight


def test_preflight_from_an_allowed_origin_gets_permission(cors_client: TestClient) -> None:
    response = preflight(cors_client, "/api/v1/urls/", FRONTEND)

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == FRONTEND
    assert "POST" in response.headers["access-control-allow-methods"]
    allowed_headers = response.headers["access-control-allow-headers"].lower()
    assert "authorization" in allowed_headers
    assert "content-type" in allowed_headers
    # Phase 9: a browser may send Idempotency-Key when it creates a URL
    assert "idempotency-key" in allowed_headers
    # The browser may remember the answer for 10 minutes (fewer preflights)
    assert response.headers["access-control-max-age"] == "600"
    # Bearer tokens travel in a header, not in cookies: no credentials needed
    assert "access-control-allow-credentials" not in response.headers


def test_preflight_from_another_site_gets_no_permission(cors_client: TestClient) -> None:
    response = preflight(cors_client, "/api/v1/urls/", OTHER_SITE)

    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


def test_preflight_for_a_method_we_do_not_use_is_refused(cors_client: TestClient) -> None:
    response = preflight(cors_client, "/api/v1/urls/", FRONTEND, method="PATCH")

    assert response.status_code == 400


@pytest.mark.parametrize("path", ["/api/v1/urls/", "/api/v1/urls", "/api/v1/auth/login/"])
def test_preflight_is_answered_directly_on_both_slash_forms(
    cors_client: TestClient, path: str
) -> None:
    # A preflight that gets a redirect (307) fails in the browser: it must be 200
    assert preflight(cors_client, path, FRONTEND).status_code == 200


def test_preflight_still_gets_a_request_id_and_security_headers(cors_client: TestClient) -> None:
    # CORS sits INSIDE the logging and security-header middlewares
    response = preflight(cors_client, "/api/v1/urls/", FRONTEND)

    assert response.headers["x-request-id"]
    assert response.headers["x-content-type-options"] == "nosniff"


# ------------------------------------------------------------------ real requests


def test_allowed_origin_can_read_the_response_and_the_request_id(cors_client: TestClient) -> None:
    response = cors_client.get("/health/live", headers={"Origin": FRONTEND})

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == FRONTEND
    # Without "expose", JavaScript cannot read our own headers
    exposed = response.headers["access-control-expose-headers"].lower()
    assert "x-request-id" in exposed
    assert "retry-after" in exposed
    assert "idempotent-replayed" in exposed  # "this is the earlier answer"
    # Caches must keep one answer per Origin
    assert "origin" in response.headers["vary"].lower()


def test_other_site_gets_no_allow_origin_header(cors_client: TestClient) -> None:
    # The server still answers (CORS is enforced by the BROWSER), but without the
    # header the browser hides the response from the other site's JavaScript
    response = cors_client.get("/health/live", headers={"Origin": OTHER_SITE})

    assert "access-control-allow-origin" not in response.headers


def test_error_responses_also_carry_the_cors_headers(cors_client: TestClient) -> None:
    # Without them the frontend sees a vague "CORS error" instead of our JSON 413
    response = cors_client.post(
        "/api/v1/urls/",
        content=b"x" * (MAX_BODY_BYTES + 1),
        headers={"Origin": FRONTEND, "Content-Type": "application/json"},
    )

    assert response.status_code == 413
    assert response.headers["access-control-allow-origin"] == FRONTEND


def test_without_allowed_origins_no_cors_headers_are_sent(client: TestClient) -> None:
    response = preflight(client, "/api/v1/urls/", FRONTEND)

    assert "access-control-allow-origin" not in response.headers


def test_credentials_header_only_when_switched_on(test_settings: Settings) -> None:
    settings = test_settings.model_copy(
        update={"cors_allowed_origins": [FRONTEND], "cors_allow_credentials": True}
    )
    with TestClient(create_app(settings)) as client:
        response = preflight(client, "/api/v1/urls/", FRONTEND)

    assert response.headers["access-control-allow-credentials"] == "true"
    assert response.headers["access-control-allow-origin"] == FRONTEND
