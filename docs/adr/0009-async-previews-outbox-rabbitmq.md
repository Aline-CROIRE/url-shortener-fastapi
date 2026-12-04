# ADR 0009: Async previews with a transactional outbox and RabbitMQ

- **Status:** Accepted
- **Date:** 2026-12-04
- **Requirements:** R11 (Phase 9: messaging, outbox, dead-letter queue)

## Context

In sync mode (Phase 4) creating a URL waits for the Preview Service: up to 3 s, and
a preview is lost when the service is down for longer than the retries. The user
doesn't need the preview to get their short link. The work can happen later, in the
background, if we can hand it over **reliably**.

The hard part is the hand-over. "Save the URL, then publish a message" touches two
systems. A crash, or RabbitMQ being down, between the two steps leaves a URL that
nobody will ever preview (the *dual-write problem*). Publishing first is worse: a
message about a URL that was then rolled back.

## Options

1. **Publish to RabbitMQ in the request**, after the commit: the dual-write problem.
2. **A Celery task** (we have Celery): same dual write (`.delay()` after the commit),
   and the brief asks for RabbitMQ.
3. **Transactional outbox + relay + RabbitMQ:** write the event into a table in the
   SAME transaction as the URL; a separate relay publishes it.

For the relay (Aline's decision):

- **a.** Polling with `SELECT ... FOR UPDATE SKIP LOCKED` every second.
- **b.** Postgres `LISTEN/NOTIFY`, plus polling as a safety net.
- **c.** Change data capture (Debezium reading the WAL): far too heavy for us.

## Decision

Option 3, relay **3a (polling)**.

| Part | Decision | Why |
|---|---|---|
| Outbox | Table `outbox_events` (BIGINT id, UUID `event_id`, `event_type`, JSONB `payload`), written in the create transaction | URL and event: both or neither |
| Response | `201` at once, `preview_status: pending` | The user never waits for a website |
| Relay | Own process; every round in ONE transaction: `SELECT … ORDER BY id LIMIT 100 FOR UPDATE SKIP LOCKED`, publish each, `DELETE` them; sleeps 1 s when the outbox is empty | Simple and safe: nothing is missed; two relays never take the same event |
| Publishing | Publisher confirms, `mandatory=True`, `on_return_raises=True`, PERSISTENT messages, `message_id` = `event_id` | RabbitMQ stores it before we delete it. A test found that without `on_return_raises` an unroutable event was silently dropped |
| Delivery | **At least once**: a crash after publishing but before deleting sends an event twice | The only honest promise across two systems |
| Topology | Topic exchange `url_shortener.events` → durable queue `preview.requests`; `preview.requests.retry` (TTL 10 s, dead-letters back to the exchange); dead-letter exchange `url_shortener.dead` → `preview.requests.dead` | Delayed retries without a plugin; nothing is ever thrown away |
| Worker | Own process (`app/messaging/preview_worker.py`), prefetch 10; uses the same client stack as sync mode (breakers, retries, Consul) with a 15 s budget | Nobody waits, so a slow page may take the full 10 s |
| Decisions | ok / website failed / refused → save, **ack**. Service down or breaker open → copy to the retry queue with `x-attempt + 1`, then ack. Broken message, or the 5th failed try → save `failed`, **reject** → dead-letter queue | Only a service problem is worth waiting for; poison messages never loop |
| Duplicates | `UPDATE urls … WHERE id = :id AND preview_status = 'pending'` | An idempotent consumer: a second delivery changes nothing |
| Tracing | The `X-Request-ID` of the `POST` travels in the event and the message header; the worker uses it for its logs and its call to the Preview Service | One id: gateway → app → worker → Preview Service |
| Where the worker lives | In the shortener's code base (`app/messaging/`), not `workers/preview_worker/` as the brief suggested | It owns no data of its own: it writes the shortener's `urls` table, like the Celery worker. A separate process, not a separate service (ADR 0001) |
| The app and RabbitMQ | The app never connects to RabbitMQ (no `depends_on`) | RabbitMQ down = previews wait in the outbox; links are still created |

## Consequences

- Creating a URL takes about the same time with or without the Preview Service; a
  Preview Service outage only delays previews (tested: 32 s outage, then `ok`).
- Three more processes to run (RabbitMQ, relay, worker); more to monitor (queue
  lengths, the dead-letter queue).
- Up to ~1 s extra delay before a preview starts (polling). `LISTEN/NOTIFY` could make
  it instant if that ever matters.
- A queue's arguments can't change once it exists: changing `PREVIEW_JOB_RETRY_SECONDS`
  means deleting `preview.requests.retry` first.
- Classic durable queues are used for simplicity; quorum queues (replicated) would be
  the choice for a multi-node RabbitMQ cluster.
- `sync` mode still exists for setups without RabbitMQ.
