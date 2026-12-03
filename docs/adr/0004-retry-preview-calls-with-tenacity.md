# ADR 0004: Retry Preview Service calls with tenacity

- **Status:** Accepted
- **Date:** 2026-12-03
- **Requirements:** R11 (resilience between services; Phase 5: retries with backoff)

## Context

Since Phase 4, creating a URL asks the Preview Service for a preview. Networks and
services have short hiccups: a container restarting refuses connections for a
second, or a busy service answers `503`. One failed call today means
`preview_status: failed` even when a second try 100 ms later would have worked.

But retries are also dangerous:

- Retrying a **decision** (`422 blocked_url`) gives the same answer again and wastes work.
- Retrying a **slow** service sends it more work exactly when it is overloaded.
- If 1000 callers fail together and all retry after exactly 1 s, they hit the
  service together again (a *thundering herd*).
- If two layers each retry 3 times, one user request becomes 3 x 3 = 9 calls
  (*retry amplification*).
- Every wait makes the user wait.

## Options

1. **No retries.** Simple, but every hiccup loses a preview.
2. **A hand-written loop** (`for attempt in range(n)` + `asyncio.sleep`). About 30
   lines we must write, test and keep correct (jitter, caps, stopping on time).
3. **tenacity**, the standard Python retry library: the same rules, declared in a
   few lines, with async support and years of production use.

## Decision

Option 3, **tenacity 9.2.1**, with these rules (in `app/clients/preview_client.py`):

| Rule | Value | Why |
|---|---|---|
| What is retried | `502`, `503`, `504`; refused or dropped connection | Temporary: a moment later it can work |
| Never retried | 4xx (decisions), `500` (a bug), bad JSON, **timeouts** | Same answer every time, or it would overload a slow service |
| Attempts | 3 in total (`PREVIEW_RETRY_ATTEMPTS`, 1–5) | Enough for a hiccup; more only hammers a sick service |
| Wait | Random between 0 and `0.1 x 2^n` s, at most 1 s (**full jitter**) | Spreads callers out; no thundering herd |
| Budget | All attempts and waits inside `PREVIEW_TIMEOUT_SECONDS` (3 s); tenacity also stops before a wait that would end past it | The user's wait never grows because of retries |
| Where | Only in the shortener's client. The Preview Service does **not** retry websites | One layer of retries: no amplification |

The call is safe to repeat: asking for a preview changes nothing on the Preview
Service (it is *idempotent*). Creating a URL is not, which is why Phase 9 adds an
`Idempotency-Key` before anything retries a `POST /api/v1/urls`.

## Consequences

- Short hiccups no longer lose previews; the logs show each retry with the request id.
- One more dependency (`tenacity`, pure Python, no dependencies of its own), checked
  by `pip-audit` in CI like the others.
- When the Preview Service is really **down**, every user still pays up to 3 s.
  Retries do not fix that; the circuit breaker (Phase 6) will.
