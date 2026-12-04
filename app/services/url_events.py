"""Event sourcing for URLs (Module 9, Phase 11): what the events say, and replaying them.

replay(events) folds a URL's history into its state, like a bank recomputing a
balance from every line of the statement. The urls row should always equal
replay(its events); app/scripts/rebuild_urls.py checks that, and repairs it.

Not in the log: click_count (Kafka/clicks), and a preview filling EMPTY title,
description or favicon fields (data added by another system, not a change by
the owner). A title the owner sets or changes IS an event.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from app.models import URL, UrlEvent

URL_CREATED = "url.created"
URL_IMPORTED = "url.imported"  # first event of a URL made before Phase 11 (backfill)
URL_UPDATED = "url.updated"
URL_ARCHIVED = "url.archived"  # switched off by the nightly archive (expired)
URL_DELETED = "url.deleted"

# The fields the event log owns (each one in a snapshot and in UrlState)
EVENT_FIELDS = (
    "original_url",
    "custom_alias",
    "expires_at",
    "is_active",
    "title",
    "description",
    "tags",
)


def json_value(value: Any) -> Any:
    """Return a value JSON can store: times as ISO text, everything else unchanged."""
    return value.isoformat() if isinstance(value, datetime) else value


def tag_names(url: URL) -> list[str]:
    """Return the URL's tag names, sorted (the order never matters)."""
    return sorted(tag.name for tag in url.tags)


def snapshot(url: URL) -> dict[str, Any]:
    """Return every event-owned field of the URL (the data of url.created / url.imported)."""
    data = {name: json_value(getattr(url, name)) for name in EVENT_FIELDS if name != "tags"}
    data["tags"] = tag_names(url)
    data["short_code"] = url.short_code
    return data


def changes(updates: dict[str, Any]) -> dict[str, Any]:
    """Return the url.updated data: only the fields that were sent, JSON-ready."""
    data = {name: json_value(value) for name, value in updates.items() if name in EVENT_FIELDS}
    if "tags" in data:
        data["tags"] = sorted(data["tags"])
    return data


@dataclass(frozen=True)
class UrlState:
    """A URL as its events describe it."""

    short_code: str = ""
    original_url: str = ""
    custom_alias: str | None = None
    expires_at: str | None = None  # ISO text, as stored in the events
    is_active: bool = True
    title: str | None = None
    description: str | None = None
    tags: list[str] = field(default_factory=list)
    deleted: bool = False
    version: int = 0


def apply(state: UrlState, event_type: str, data: dict[str, Any], version: int) -> UrlState:
    """Return the state after ONE event (a pure function: no database, no clock)."""
    if event_type in (URL_CREATED, URL_IMPORTED):  # a full snapshot: start from it
        return UrlState(
            short_code=data.get("short_code", ""),
            original_url=data.get("original_url", ""),
            custom_alias=data.get("custom_alias"),
            expires_at=data.get("expires_at"),
            is_active=data.get("is_active", True),
            title=data.get("title"),
            description=data.get("description"),
            tags=list(data.get("tags", [])),
            deleted=bool(data.get("deleted", False)),
            version=version,
        )
    if event_type in (URL_UPDATED, URL_ARCHIVED):
        known = {name: value for name, value in data.items() if name in EVENT_FIELDS}
        return replace(state, **known, version=version)
    if event_type == URL_DELETED:
        return replace(state, deleted=True, version=version)
    return replace(state, version=version)  # an unknown (newer) event changes nothing


def replay(events: Iterable[UrlEvent]) -> UrlState | None:
    """Fold the events, oldest first, into the URL's state (None = no events)."""
    state: UrlState | None = None
    for event in sorted(events, key=lambda e: e.version):
        state = apply(state or UrlState(), event.event_type, event.data, event.version)
    return state


def differences(state: UrlState, url: URL) -> dict[str, tuple[Any, Any]]:
    """Return {field: (events say, row says)} where the urls row disagrees with replay.

    title / description: compared only when the events set them. An empty field the
    preview filled in is not a disagreement.
    """
    row = snapshot(url)
    found: dict[str, tuple[Any, Any]] = {}
    for name in EVENT_FIELDS:
        expected = getattr(state, name)
        if name in ("title", "description") and expected is None:
            continue
        if expected != row[name]:
            found[name] = (expected, row[name])
    if state.deleted != (url.deleted_at is not None):
        found["deleted"] = (state.deleted, url.deleted_at is not None)
    return found
