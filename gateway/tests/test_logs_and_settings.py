"""The gateway's JSON log lines and its settings loader."""

import json
import logging
import sys

import pytest

from gateway.config import get_settings
from gateway.request_log import JsonFormatter, request_id_var


def test_a_log_line_is_one_json_object_with_the_request_id() -> None:
    record = logging.LogRecord("gateway.requests", logging.INFO, __file__, 1, "GET / 200", (), None)
    token = request_id_var.set("trace-9")
    try:
        line = json.loads(JsonFormatter().format(record))
    finally:
        request_id_var.reset(token)

    assert line["service"] == "gateway"
    assert line["message"] == "GET / 200"
    assert line["request_id"] == "trace-9"
    assert line["timestamp"].endswith("Z")


def test_an_error_s_traceback_is_kept_in_the_log_line() -> None:
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        record = logging.LogRecord(
            "gateway", logging.ERROR, __file__, 1, "failed", (), sys.exc_info()
        )

    line = json.loads(JsonFormatter().format(record))

    assert "RuntimeError: boom" in line["exception"]


def test_settings_are_read_once_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_UPSTREAM_URL", "http://app:8000")
    get_settings.cache_clear()
    try:
        assert get_settings() is get_settings()  # created once, then reused
        assert str(get_settings().upstream_url) == "http://app:8000/"
    finally:
        get_settings.cache_clear()
