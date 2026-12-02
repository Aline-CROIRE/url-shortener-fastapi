"""API versioning: every API route lives under /api/v1; only a few paths stay unversioned."""

import pytest
from fastapi.testclient import TestClient

API_PREFIX = "/api/v1/"
# Paths that are NOT part of the versioned API, on purpose:
# - the redirect is the product itself (short links must stay short)
# - health and metrics are read by Docker, Kubernetes and Prometheus, not by API clients
UNVERSIONED = {
    "/{short_code}",
    "/{short_code}/",
    "/health",
    "/health/live",
    "/health/ready",
    "/health/startup",
    "/metrics",
}


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/health/live"])
def test_fixed_paths_are_not_swallowed_by_the_redirect(client: TestClient, path: str) -> None:
    # "/{short_code}" matches almost any one-word path and routes are tried in order:
    # the redirect router is included LAST, so these fixed paths win
    assert client.get(path).status_code == 200


def test_metrics_is_not_treated_as_a_short_code(client: TestClient) -> None:
    # Answered by the metrics route (403 or 200), never by the redirect (404 / 302)
    assert client.get("/metrics").status_code in {200, 403}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/auth/register/"),
        ("POST", "/auth/login/"),
        ("POST", "/auth/refresh/"),
        ("GET", "/urls/abc1234/"),
        ("PUT", "/urls/abc1234/"),
        ("DELETE", "/urls/abc1234/"),
        ("GET", "/analytics/abc1234/"),
        ("GET", "/api/urls/"),  # a version is required, not optional
        ("GET", "/api/v2/urls/"),  # an unknown version
    ],
)
def test_old_unversioned_api_paths_are_not_found(
    client: TestClient, method: str, path: str
) -> None:
    assert client.request(method, path).status_code == 404


def test_post_to_a_one_word_path_is_method_not_allowed(client: TestClient) -> None:
    # "/urls/" looks like a short link, and short links only allow GET:
    # 405 is the honest HTTP answer, and no API code runs
    response = client.post("/urls/", json={"original_url": "https://example.com"})

    assert response.status_code == 405
    assert response.headers["allow"] == "GET"


def test_swagger_lists_only_versioned_api_paths(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    api_paths = [path for path in paths if path not in UNVERSIONED]

    assert api_paths
    assert all(path.startswith(API_PREFIX) for path in api_paths)
