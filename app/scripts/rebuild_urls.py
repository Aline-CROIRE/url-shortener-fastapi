"""Check (and repair) every URL against its event history (event sourcing, Phase 11).

    python -m app.scripts.rebuild_urls             # report only: which rows disagree
    python -m app.scripts.rebuild_urls --apply     # also rewrite those rows from the events
    python -m app.scripts.rebuild_urls --backfill  # give URLs without history a first
                                                   # "url.imported" snapshot event

The events are the source of truth; the urls row is a fast copy. Replaying each URL's
events must give exactly its row. A difference means something changed the row
without writing an event (a manual UPDATE, a bug): --apply puts the row back to what
the history says, and logs every field it changed.
"""

import argparse
import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.db.database import create_engine, create_session_factory
from app.models import URL
from app.repositories.tag import TagRepository
from app.repositories.url_events import UrlEventRepository
from app.services.url_events import URL_IMPORTED, UrlState, differences, replay, snapshot

SessionFactory = Callable[[], AsyncSession]
# URLs per transaction: few round trips, and no lock is held for long
BATCH_SIZE = 500


@dataclass
class Report:
    """What the run found (and did)."""

    checked: int = 0
    matching: int = 0
    without_history: int = 0
    backfilled: int = 0
    repaired: int = 0
    differences: dict[str, dict[str, tuple[Any, Any]]] = field(default_factory=dict)


async def repair(session: AsyncSession, url: URL, state: UrlState) -> None:
    """Rewrite the event-owned fields of the row from the replayed state."""
    url.original_url = state.original_url
    url.custom_alias = state.custom_alias
    url.expires_at = datetime.fromisoformat(state.expires_at) if state.expires_at else None
    url.is_active = state.is_active
    if state.title is not None:
        url.title = state.title
    if state.description is not None:
        url.description = state.description
    url.tags = await TagRepository(session).get_or_create_many(state.tags)
    if state.deleted and url.deleted_at is None:
        url.deleted_at = func.now()
    elif not state.deleted:
        url.deleted_at = None


def imported_event(url: URL) -> dict[str, Any]:
    """Return the url.imported row for a URL that has no history yet."""
    data = {**snapshot(url), "deleted": url.deleted_at is not None}
    return {"url_id": url.id, "event_type": URL_IMPORTED, "data": data, "actor_id": None}


async def check_batch(
    session: AsyncSession, urls: list[URL], report: Report, *, apply: bool, backfill: bool
) -> None:
    """Compare a batch of URLs with their histories; backfill or repair if asked."""
    repository = UrlEventRepository(session)
    histories = await repository.for_urls([url.id for url in urls])  # ONE query
    imports = []
    for url in urls:
        report.checked += 1
        state = replay(histories.get(url.id, []))
        if state is None:
            report.without_history += 1
            if backfill:
                imports.append(imported_event(url))
            continue
        found = differences(state, url)
        if not found:
            report.matching += 1
            continue
        report.differences[url.short_code] = found
        if apply:
            await repair(session, url, state)
            report.repaired += 1
    await repository.add_first_events(imports)  # ONE bulk INSERT
    report.backfilled += len(imports)


async def rebuild(
    session_factory: SessionFactory,
    *,
    apply: bool = False,
    backfill: bool = False,
    batch_size: int = BATCH_SIZE,
) -> Report:
    """Check every URL, batch_size at a time, one short transaction per batch.

    Keyset paging (id > the last id seen) never skips or repeats a URL; FOR UPDATE
    keeps a batch's URLs from changing while they are compared and repaired.
    """
    report = Report()
    last_id = 0
    while True:
        async with session_factory() as session, session.begin():
            urls = list(
                await session.scalars(
                    select(URL)
                    .where(URL.id > last_id)
                    .order_by(URL.id)
                    .limit(batch_size)
                    .options(selectinload(URL.tags))
                    .with_for_update(of=URL)
                )
            )
            if not urls:
                return report
            await check_batch(session, urls, report, apply=apply, backfill=backfill)
            last_id = urls[-1].id


def print_report(report: Report, *, apply: bool) -> None:
    """Print a short, readable summary."""
    print(f"URLs checked:          {report.checked}")
    print(f"  match their history: {report.matching}")
    print(f"  without history:     {report.without_history} (backfilled: {report.backfilled})")
    print(f"  differ:              {len(report.differences)} (repaired: {report.repaired})")
    for code, found in report.differences.items():
        for name, (events_say, row_says) in found.items():
            print(f"    {code}.{name}: events say {events_say!r}, row says {row_says!r}")
    if report.differences and not apply:
        print("Run again with --apply to rewrite these rows from their events.")


async def run(apply: bool, backfill: bool) -> Report:  # pragma: no cover - CLI glue
    """Connect, rebuild, print."""
    engine = create_engine(get_settings().database_url)
    try:
        report = await rebuild(create_session_factory(engine), apply=apply, backfill=backfill)
    finally:
        await engine.dispose()
    print_report(report, apply=apply)
    return report


def main(argv: list[str] | None = None) -> None:  # pragma: no cover - CLI glue
    """Read the options and run."""
    parser = argparse.ArgumentParser(description="Check URLs against their event history.")
    parser.add_argument("--apply", action="store_true", help="rewrite rows that differ")
    parser.add_argument("--backfill", action="store_true", help="add history to old URLs")
    options = parser.parse_args(argv)
    asyncio.run(run(options.apply, options.backfill))


if __name__ == "__main__":  # pragma: no cover
    main()
