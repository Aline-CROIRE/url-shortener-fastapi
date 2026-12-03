# ADR 0005: Circuit breakers in Redis for the Preview Service

- **Status:** Accepted
- **Date:** 2026-12-03
- **Requirements:** R11 (resilience between services; Phase 6: circuit breaker)

## Context

Retries (ADR 0004) fix short hiccups. They make a real outage worse: with the
Preview Service down, EVERY URL creation still waits for every attempt (we
measured about 3 s each in Phase 4), and every caller keeps sending work to a
service that cannot do it.

Failures also have two different causes:

- the **Preview Service** itself is broken (down, `500`, `503`, broken answers);
- one **website** is broken (the service answers `502`/`504`): the service is fine,
  only that site fails.

Gunicorn runs several workers, and production may run several copies of the app.
They must agree on whether the service is broken.

## Options

1. **No breaker:** every user pays the full timeout during an outage.
2. **A library breaker kept in memory** (e.g. `pybreaker`, `aiobreaker`): each worker
   has its own state, so each must discover the outage on its own.
3. **A hand-written breaker whose state lives in Redis:** one state for all workers
   and copies. The brief asks for it to be written by hand.

## Decision

Option 3, in `app/resilience/circuit_breaker.py` (generic) and
`app/clients/preview_breaker.py` (used for previews).

| Rule | Value | Why |
|---|---|---|
| States | CLOSED → OPEN → HALF_OPEN → CLOSED/OPEN | The classic breaker |
| Trip | 5 failures in a row within 60 s (`PREVIEW_BREAKER_*`) | One failure is bad luck; five in a row is an outage |
| Open | 30 s, answer `preview_status: skipped` at once | Instant for users, no load on the sick service |
| Half-open | ONE trial call (`SET NX`: one winner among all workers) | Don't flood a service that is just recovering |
| Breakers | `preview-service` + one per website (`preview-domain:<host>`) | A bad website must not stop previews for all others |
| Blame | `500`, `503`, bad JSON, cannot connect = service; `502`, `504`, slow answer = website; `4xx` = nobody | Each failure counts against the right breaker |
| Storage | 4 Redis keys per breaker; TTLs are the timers; one atomic command per step | Shared by all workers, no locks, Redis cleans up |
| Without Redis | In-memory store (per worker) | Development and tests |
| Redis down | **Fail open**: calls go through, a warning is logged | A safety device must never become a new way to fail |
| Connect timeout | 1 s to the Preview Service | On our own network, "no connection in 1 s" means down |

## Consequences

- During an outage, users get their URL at once with `preview_status: skipped`.
  These rows can be previewed later (a backfill, or Phase 9's async mode).
- About 2 more Redis round trips per URL creation (well under a millisecond each).
- A Preview Service that accepts connections but answers very slowly is blamed on
  the websites, not on the service: its breaker does not trip. That is a known gap;
  Phase 9's async mode removes the user's wait anyway.
- One breaker per website means many small keys; every key has a TTL, so Redis
  removes them by itself.
