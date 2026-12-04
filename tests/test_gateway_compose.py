"""The gateway in Docker Compose: the ONE public door in production (Module 9, Phase 8)."""

from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
PRIVATE_RANGES = "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"


def compose(name: str) -> dict[str, Any]:
    config: dict[str, Any] = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
    return config


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_the_gateway_is_built_on_its_own_and_points_at_the_app(name: str) -> None:
    gateway = compose(name)["services"]["gateway"]

    assert gateway["build"] == "./gateway"  # its image can't contain the app's secrets
    assert gateway["environment"]["GATEWAY_UPSTREAM_URL"] == "http://app:8000"


def test_in_production_only_the_gateway_is_public() -> None:
    services = compose("docker-compose.prod.yml")["services"]

    public = sorted(name for name, service in services.items() if service.get("ports"))

    assert public == ["gateway"]
    assert services["gateway"]["ports"] == ["8000:8080"]  # same public port as before


def test_the_app_trusts_forwarded_for_only_from_private_addresses() -> None:
    # Safe ONLY because the app has no public port (test above): nobody outside the
    # Docker network can send it a forged X-Forwarded-For
    prod_app = compose("docker-compose.prod.yml")["services"]["app"]
    dev_app = compose("docker-compose.yml")["services"]["app"]

    assert (
        prod_app["environment"]["FORWARDED_ALLOW_IPS"]
        == f"${{FORWARDED_ALLOW_IPS:-{PRIVATE_RANGES}}}"
    )
    assert dev_app["environment"]["FORWARDED_ALLOW_IPS"] == PRIVATE_RANGES
    assert "*" not in prod_app["environment"]["FORWARDED_ALLOW_IPS"]


def test_dev_gateway_is_on_8080_with_a_healthcheck() -> None:
    gateway = compose("docker-compose.yml")["services"]["gateway"]

    assert gateway["ports"] == ["8080:8080"]
    assert "/gateway/health" in " ".join(gateway["healthcheck"]["test"])
    # The gateway is the edge: it must never trust proxy headers from the internet
    assert "--no-proxy-headers" in gateway["command"]


def test_gateway_image_is_non_root_with_a_healthcheck_and_no_proxy_headers() -> None:
    dockerfile = (ROOT / "gateway" / "Dockerfile").read_text(encoding="utf-8")

    assert "USER gateway" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert '"--no-proxy-headers"' in dockerfile


def test_the_gateway_never_imports_another_service() -> None:
    offenders = [
        str(path)
        for path in (ROOT / "gateway").rglob("*.py")
        if any(
            word in path.read_text(encoding="utf-8")
            for word in ("from app", "import app", "preview_service")
        )
    ]
    assert offenders == []
