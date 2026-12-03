"""Preview Service settings, read from PREVIEW_* environment variables."""

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class PreviewSettings(BaseSettings):
    """All settings; each one can be set with PREVIEW_<NAME> (e.g. PREVIEW_MAX_BYTES)."""

    # The prefix keeps our variables apart from the shortener's in one shared .env
    model_config = SettingsConfigDict(env_prefix="PREVIEW_", env_file=".env", extra="ignore")

    app_name: str = "URL Preview Service"
    # Tells website owners who is visiting (polite bots always say who they are)
    # Set PREVIEW_USER_AGENT to add a contact page, e.g. "...; +https://sho.rt/bot"
    user_agent: str = "UrlShortenerPreviewBot/1.0"
    # Seconds to open the connection / to wait for each piece of the answer
    connect_timeout: float = Field(default=3.0, gt=0)
    read_timeout: float = Field(default=5.0, gt=0)
    # Seconds for the WHOLE fetch (every redirect + the body): stops slow-drip pages
    total_timeout: float = Field(default=10.0, gt=0)
    # Read at most this much of a page; the <head> is at the top anyway (1 MiB)
    max_bytes: int = Field(default=1_048_576, ge=1024)
    # Redirects followed at most; each new address is checked again (SSRF)
    max_redirects: int = Field(default=3, ge=0, le=10)
    # ---------- service discovery (Consul, Module 9 Phase 7) ----------
    # Where Consul listens, e.g. http://consul:8500. Empty = do not register
    consul_url: str = ""
    # Consul ACL token (production); empty = none
    consul_token: SecretStr = SecretStr("")
    # The name callers look up in Consul
    service_name: str = "preview"
    # The address and port OTHER services use to reach this instance.
    # Empty address = this container's own IP on the Docker network
    advertise_address: str = ""
    advertise_port: int = Field(default=8001, ge=1, le=65535)
    # Seconds between re-registrations (heals a restarted Consul)
    register_refresh_seconds: float = Field(default=30, gt=0, le=3600)


@lru_cache
def get_settings() -> PreviewSettings:
    """Return the settings, created once and then reused."""
    return PreviewSettings()
