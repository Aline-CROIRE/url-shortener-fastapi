"""Preview Service settings, read from PREVIEW_* environment variables."""

from functools import lru_cache

from pydantic import Field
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


@lru_cache
def get_settings() -> PreviewSettings:
    """Return the settings, created once and then reused."""
    return PreviewSettings()
