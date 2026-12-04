# ADR 0008: Idempotency keys for creating URLs

- **Status:** Accepted
- **Date:** 2026-12-04
- **Requirements:** R11 (Phase 9: idempotency, before anything retries a create)

## Context

`POST /api/v1/urls` is not idempotent: two identical requests create two links. A
client whose answer got lost (timeout, dropped connection, a phone going into a
tunnel) can't know whether the URL was created. If it retries, it may get a duplicate;
if it doesn't, it may have nothing. Phase 9b also adds messaging, where "at least
once" delivery makes duplicates normal. Every write that may be repeated must
be safe to repeat.

## Options

1. **No keys:** clients must not retry creates (or must search for duplicates).
2. **Keys with a stored response and an "in progress" lock** (the classic pattern):
   reserve the key in one transaction, create in another, save the response in a third.
   A crash between them leaves a key stuck "in progress".
3. **Keys stored in the SAME transaction as the URL:** the key row points at the URL
   it created. Either both exist or neither does.

## Decision

Option 3 (`app/services/urls.py: create_once`, table `idempotency_keys`).

| Rule | Decision | Why |
|---|---|---|
| Header | `Idempotency-Key`, optional, 1–255 visible ASCII characters (a UUID) | The name of the IETF draft and Stripe; no key = no change |
| Scope | Per user: primary key `(owner_id, key)` | One user's key never touches another's URL |
| Same key, same body | `201` with the URL it created, header `Idempotent-Replayed: true` | The client gets its answer; no duplicate |
| Same key, other body | `422 idempotency_key_reused` | A client bug; hiding it would be worse |
| "Same body" | sha256 of the VALIDATED body as sorted JSON | Spacing and key order don't matter |
| Concurrency | Checked after locking the owner's row (`SELECT ... FOR UPDATE`, as for the Free limit); the primary key is the last guard | Two requests with one key can't both create |
| Failure | A failed request (409, 403, 422...) stores nothing | The client may fix the body and reuse the key |
| Replay content | The URL as it is NOW (not a copy of the first response) | Nothing big to store; the URL is the resource |
| Lifetime | 24 hours: older keys are ignored, and deleted nightly (02:30 UTC, Celery beat) | Retries happen within minutes; the table stays small |
| Browsers | CORS allows `Idempotency-Key` and exposes `Idempotent-Replayed` | A frontend can use it |

## Consequences

- Clients can safely retry a create: same key, same URL. The frontend guide shows how
  (`crypto.randomUUID()` per click, reused by retries).
- One more small table and one primary-key lookup per create that sends a key.
- A replay shows the URL's current state (e.g. its preview may have arrived since),
  not a byte-for-byte copy of the first answer.
- Only creating a URL takes a key; `PUT` and `DELETE` are already idempotent by nature.
