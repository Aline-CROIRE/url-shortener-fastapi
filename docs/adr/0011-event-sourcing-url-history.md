# ADR 0011: Event sourcing for URL history

- **Status:** Accepted
- **Date:** 2026-12-04
- **Requirements:** R11 (Phase 11: event sourcing, a history endpoint, a rebuild script)

## Context

A `urls` row says what a link is NOW. It can't answer "who switched this link off,
and when?" or "what did it point to last week?". Audits and support need the
history; a bug or a manual `UPDATE` that changes a row leaves no trace.

## Options

1. **An audit table filled by a database trigger:** catches everything, but records
   column changes, not intentions (no "archived" vs "updated by owner"), and the
   app can't replay it as its own model.
2. **Full event sourcing:** events are the ONLY storage, state is always computed.
   Every read would replay (or need snapshots); a big change for a working app.
3. **Event sourcing for history, the row as a projection:** every change appends an
   event in the same transaction; the row stays as the fast current state, and a
   script checks it against the events (and can rebuild it).

## Decision

Option 3.

| Part | Decision | Why |
|---|---|---|
| Table | `url_events`: id, `url_id`, `version` (UNIQUE per URL), `event_type`, `data` JSONB, `actor_id`, `occurred_at` | One ordered history per URL |
| Events | `url.created` (full snapshot), `url.updated` (only the fields sent), `url.archived` (nightly job), `url.deleted`, `url.imported` (backfill) | Intentions, not just column diffs |
| Writing | In the SAME transaction as the change (create, update, delete in `URLService`; the archive's bulk `INSERT … SELECT`) | Row and history can't disagree |
| Order | `version = max + 1`, computed by Postgres while the URL row is locked; UNIQUE (url_id, version) as the last guard | 1, 2, 3… with no gaps or duplicates |
| Append-only | A trigger refuses any `UPDATE`; only `actor_id → NULL` (ON DELETE SET NULL when a user is deleted) is allowed | History is never rewritten; privacy still works |
| Replay | `replay(events)`: a pure fold, oldest first; unknown (newer) event types only move the version | Testable without a database; old code survives new events |
| History API | `GET /api/v1/urls/{code}/history/` (owner or Admin): events, replayed state, `matches_current` | Audits and support in one call |
| Rebuild | `python -m app.scripts.rebuild_urls` reports differences; `--apply` rewrites the row from its events; `--backfill` adds `url.imported` to older URLs; one short transaction (row lock) per URL | Detect and repair drift safely |
| Outside the log | `click_count` (Kafka/clicks) and a preview filling EMPTY title/description/favicon | Derived data from other systems, not the owner's changes; `differences()` skips those fields when the events never set them |

## Consequences

- Every URL change costs one more INSERT in its transaction.
- The history grows forever (a few rows per URL); old events could be summarised into
  a snapshot event later if ever needed.
- URLs created before Phase 11 have no history until `--backfill` runs.
- A manual `UPDATE` on `urls` is now visible as drift, and reversible with `--apply`.
