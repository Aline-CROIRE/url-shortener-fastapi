"""Request IDs and JSON logs: one request can be followed across both services' logs."""

import json
import logging

import pytest
import respx
from fastapi.testclient import TestClient

from preview_service.request_log import JsonFormatter, request_id_var

from .conftest import PUBLIC_IP


def test_the_callers_request_id_is_kept_and_returned(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "trace-me-42"})

    assert response.headers["x-request-id"] == "trace-me-42"


@pytest.mark.parametrize("bad_id", ["has space", "x" * 200, "<script>", ""])
def test_a_strange_request_id_is_replaced(client: TestClient, bad_id: str) -> None:
    # An id is written into our logs: only plain, short ids are trusted
    response = client.get("/health", headers={"X-Request-ID": bad_id})

    new_id = response.headers["x-request-id"]
    assert new_id != bad_id
    assert len(new_id) == 32


def test_every_request_is_logged_with_its_id(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="preview_service.requests"):
        client.get("/health", headers={"X-Request-ID": "abc-123"})

    record = next(r for r in caplog.records if r.name == "preview_service.requests")
    assert record.getMessage() == "GET /health 200"
    assert record.request_id == "abc-123"  # type: ignore[attr-defined]


def test_a_failed_preview_is_logged_with_the_host_only(
    client: TestClient, mock_web: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    mock_web.get(f"https://{PUBLIC_IP}/secret-page").respond(404)

    with caplog.at_level(logging.INFO, logger="preview_service"):
        client.post(
            "/api/v1/preview",
            json={"url": "https://example.com/secret-page?token=abc"},
            headers={"X-Request-ID": "abc-123"},
        )

    messages = [r.getMessage() for r in caplog.records if r.name == "preview_service.api"]
    assert messages == ["No preview for example.com: target_status"]
    # Paths and query strings can hold secrets (tokens): never logged
    assert all("token=abc" not in r.getMessage() for r in caplog.records)


def test_json_formatter_writes_one_json_object_per_line() -> None:
    token = request_id_var.set("abc-123")
    try:
        record = logging.LogRecord("preview_service.api", logging.INFO, "", 0, "hello", (), None)
        line = JsonFormatter().format(record)
    finally:
        request_id_var.reset(token)

    data = json.loads(line)
    assert data["message"] == "hello"
    assert data["level"] == "INFO"
    assert data["service"] == "preview"
    assert data["request_id"] == "abc-123"
    assert data["timestamp"].endswith("Z")


def test_json_formatter_includes_the_error_trace() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = logging.LogRecord(
            "preview_service", logging.ERROR, "", 0, "failed", (), sys.exc_info()
        )
    data = json.loads(JsonFormatter().format(record))

    assert "ValueError: boom" in data["exception"]
