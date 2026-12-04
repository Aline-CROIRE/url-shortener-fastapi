"""The events we publish: their names (routing keys) and the shape of their bodies.

An event is a CONTRACT between services, like an API: other code reads it later,
maybe a newer or older version. So it is small, explicit and validated on BOTH sides.
"""

from datetime import datetime

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

# "Someone needs a preview for this URL." Also the RabbitMQ routing key
PREVIEW_REQUESTED = "preview.requested"
# "A short link was followed." Published to Kafka (Phase 10)
CLICK_RECORDED = "click.recorded"

# Which outbox events each relay publishes (each relay claims only its own)
RABBITMQ_EVENTS = (PREVIEW_REQUESTED,)
KAFKA_EVENTS = (CLICK_RECORDED,)


class ClickRecorded(BaseModel):
    """Body of a click.recorded event: what the analytics read model needs, nothing more.

    No IP address or user agent: the read model counts, it doesn't need personal data
    (and an event, once in Kafka, is kept and read by others).
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    url_id: int = Field(gt=0)
    clicked_at: AwareDatetime
    country: str | None = Field(default=None, max_length=100)

    @classmethod
    def at(cls, url_id: int, clicked_at: datetime, country: str | None) -> "ClickRecorded":
        """Build the event (a named constructor keeps call sites short)."""
        return cls(url_id=url_id, clicked_at=clicked_at, country=country)


class PreviewRequested(BaseModel):
    """Body of a preview.requested event."""

    # extra="ignore": a newer publisher may add fields; an older worker still works
    model_config = ConfigDict(extra="ignore", frozen=True)

    url_id: int = Field(gt=0)
    original_url: str = Field(min_length=1, max_length=2048)
    # The X-Request-ID of the POST that created the URL: the trace goes on in the worker
    request_id: str | None = Field(default=None, max_length=128)
