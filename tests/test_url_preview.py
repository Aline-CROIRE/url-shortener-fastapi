"""Creating a URL fills its preview (PREVIEW_MODE=sync), and never fails because of it."""

import asyncio
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models import URL, User, UserTier
from app.models.url import PreviewStatus
from app.repositories.url import URLRepository

PREVIEW_SERVICE = "http://preview.test:8001"
ENDPOINT = f"{PREVIEW_SERVICE}/api/v1/preview"
TARGET = "https://www.python.org/about/"
GOOD_ANSWER = {
    "url": TARGET,
    "title": "About Python",
    "description": "The official home of Python",
    "favicon": "https://www.python.org/favicon.ico",
    "fetched_at": "2026-12-02T10:00:00Z",
}


@pytest.fixture
def test_settings(test_settings: Settings) -> Settings:
    # The conftest settings, with the Preview Service switched on (sync mode)
    return test_settings.model_copy(
        update={
            "preview_mode": "sync",
            "preview_service_url": PREVIEW_SERVICE,
            "preview_timeout_seconds": 0.5,
        }
    )


@pytest.fixture
def mock_preview() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        yield router


def create(db_client: TestClient, **headers: str) -> httpx.Response:
    return db_client.post("/api/v1/urls/", json={"original_url": TARGET}, headers=headers)


# ------------------------------------------------------------------ settings


def test_sync_mode_needs_the_service_address() -> None:
    with pytest.raises(ValidationError, match="PREVIEW_SERVICE_URL"):
        Settings(_env_file=None, jwt_secret_key="x" * 32, preview_mode="sync")


def test_preview_is_off_by_default() -> None:
    assert Settings(_env_file=None, jwt_secret_key="x" * 32).preview_mode == "off"


# ------------------------------------------------------------------ create


def test_a_new_url_gets_its_preview(
    db_client: TestClient, owner_id: int, mock_preview: respx.MockRouter
) -> None:
    mock_preview.post(ENDPOINT).respond(200, json=GOOD_ANSWER)

    response = create(db_client)

    assert response.status_code == 201
    body = response.json()
    assert body["title"] == "About Python"
    assert body["description"] == "The official home of Python"
    assert body["favicon"] == "https://www.python.org/favicon.ico"
    assert body["preview_status"] == "ok"
    assert body["preview_fetched_at"] is not None


def test_the_preview_is_stored_and_shown_later(
    db_client: TestClient, owner_id: int, mock_preview: respx.MockRouter
) -> None:
    mock_preview.post(ENDPOINT).respond(200, json=GOOD_ANSWER)
    code = create(db_client).json()["short_code"]

    body = db_client.get(f"/api/v1/urls/{code}/").json()

    assert body["title"] == "About Python"
    assert body["preview_status"] == "ok"


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(502, json={"error": {"code": "target_unreachable"}}),
        httpx.Response(422, json={"error": {"code": "blocked_url"}}),
        httpx.ConnectError("the Preview Service is down"),
    ],
)
def test_the_url_is_created_even_when_the_preview_fails(
    db_client: TestClient, owner_id: int, mock_preview: respx.MockRouter, failure: Any
) -> None:
    # The same failure on every attempt (temporary ones are retried, Phase 5)
    mock_preview.post(ENDPOINT).mock(side_effect=[failure] * 3)

    response = create(db_client)

    assert response.status_code == 201  # never a 500 because of a third party
    body = response.json()
    assert body["preview_status"] == "failed"
    assert (body["title"], body["description"], body["favicon"]) == (None, None, None)
    assert body["preview_fetched_at"] is None
    # The link itself works
    assert db_client.get(f"/{body['short_code']}").status_code == 302


def test_a_short_hiccup_is_retried_and_the_preview_still_arrives(
    db_client: TestClient, owner_id: int, mock_preview: respx.MockRouter
) -> None:
    # The Preview Service was restarting: refused once, busy once, then fine
    route = mock_preview.post(ENDPOINT).mock(
        side_effect=[
            httpx.ConnectError("restarting"),
            httpx.Response(503),
            httpx.Response(200, json=GOOD_ANSWER),
        ]
    )

    response = create(db_client)

    assert response.status_code == 201
    assert response.json()["preview_status"] == "ok"
    assert route.call_count == 3


def test_a_dead_preview_service_is_skipped_after_a_few_failures(
    db_client: TestClient, owner_id: int, mock_preview: respx.MockRouter
) -> None:
    # Circuit breaker (Phase 6): 5 failures in a row trip it; then no more calls
    route = mock_preview.post(ENDPOINT).mock(side_effect=httpx.ConnectError("down"))
    for number in range(5):
        db_client.post("/api/v1/urls/", json={"original_url": f"https://site{number}.example/"})
    calls_before = route.call_count

    start = time.perf_counter()
    response = create(db_client)

    assert response.status_code == 201
    assert response.json()["preview_status"] == "skipped"
    assert route.call_count == calls_before  # the Preview Service was not called
    assert time.perf_counter() - start < 0.5  # instant, not a timeout


def test_a_slow_preview_service_does_not_keep_the_user_waiting(
    db_client: TestClient, owner_id: int, mock_preview: respx.MockRouter
) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json=GOOD_ANSWER)

    mock_preview.post(ENDPOINT).mock(side_effect=slow)

    start = time.perf_counter()
    response = create(db_client)

    assert response.status_code == 201
    assert response.json()["preview_status"] == "failed"
    assert time.perf_counter() - start < 3  # budget 0.5 s, not the 5 s the service takes


def test_the_request_id_is_passed_to_the_preview_service(
    db_client: TestClient, owner_id: int, mock_preview: respx.MockRouter
) -> None:
    route = mock_preview.post(ENDPOINT).respond(200, json=GOOD_ANSWER)

    response = create(db_client, **{"X-Request-ID": "trace-me-42"})

    assert response.headers["x-request-id"] == "trace-me-42"
    assert route.calls.last.request.headers["x-request-id"] == "trace-me-42"


def test_the_preview_does_not_count_as_an_edit(
    db_client: TestClient, owner_id: int, mock_preview: respx.MockRouter
) -> None:
    mock_preview.post(ENDPOINT).respond(200, json=GOOD_ANSWER)

    body = create(db_client).json()

    # The system filled the preview; the owner changed nothing
    assert body["updated_at"] == body["created_at"]


def test_a_refused_url_is_never_previewed(
    db_client: TestClient, make_user: Callable[..., Any], mock_preview: respx.MockRouter
) -> None:
    route = mock_preview.post(ENDPOINT).respond(200, json=GOOD_ANSWER)
    free = make_user(UserTier.FREE)

    # A Free user may not choose an alias: 403, and no call to the Preview Service
    response = db_client.post(
        "/api/v1/urls/",
        json={"original_url": TARGET, "custom_alias": "mine"},
        headers=free.headers,
    )

    assert response.status_code == 403
    assert route.call_count == 0


def test_a_database_error_while_saving_the_preview_still_returns_the_url(
    db_client: TestClient,
    owner_id: int,
    mock_preview: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_preview.post(ENDPOINT).respond(200, json=GOOD_ANSWER)
    # Make the preview's UPDATE fail inside the database (the CHECK refuses "maybe")
    monkeypatch.setattr(
        URLRepository,
        "save_preview_statement",
        staticmethod(
            lambda url_id, **_: (
                URL.__table__.update().where(URL.id == url_id).values(preview_status="maybe")
            )
        ),
    )

    response = create(db_client)

    assert response.status_code == 201  # the URL was committed before the preview
    assert response.json()["preview_status"] is None
    assert "Could not save the preview" in caplog.text


def test_swagger_documents_the_preview_fields(db_client: TestClient) -> None:
    schema = db_client.get("/openapi.json").json()["components"]["schemas"]["URLRead"]
    assert {"preview_status", "preview_fetched_at"} <= set(schema["properties"])


# ------------------------------------------------------------------ the SQL statement


@pytest.mark.anyio
async def test_the_preview_never_overwrites_values_the_owner_set(db_session: AsyncSession) -> None:
    owner = User(email="o@example.com", username="o", hashed_password="!", tier=UserTier.PREMIUM)
    url = URL(original_url=TARGET, short_code="keepme1", owner=owner, title="My own title")
    db_session.add(url)
    await db_session.flush()

    await db_session.execute(
        URLRepository.save_preview_statement(
            url.id,
            status=PreviewStatus.OK,
            title="Page title",
            description="Page description",
            favicon="https://www.python.org/favicon.ico",
            fetched_at=None,
        )
    )
    row = (
        await db_session.execute(
            select(URL.title, URL.description, URL.preview_status).where(URL.id == url.id)
        )
    ).one()

    assert row.title == "My own title"  # the owner's value wins
    assert row.description == "Page description"  # empty fields are filled
    assert row.preview_status == "ok"


@pytest.mark.anyio
async def test_an_unknown_preview_status_is_refused_by_the_database(
    db_session: AsyncSession,
) -> None:
    from sqlalchemy.exc import IntegrityError

    owner = User(email="p@example.com", username="p", hashed_password="!", tier=UserTier.PREMIUM)
    db_session.add(URL(original_url=TARGET, short_code="badstat", owner=owner))
    await db_session.flush()

    with pytest.raises(IntegrityError):
        await db_session.execute(
            URL.__table__.update().where(URL.short_code == "badstat").values(preview_status="maybe")
        )
