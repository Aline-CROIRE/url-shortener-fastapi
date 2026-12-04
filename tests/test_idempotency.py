"""Idempotency-Key on POST /api/v1/urls (Module 9, Phase 9a).

A client whose answer got lost (timeout, dropped connection) sends the SAME request
again with the SAME key. It must get the SAME link back, never a second one.

- same key + same body  -> the first answer again (201, Idempotent-Replayed: true)
- same key + other body -> 422 idempotency_key_reused (a client bug)
- no key                -> works exactly as before
- keys belong to one user and live 24 hours
- a request that FAILED keeps nothing: the key can be used again
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import URL, IdempotencyKey, User, UserTier
from app.schemas.url import URLCreate
from app.services.idempotency import IDEMPOTENCY_KEY_TTL, request_fingerprint

API = "/api/v1/urls/"
BODY = {"original_url": "https://www.python.org/about/", "tags": ["Docs"]}
KEY = "6f1c2b8e-4a7d-4c1e-9b3f-2d5e8a7c1f00"


def create(client: TestClient, body: dict[str, Any] = BODY, key: str | None = KEY, **headers: str):  # type: ignore[no-untyped-def]
    if key is not None:
        headers["Idempotency-Key"] = key
    return client.post(API, json=body, headers=headers)


def count_urls(run_db: Callable[..., Any]) -> int:
    async def work(session: AsyncSession) -> int:
        return await session.scalar(select(func.count()).select_from(URL)) or 0

    return run_db(work)


# ------------------------------------------------------------------ the happy path


def test_the_same_request_twice_gives_the_same_link_once(
    db_client: TestClient, owner_id: int, run_db: Callable[..., Any]
) -> None:
    first = create(db_client)
    second = create(db_client)

    assert first.status_code == second.status_code == 201
    assert second.json()["short_code"] == first.json()["short_code"]
    assert second.json()["id"] == first.json()["id"]
    assert "idempotent-replayed" not in first.headers
    assert second.headers["idempotent-replayed"] == "true"
    assert count_urls(run_db) == 1


def test_the_same_content_written_differently_is_the_same_request(
    db_client: TestClient, owner_id: int
) -> None:
    # The fingerprint is taken from the VALIDATED body, not its raw bytes
    first = db_client.post(
        API,
        content='{"tags": ["Docs"], "original_url": "https://www.python.org/about/"}',
        headers={"Idempotency-Key": KEY, "Content-Type": "application/json"},
    )
    second = db_client.post(
        API,
        content='{ "original_url" : "https://www.python.org/about/" , "tags":["Docs"] }',
        headers={"Idempotency-Key": KEY, "Content-Type": "application/json"},
    )

    assert second.json()["id"] == first.json()["id"]


def test_without_a_key_every_request_creates_a_link(
    db_client: TestClient, owner_id: int, run_db: Callable[..., Any]
) -> None:
    create(db_client, key=None)
    create(db_client, key=None)

    assert count_urls(run_db) == 2


def test_different_keys_create_different_links(db_client: TestClient, owner_id: int) -> None:
    first = create(db_client, key="key-number-one")
    second = create(db_client, key="key-number-two")

    assert first.json()["id"] != second.json()["id"]


# ------------------------------------------------------------------ misuse


def test_a_key_reused_for_another_request_is_refused(
    db_client: TestClient, owner_id: int, run_db: Callable[..., Any]
) -> None:
    create(db_client)

    response = create(db_client, body={"original_url": "https://example.com/other"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "idempotency_key_reused"
    assert count_urls(run_db) == 1


# (A non-ASCII key can't even be sent: HTTP clients refuse it before it leaves.)
@pytest.mark.parametrize("key", ["", "has space", "x" * 256, "tab\tinside", "del\x7fchar"])
def test_a_badly_formed_key_is_refused(db_client: TestClient, owner_id: int, key: str) -> None:
    response = create(db_client, key=key)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_a_failed_request_keeps_nothing_so_the_key_can_be_used_again(
    db_client: TestClient, owner_id: int
) -> None:
    taken = create(
        db_client,
        body={"original_url": "https://a.example/", "custom_alias": "my-alias"},
        key="k-1",
    )
    assert taken.status_code == 201

    # Alias taken -> 409. Nothing is stored for key k-2 ...
    clash = create(
        db_client,
        body={"original_url": "https://b.example/", "custom_alias": "my-alias"},
        key="k-2",
    )
    assert clash.status_code == 409

    # ... so the client can fix the body and send it again with the same key
    fixed = create(
        db_client,
        body={"original_url": "https://b.example/", "custom_alias": "my-alias-2"},
        key="k-2",
    )
    assert fixed.status_code == 201


def test_an_expired_key_starts_fresh(
    db_client: TestClient, owner_id: int, run_db: Callable[..., Any]
) -> None:
    first = create(db_client)

    async def age_the_key(session: AsyncSession) -> None:
        old = datetime.now(UTC) - IDEMPOTENCY_KEY_TTL - timedelta(minutes=1)
        await session.execute(update(IdempotencyKey).values(created_at=old))

    run_db(age_the_key)
    second = create(db_client, body={"original_url": "https://example.com/new"})

    assert second.status_code == 201
    assert second.json()["id"] != first.json()["id"]
    assert "idempotent-replayed" not in second.headers


def test_a_key_whose_url_is_missing_starts_fresh(
    db_client: TestClient, owner_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Can't happen (deleting a URL deletes its key), but must never give a 500
    first = create(db_client)

    async def missing(self: object, url_id: int) -> None:
        return None

    monkeypatch.setattr("app.repositories.url.URLRepository.get_with_tags", missing)
    second = create(db_client)

    assert second.status_code == 201
    assert second.json()["id"] != first.json()["id"]
    assert "idempotent-replayed" not in second.headers


def test_a_key_shows_its_owner_and_url_but_never_the_key_itself() -> None:
    record = IdempotencyKey(owner_id=7, key="s3cret-key", request_hash="a" * 64, url_id=42)

    assert repr(record) == "<IdempotencyKey owner_id=7 url_id=42>"


def test_keys_belong_to_one_user(db_client: TestClient, make_user: Callable[..., Any]) -> None:
    alice = make_user(UserTier.PREMIUM)
    bob = make_user(UserTier.PREMIUM)

    from_alice = create(db_client, **alice.headers)
    from_bob = create(db_client, **bob.headers)

    # Bob happened to pick the same key: he gets his OWN link, never Alice's
    assert from_bob.status_code == 201
    assert from_bob.json()["id"] != from_alice.json()["id"]
    assert "idempotent-replayed" not in from_bob.headers


# ------------------------------------------------------------------ the database


@pytest.mark.anyio
async def test_the_database_refuses_a_second_row_for_the_same_user_and_key(
    db_session: AsyncSession,
) -> None:
    # The last line of defence if two requests ever slipped past the owner lock
    user = User(email="idem@example.com", username="idem", hashed_password="!")
    url = URL(original_url="https://www.python.org/", short_code="idem001", owner=user)
    db_session.add(url)
    await db_session.flush()
    db_session.add(IdempotencyKey(owner_id=user.id, key="k", request_hash="a" * 64, url_id=url.id))
    await db_session.flush()

    db_session.add(IdempotencyKey(owner_id=user.id, key="k", request_hash="b" * 64, url_id=url.id))
    with pytest.raises(IntegrityError):
        await db_session.flush()


def test_the_fingerprint_ignores_order_and_spacing_but_not_content() -> None:
    a = URLCreate.model_validate({"original_url": "https://x.example/", "tags": ["A"]})
    b = URLCreate.model_validate({"tags": ["A"], "original_url": "https://x.example/"})
    c = URLCreate.model_validate({"original_url": "https://x.example/", "tags": ["B"]})

    assert request_fingerprint(a) == request_fingerprint(b)
    assert request_fingerprint(a) != request_fingerprint(c)
    assert len(request_fingerprint(a)) == 64  # sha256, hex


# ------------------------------------------------------------------ browsers (CORS)


def test_swagger_documents_the_header(db_client: TestClient) -> None:
    operation = db_client.get("/openapi.json").json()["paths"]["/api/v1/urls/"]["post"]

    names = [parameter["name"] for parameter in operation["parameters"]]
    assert "Idempotency-Key" in names
