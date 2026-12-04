"""The nightly clean-up of expired idempotency keys (they are only kept 24 hours)."""

from datetime import UTC, datetime, timedelta
from itertools import count

from celery.schedules import crontab
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import URL, IdempotencyKey, User
from app.services.idempotency import IDEMPOTENCY_KEY_TTL
from app.worker.celery_app import celery_app
from app.worker.tasks import purge_idempotency_keys_task

_numbers = count(1)


def seed_key(session: Session, age: timedelta) -> str:
    n = next(_numbers)
    user = User(email=f"purge{n}@example.com", username=f"purge{n}", hashed_password="!")
    url = URL(original_url="https://www.python.org/", short_code=f"purge{n}", owner=user)
    session.add(url)
    session.flush()
    key = f"key-{n}"
    session.add(
        IdempotencyKey(
            owner_id=user.id,
            key=key,
            request_hash="a" * 64,
            url_id=url.id,
            created_at=datetime.now(UTC) - age,
        )
    )
    session.commit()
    return key


def test_only_expired_keys_are_deleted(worker_db: Session) -> None:
    old = seed_key(worker_db, IDEMPOTENCY_KEY_TTL + timedelta(minutes=5))
    fresh = seed_key(worker_db, timedelta(hours=1))

    deleted = purge_idempotency_keys_task.apply().get()

    worker_db.expire_all()
    left = set(worker_db.scalars(select(IdempotencyKey.key)))
    assert deleted >= 1
    assert old not in left
    assert fresh in left


def test_a_second_run_finds_nothing_more(worker_db: Session) -> None:
    seed_key(worker_db, IDEMPOTENCY_KEY_TTL + timedelta(minutes=5))
    purge_idempotency_keys_task.apply().get()

    assert purge_idempotency_keys_task.apply().get() == 0


def test_the_clean_up_runs_every_night() -> None:
    entry = celery_app.conf.beat_schedule["purge-idempotency-keys"]

    assert entry["task"] == purge_idempotency_keys_task.name
    assert entry["schedule"] == crontab(hour=2, minute=30)  # after the 02:00 archive
