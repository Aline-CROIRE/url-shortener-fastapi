"""All table models, imported in one place.

Importing this package registers every model on Base.metadata, which Alembic
(alembic/env.py) needs to see all tables. Add each new model here.
"""

from app.models.analytics_read_model import ProcessedEvent, UrlClickTotal, UrlDailyClicks
from app.models.click import Click
from app.models.idempotency_key import IdempotencyKey
from app.models.outbox_event import OutboxEvent
from app.models.refresh_token import RefreshToken
from app.models.revoked_access_token import RevokedAccessToken
from app.models.tag import Tag, url_tags
from app.models.url import URL
from app.models.url_event import UrlEvent
from app.models.user import User, UserTier

__all__ = [
    "URL",
    "Click",
    "IdempotencyKey",
    "OutboxEvent",
    "ProcessedEvent",
    "RefreshToken",
    "RevokedAccessToken",
    "Tag",
    "UrlClickTotal",
    "UrlDailyClicks",
    "UrlEvent",
    "User",
    "UserTier",
    "url_tags",
]
