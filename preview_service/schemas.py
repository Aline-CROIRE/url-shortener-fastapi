"""Request and response bodies of the Preview Service API."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, HttpUrl


class PreviewRequest(BaseModel):
    """The page to preview."""

    # HttpUrl accepts only http/https with a host (file://, ftp:// fail with 422)
    url: HttpUrl = Field(max_length=2048, examples=["https://www.python.org/about/"])


class PreviewResponse(BaseModel):
    """What the page says about itself. A missing value is null."""

    url: str = Field(description="The URL that was asked for")
    title: str | None = Field(description="og:title, else <title>")
    description: str | None = Field(description='<meta name="description">, else og:description')
    favicon: str | None = Field(description="Absolute icon URL, else <site>/favicon.ico")
    fetched_at: datetime = Field(description="When the page was read (UTC)")


class ErrorDetail(BaseModel):
    """Same error shape as the shortener: a code, a message and optional details."""

    code: str
    message: str
    details: Any = None


class ErrorResponse(BaseModel):
    """The body of every error answer."""

    error: ErrorDetail
