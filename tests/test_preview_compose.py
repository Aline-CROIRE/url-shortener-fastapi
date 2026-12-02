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
    assert preview["ports"] == ["127.0.0.1:8001:8001"]


def test_production_preview_is_not_published() -> None:
    assert "ports" not in compose("docker-compose.prod.yml")["services"]["preview"]


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_the_app_uses_preview_but_does_not_wait_for_it(name: str) -> None:
    app = compose(name)["services"]["app"]

    assert app["environment"]["PREVIEW_SERVICE_URL"] == "http://preview:8001"
    # No depends_on: preview down must never stop the shortener from starting
    assert "preview" not in app.get("depends_on", {})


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
