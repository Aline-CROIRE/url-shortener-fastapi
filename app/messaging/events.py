"""The events we publish: their names (routing keys) and the shape of their bodies.

An event is a CONTRACT between services, like an API: other code reads it later,
maybe a newer or older version. So it is small, explicit and validated on BOTH sides.
"""

from pydantic import BaseModel, ConfigDict, Field

# "Someone needs a preview for this URL." Also the RabbitMQ routing key
PREVIEW_REQUESTED = "preview.requested"


class PreviewRequested(BaseModel):
    """Body of a preview.requested event."""

    # extra="ignore": a newer publisher may add fields; an older worker still works
    model_config = ConfigDict(extra="ignore", frozen=True)

    url_id: int = Field(gt=0)
    original_url: str = Field(min_length=1, max_length=2048)
    # The X-Request-ID of the POST that created the URL: the trace goes on in the worker
    request_id: str | None = Field(default=None, max_length=128)
