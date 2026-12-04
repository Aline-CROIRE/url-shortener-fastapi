"""RabbitMQ, the outbox relay and the preview worker in Docker Compose (Phase 9b)."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from app.core.config import Settings

ROOT = Path(__file__).resolve().parent.parent
FILES = ["docker-compose.yml", "docker-compose.prod.yml"]


def services(name: str) -> dict[str, Any]:
    config: dict[str, Any] = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
    return config["services"]


@pytest.mark.parametrize("name", FILES)
def test_rabbitmq_is_pinned_and_has_a_healthcheck(name: str) -> None:
    rabbitmq = services(name)["rabbitmq"]

    assert rabbitmq["image"].startswith("rabbitmq:4.2-")  # never "latest"
    assert "ping" in rabbitmq["healthcheck"]["test"]


@pytest.mark.parametrize("name", FILES)
def test_the_app_never_waits_for_rabbitmq(name: str) -> None:
    # The whole point of the outbox: the API only writes to its own database
    app = services(name)["app"]

    assert "rabbitmq" not in app.get("depends_on", {})
    assert app["environment"]["PREVIEW_MODE"] == "${PREVIEW_MODE:-async}"


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize(
    ("service", "module"),
    [
        ("outbox-relay", "app.messaging.outbox_relay"),
        ("preview-worker", "app.messaging.preview_worker"),
    ],
)
def test_the_relay_and_the_worker_run_after_the_migrations(
    name: str, service: str, module: str
) -> None:
    process = services(name)[service]

    assert process["command"] == f"python -m {module}"
    assert process["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    assert process["depends_on"]["rabbitmq"]["condition"] == "service_healthy"
    assert process["restart"] == "unless-stopped"
    # No HTTP port: the app image's /health/live check would always fail here
    assert process["healthcheck"] == {"disable": True}


def test_dev_rabbitmq_is_only_reachable_from_this_computer() -> None:
    ports = services("docker-compose.yml")["rabbitmq"]["ports"]

    assert all(port.startswith("127.0.0.1:") for port in ports)


def test_production_rabbitmq_is_private_keeps_its_data_and_needs_a_password() -> None:
    rabbitmq = services("docker-compose.prod.yml")["rabbitmq"]

    assert "ports" not in rabbitmq
    assert rabbitmq["volumes"] == ["rabbitmq-data:/var/lib/rabbitmq"]
    assert ":?" in rabbitmq["environment"]["RABBITMQ_DEFAULT_PASS"]  # no default password


# ------------------------------------------------------------------ settings


def settings(**values: object) -> Settings:
    return Settings(_env_file=None, jwt_secret_key="x" * 32, **values)  # type: ignore[arg-type]


def test_async_mode_needs_rabbitmq() -> None:
    with pytest.raises(ValidationError, match="RABBITMQ_URL"):
        settings(preview_mode="async", preview_service_url="http://preview:8001")


def test_the_rabbitmq_address_is_a_secret() -> None:
    config = settings(
        preview_mode="async",
        preview_service_url="http://preview:8001",
        rabbitmq_url="amqp://user:s3cret@rabbitmq:5672/",
    )

    assert "s3cret" not in repr(config)  # it holds a password
    assert config.rabbitmq_url.get_secret_value().endswith("@rabbitmq:5672/")


def test_the_worker_may_wait_longer_than_a_user() -> None:
    config = settings()

    # Nobody waits for the worker: the Preview Service's whole 10 s budget fits
    assert config.preview_worker_timeout_seconds > config.preview_timeout_seconds
    assert config.preview_worker_timeout_seconds > 10
