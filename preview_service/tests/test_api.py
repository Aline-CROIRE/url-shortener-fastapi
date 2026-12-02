"""The HTTP API of the Preview Service: POST /api/v1/preview and GET /health."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from .conftest import PUBLIC_IP

ARTICLE = b"""<!doctype html>
<html><head>
  <title>A post</title>
  <meta name="description" content="What the post is about">
  <link rel="icon" href="/icon.png">
</head><body>...</body></html>"""


def test_health_answers_without_any_dependency(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "preview"}


@pytest.mark.parametrize("path", ["/api/v1/preview", "/api/v1/preview/"])
def test_preview_of_a_page(client: TestClient, mock_web: respx.MockRouter, path: str) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/post").respond(
        200, headers={"Content-Type": "text/html"}, content=ARTICLE
    )

    response = client.post(path, json={"url": "https://example.com/post"})

    assert response.status_code == 200
    body = response.json()
    assert body["url"] == "https://example.com/post"
    assert body["title"] == "A post"
    assert body["description"] == "What the post is about"
    assert body["favicon"] == "https://example.com/icon.png"
    fetched_at = datetime.fromisoformat(body["fetched_at"])
    assert datetime.now(UTC) - fetched_at < timedelta(seconds=10)


def test_relative_favicon_uses_the_final_url_after_redirects(
    client: TestClient, mock_web: respx.MockRouter
) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/a").respond(301, headers={"Location": "/docs/b"})
    mock_web.get(f"https://{PUBLIC_IP}/docs/b").respond(
        200, headers={"Content-Type": "text/html"}, content=b'<link rel=icon href="i.png">'
    )

    body = client.post("/api/v1/preview", json={"url": "https://example.com/a"}).json()

    assert body["favicon"] == "https://example.com/docs/i.png"


def test_page_without_metadata_gives_nulls(client: TestClient, mock_web: respx.MockRouter) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/").respond(
        200, headers={"Content-Type": "text/html"}, content=b"<p>bare"
    )

    body = client.post("/api/v1/preview", json={"url": "https://example.com/"}).json()

    assert (body["title"], body["description"]) == (None, None)
    assert body["favicon"] == "https://example.com/favicon.ico"


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/",
        "http://127.0.0.1/",
        "http://10.0.0.5/",
        "http://169.254.169.254/latest/meta-data/",
        "https://evil.test/",
    ],
)
def test_internal_targets_are_refused(
    client: TestClient, mock_web: respx.MockRouter, url: str
) -> None:
    response = client.post("/api/v1/preview", json={"url": url})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "blocked_url"
    # Nothing was fetched
    assert mock_web.calls.call_count == 0


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/", "not a url", ""])
def test_non_web_urls_fail_validation(client: TestClient, url: str) -> None:
    response = client.post("/api/v1/preview", json={"url": url})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_missing_body_fails_validation(client: TestClient) -> None:
    assert client.post("/api/v1/preview").status_code == 422


def test_non_html_target(client: TestClient, mock_web: respx.MockRouter) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/doc.pdf").respond(
        200, headers={"Content-Type": "application/pdf"}, content=b"%PDF"
    )

    response = client.post("/api/v1/preview", json={"url": "https://example.com/doc.pdf"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "not_html"


def test_target_down_is_a_bad_gateway(client: TestClient, mock_web: respx.MockRouter) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/").mock(side_effect=httpx.ConnectError("refused"))

    response = client.post("/api/v1/preview", json={"url": "https://example.com/"})

    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "target_unreachable"
    # The message never leaks our internals (no stack trace, no IP)
    assert PUBLIC_IP not in error["message"]


def test_target_timeout_is_a_gateway_timeout(
    client: TestClient, mock_web: respx.MockRouter
) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/").mock(side_effect=httpx.ConnectTimeout("slow"))

    response = client.post("/api/v1/preview", json={"url": "https://example.com/"})

    assert response.status_code == 504
    assert response.json()["error"]["code"] == "target_timeout"


def test_unknown_domain(client: TestClient) -> None:
    response = client.post("/api/v1/preview", json={"url": "https://no-such-site.test/"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "unresolvable_host"


def test_swagger_documents_the_endpoint(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert "/api/v1/preview" in paths
