"""Kafka, the Kafka relay and the analytics consumer in Docker Compose (Phase 10)."""

from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
FILES = ["docker-compose.yml", "docker-compose.prod.yml"]


def services(name: str) -> dict[str, Any]:
    config: dict[str, Any] = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
    return config["services"]


@pytest.mark.parametrize("name", FILES)
def test_kafka_is_pinned_runs_in_kraft_mode_and_has_a_healthcheck(name: str) -> None:
    kafka = services(name)["kafka"]

    assert kafka["image"] == "apache/kafka:4.1.1"  # never "latest"
    assert kafka["environment"]["KAFKA_PROCESS_ROLES"] == "broker,controller"  # no ZooKeeper
    assert "kafka-broker-api-versions" in " ".join(kafka["healthcheck"]["test"])


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize(
    ("service", "module"),
    [
        ("kafka-relay", "app.messaging.kafka"),
        ("analytics-consumer", "app.messaging.analytics_consumer"),
    ],
)
def test_the_kafka_processes_start_after_migrations_and_kafka(
    name: str, service: str, module: str
) -> None:
    process = services(name)[service]

    assert process["command"] == f"python -m {module}"
    assert process["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    assert process["depends_on"]["kafka"]["condition"] == "service_healthy"
    assert process["healthcheck"] == {"disable": True}


@pytest.mark.parametrize("name", FILES)
def test_click_events_are_on_and_nothing_user_facing_waits_for_kafka(name: str) -> None:
    all_services = services(name)

    for user_facing in ("app", "celery-worker"):
        environment = all_services[user_facing]["environment"]
        assert environment["ANALYTICS_EVENTS"] == "${ANALYTICS_EVENTS:-true}"
        assert environment["KAFKA_BOOTSTRAP_SERVERS"] == "kafka:9092"
        # Kafka down = events wait in the outbox; links and clicks still work
        assert "kafka" not in all_services[user_facing].get("depends_on", {})


def test_dev_kafka_is_only_reachable_from_this_computer() -> None:
    assert services("docker-compose.yml")["kafka"]["ports"] == ["127.0.0.1:9094:9094"]


def test_production_kafka_is_private_and_keeps_its_data() -> None:
    kafka = services("docker-compose.prod.yml")["kafka"]

    assert "ports" not in kafka
    assert kafka["volumes"] == ["kafka-data:/var/lib/kafka/data"]
