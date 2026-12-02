"""Logging out also kills the device's ACCESS token at once (a denylist).

Before: POST /auth/logout/ ended the refresh token only. The access token kept
working until it expired (up to ACCESS_TOKEN_MINUTES): a copied access token
was still usable for 15 minutes after the user logged out.

Now the client sends its access token too (Authorization: Bearer ...). Its id
(jti) goes into the revoked_access_tokens table until the token would expire
anyway, and every request checks that table. Rules:

- Only the token's id and expiry are stored, never the token.
- Optional: without an access token, logout still ends the refresh token
  (the access token may already be expired: logging out must still work).
- A bad, expired or refresh-type Bearer token never blocks the logout; there
  is nothing to revoke in it.
- Only YOUR OWN access token is revoked: a token of another user in the
  header is ignored (you cannot log someone else out).
- Other devices stay logged in (that is what logout-all/ is for).
- Rows are deleted once their token has expired (cleanup at each logout).
- The check costs no extra query: it is part of the user lookup.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.security import TokenType, create_access_token, decode_token_claims
from app.models import RevokedAccessToken, User

AUTH = "/api/v1/auth"
EMAIL = "aline@example.com"
OTHER = "other@example.com"
PASSWORD = "a-long-passphrase"

RunDb = Callable[..., Any]


def register_and_login(client: TestClient, email: str = EMAIL) -> dict[str, str]:
    client.post(f"{AUTH}/register/", json={"email": email, "password": PASSWORD})
    return login(client, email)


def login(client: TestClient, email: str = EMAIL) -> dict[str, str]:
    response = client.post(f"{AUTH}/login/", data={"username": email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return response.json()


def logout(client: TestClient, refresh_token: str, access_token: str | None = None) -> Any:
    headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}
    return client.post(f"{AUTH}/logout/", json={"refresh_token": refresh_token}, headers=headers)


def me(client: TestClient, access_token: str) -> Any:
    return client.get(f"{AUTH}/me/", headers={"Authorization": f"Bearer {access_token}"})


def refresh(client: TestClient, refresh_token: str) -> Any:
    return client.post(f"{AUTH}/refresh/", json={"refresh_token": refresh_token})


def denylist_rows(run_db: RunDb) -> list[RevokedAccessToken]:
    async def load(session: AsyncSession) -> list[RevokedAccessToken]:
        return list(await session.scalars(select(RevokedAccessToken)))

    return run_db(load)


# ---------- the user's view ----------


def test_logout_with_the_access_token_kills_it_at_once(db_client: TestClient) -> None:
    tokens = register_and_login(db_client)
    assert me(db_client, tokens["access_token"]).status_code == 200

    response = logout(db_client, tokens["refresh_token"], tokens["access_token"])

    assert response.status_code == 204
    assert me(db_client, tokens["access_token"]).status_code == 401  # not 15 minutes later
    assert refresh(db_client, tokens["refresh_token"]).status_code == 401


def test_logout_without_an_access_token_still_works(db_client: TestClient) -> None:
    tokens = register_and_login(db_client)

    assert logout(db_client, tokens["refresh_token"]).status_code == 204
    assert refresh(db_client, tokens["refresh_token"]).status_code == 401


def test_other_devices_stay_logged_in(db_client: TestClient) -> None:
    laptop = register_and_login(db_client)
    phone = login(db_client)

    logout(db_client, laptop["refresh_token"], laptop["access_token"])

    assert me(db_client, phone["access_token"]).status_code == 200


def test_logging_out_twice_with_the_same_access_token_is_fine(db_client: TestClient) -> None:
    tokens = register_and_login(db_client)

    assert logout(db_client, tokens["refresh_token"], tokens["access_token"]).status_code == 204
    assert logout(db_client, tokens["refresh_token"], tokens["access_token"]).status_code == 204


def test_logging_in_again_after_logout_works(db_client: TestClient) -> None:
    tokens = register_and_login(db_client)
    logout(db_client, tokens["refresh_token"], tokens["access_token"])

    assert me(db_client, login(db_client)["access_token"]).status_code == 200


# ---------- the attacker's view ----------


def test_another_users_access_token_is_not_revoked(db_client: TestClient) -> None:
    mine = register_and_login(db_client)
    theirs = register_and_login(db_client, OTHER)

    response = logout(db_client, mine["refresh_token"], theirs["access_token"])

    assert response.status_code == 204  # my session still ends
    assert refresh(db_client, mine["refresh_token"]).status_code == 401
    assert me(db_client, theirs["access_token"]).status_code == 200  # not logged out by me


def test_a_bad_bearer_token_does_not_block_the_logout(db_client: TestClient) -> None:
    tokens = register_and_login(db_client)

    assert logout(db_client, tokens["refresh_token"], "not-a-token").status_code == 204
    assert refresh(db_client, tokens["refresh_token"]).status_code == 401


def test_an_expired_access_token_does_not_block_the_logout(
    db_client: TestClient, run_db: RunDb, test_settings: Settings
) -> None:
    tokens = register_and_login(db_client)
    expired = test_settings.model_copy(update={"access_token_minutes": -5})

    user_id = run_db(lambda session: session.scalar(select(User.id).where(User.email == EMAIL)))
    old_access = create_access_token(user_id, expired)

    assert logout(db_client, tokens["refresh_token"], old_access).status_code == 204
    assert denylist_rows(run_db) == []  # nothing to revoke: it no longer works anyway


def test_a_refresh_token_in_the_bearer_header_is_not_stored(
    db_client: TestClient, run_db: RunDb
) -> None:
    tokens = register_and_login(db_client)

    assert logout(db_client, tokens["refresh_token"], tokens["refresh_token"]).status_code == 204
    assert denylist_rows(run_db) == []


# ---------- the reviewer's view: what is stored, and for how long ----------


def test_only_the_token_id_and_expiry_are_stored(
    db_client: TestClient, run_db: RunDb, test_settings: Settings
) -> None:
    tokens = register_and_login(db_client)
    claims = decode_token_claims(tokens["access_token"], TokenType.ACCESS, test_settings)

    logout(db_client, tokens["refresh_token"], tokens["access_token"])

    [row] = denylist_rows(run_db)
    assert row.jti == claims.jti
    assert row.user_id == claims.user_id
    assert row.expires_at == claims.expires_at  # kept only as long as the token lives
    columns = [str(getattr(row, column.key)) for column in RevokedAccessToken.__table__.columns]
    assert all(tokens["access_token"] not in value for value in columns)


def test_expired_rows_are_removed_at_the_next_logout(db_client: TestClient, run_db: RunDb) -> None:
    tokens = register_and_login(db_client)
    other = register_and_login(db_client, OTHER)
    user_id = run_db(lambda session: session.scalar(select(User.id).where(User.email == OTHER)))

    async def add_expired(session: AsyncSession) -> None:
        session.add(
            RevokedAccessToken(
                jti="long-expired",
                user_id=user_id,
                expires_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )

    run_db(add_expired)
    logout(db_client, tokens["refresh_token"], tokens["access_token"])

    # Anyone's expired rows go (the table holds at most ACCESS_TOKEN_MINUTES of logouts)
    assert "long-expired" not in [row.jti for row in denylist_rows(run_db)]
    assert me(db_client, other["access_token"]).status_code == 200


def test_deleting_a_user_deletes_their_rows(db_client: TestClient, run_db: RunDb) -> None:
    tokens = register_and_login(db_client)
    logout(db_client, tokens["refresh_token"], tokens["access_token"])

    run_db(lambda session: session.execute(delete(User).where(User.email == EMAIL)))

    assert denylist_rows(run_db) == []


def test_the_denylist_check_costs_no_extra_query(
    db_client: TestClient, query_counter: Callable[[], Any]
) -> None:
    tokens = register_and_login(db_client)

    with query_counter() as counter:
        assert me(db_client, tokens["access_token"]).status_code == 200

    assert counter.count == 1, counter.statements  # user + denylist in ONE query


def test_swagger_says_logout_takes_the_access_token(db_client: TestClient) -> None:
    operation = db_client.get("/openapi.json").json()["paths"][f"{AUTH}/logout/"]["post"]

    assert "access token" in operation["description"].lower()
    assert operation.get("security")  # the Bearer header is documented (optional)


def test_a_row_stays_while_the_clock_leeway_still_lets_its_token_in(
    db_client: TestClient, run_db: RunDb
) -> None:
    # Tokens pass up to CLOCK_LEEWAY (30 s) after expiry: the row must outlive that
    tokens = register_and_login(db_client)
    user_id = run_db(lambda session: session.scalar(select(User.id).where(User.email == EMAIL)))

    async def add_just_expired(session: AsyncSession) -> None:
        session.add(
            RevokedAccessToken(
                jti="just-expired",
                user_id=user_id,
                expires_at=datetime.now(UTC) - timedelta(seconds=10),
            )
        )

    run_db(add_just_expired)
    logout(db_client, tokens["refresh_token"], tokens["access_token"])

    assert "just-expired" in [row.jti for row in denylist_rows(run_db)]
