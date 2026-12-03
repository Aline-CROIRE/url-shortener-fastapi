"""The Preview Service in Docker Compose: its own image, healthcheck, never public in production."""

from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


def compose(name: str) -> dict[str, Any]:
    config: dict[str, Any] = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
    return config


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_preview_is_built_from_its_own_folder(name: str) -> None:
    # Its own build context: the image cannot contain the shortener's code or secrets
    assert compose(name)["services"]["preview"]["build"] == "./preview_service"


def test_dev_preview_has_a_healthcheck_and_a_local_only_port() -> None:
    preview = compose("docker-compose.yml")["services"]["preview"]

    assert "/health" in " ".join(preview["healthcheck"]["test"])
    # A small range: "--scale preview=2" gives each instance its own local port
    assert preview["ports"] == ["127.0.0.1:8001-8003:8001"]


def test_production_preview_is_not_published() -> None:
    assert "ports" not in compose("docker-compose.prod.yml")["services"]["preview"]


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_the_app_uses_preview_but_does_not_wait_for_it(name: str) -> None:
    app = compose(name)["services"]["app"]

    assert app["environment"]["PREVIEW_SERVICE_URL"] == "http://preview:8001"
    # No depends_on: preview down must never stop the shortener from starting
    assert "preview" not in app.get("depends_on", {})


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_the_app_finds_preview_through_consul_but_does_not_need_it(name: str) -> None:
    services = compose(name)["services"]
    app = services["app"]

    assert app["environment"]["PREVIEW_DISCOVERY"] in ("consul", "${PREVIEW_DISCOVERY:-consul}")
    assert app["environment"]["CONSUL_URL"] == "http://consul:8500"
    assert "consul" not in app.get("depends_on", {})  # Consul down: fallback address
    assert services["preview"]["environment"]["PREVIEW_CONSUL_URL"] == "http://consul:8500"


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_consul_is_pinned_and_has_a_healthcheck(name: str) -> None:
    consul = compose(name)["services"]["consul"]

    assert consul["image"] == "hashicorp/consul:1.22"  # never "latest"
    assert "consul" in consul["healthcheck"]["test"]


def test_dev_consul_ui_is_only_on_this_computer() -> None:
    assert compose("docker-compose.yml")["services"]["consul"]["ports"] == ["127.0.0.1:8500:8500"]


def test_production_consul_is_private_and_keeps_its_data() -> None:
    consul = compose("docker-compose.prod.yml")["services"]["consul"]

    assert "ports" not in consul
    assert "-dev" not in consul["command"]  # dev mode forgets everything on restart
    assert consul["volumes"] == ["consul-data:/consul/data"]


def test_preview_image_has_a_healthcheck_and_runs_as_non_root() -> None:
    dockerfile = (ROOT / "preview_service" / "Dockerfile").read_text(encoding="utf-8")

    assert "HEALTHCHECK" in dockerfile
    assert "USER preview" in dockerfile


def test_preview_service_never_imports_the_shortener() -> None:
    # True independence: the two services share no code, only an HTTP contract
    sources = (ROOT / "preview_service").rglob("*.py")
    offenders = [
        str(path)
        for path in sources
        if "import app" in (text := path.read_text(encoding="utf-8")) or "from app" in text
    ]
    assert offenders == []
