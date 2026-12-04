"""Gateway settings, read from GATEWAY_* environment variables."""

from functools import lru_cache

from pydantic import Field, HttpUrl
from pydantic_settings import BaseSettings, SettingsConfigDict


class GatewaySettings(BaseSettings):
    """All settings; each one can be set with GATEWAY_<NAME> (e.g. GATEWAY_TIMEOUT)."""

    model_config = SettingsConfigDict(env_prefix="GATEWAY_", env_file=".env", extra="ignore")

    # Where the shortener listens inside the network, e.g. http://app:8000 (required)
    upstream_url: HttpUrl
    # Seconds to open a connection to the shortener (same network: fast or down)
    connect_timeout: float = Field(default=1.0, gt=0, le=30)
    # Seconds the shortener may take to answer (creating a URL waits for a preview)
    timeout: float = Field(default=15.0, gt=0, le=120)
    # Largest request body let in; the shortener allows 64 KiB too, so a bigger one
    # is refused here, before it costs the network and the shortener anything
    max_body_bytes: int = Field(default=64 * 1024, ge=1024, le=10 * 1024 * 1024)


@lru_cache
def get_settings() -> GatewaySettings:
    """Return the settings, created once and then reused."""
    return GatewaySettings()  # upstream_url comes from GATEWAY_UPSTREAM_URL
