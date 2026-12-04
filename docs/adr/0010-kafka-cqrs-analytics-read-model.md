# ADR 0010: Kafka click events and a CQRS read model for analytics

- **Status:** Accepted
- **Date:** 2026-12-04
- **Requirements:** R11 (Phase 10: Kafka with aiokafka in KRaft mode, CQRS read models)

## Context

The analytics report (Module 6, F2.5) counts the `clicks` table with `COUNT(*) …
GROUP BY` on every request. That is correct, but it gets slower as clicks grow, and
it runs on the same tables the redirect path writes to. Dashboards ask the same few
questions over and over ("clicks per day", "total"), so the answers can be kept
ready.

## Options

1. **Keep counting on read:** simple, slower with size.
2. **Counters updated in the click transaction:** fast, but every click then also
   locks the counter rows, and every new view means changing the write path.
3. **CQRS:** the write side emits events; a separate consumer keeps read-optimised
   tables. New views are new consumers; nothing on the write path changes.

Transport: RabbitMQ (already here) or Kafka. RabbitMQ deletes a message once one
worker handled it. Kafka keeps an ordered log that many consumer groups can read,
each at its own pace, and replay from the start. That's what a read model needs
(rebuild it, or add a new one later from the same events).

## Decision

Option 3 over Kafka (`apache/kafka:4.1.1`, KRaft mode: no ZooKeeper; `aiokafka`).

| Part | Decision | Why |
|---|---|---|
| Event | `click.recorded` {`url_id`, `clicked_at`, `country`}; no IP, no user agent | The read model counts; personal data must not spread into a log others read |
| Writing it | The Celery click task adds an outbox row **in the same transaction** as the click (`ANALYTICS_EVENTS=true`) | No lost or invented events (ADR 0009's outbox) |
| Relays | Two relays share the outbox: `outbox-relay` claims `preview.*` → RabbitMQ, `kafka-relay` claims `click.*` → Kafka (both `FOR UPDATE SKIP LOCKED`) | Each broker for what it's good at |
| Producer | `acks="all"`, `enable_idempotence=True`, key = `url_id`, headers `event-id`, `event-type` | Durable sends; one URL's clicks in one partition, in order |
| Topic | `url.clicks`, 3 partitions (auto-created in dev) | Up to 3 consumers of the group in parallel |
| Consumer | Group `analytics-read-model`, manual commit AFTER the database write, `earliest` | At least once; a new group replays everything |
| Idempotency | `processed_events (consumer, event_id)` inserted in the same transaction as the counts | A redelivered event counts once ("inbox") |
| Read model | `url_click_totals` (total, last click), `url_daily_clicks` (url, UTC day, clicks); `+ 1` and `greatest()` done by Postgres | Primary-key reads; out-of-order events keep the latest click |
| Failures | Broken event → `url.clicks.dead` topic, commit; database down → retry the same event (offset not committed); URL gone → skip | Never lose, never loop, never block on poison |
| Query | `GET /api/v1/analytics/{code}/daily/` reads only the read model, same access rules (Premium/Admin, owner) | The "Q" side of CQRS |

## Consequences

- Daily analytics are two primary-key lookups at any size, and the click path is
  unchanged apart from one outbox row.
- **Eventual consistency:** a click appears in the read model about a second later.
  The full report (`/analytics/{code}/`) still counts the clicks table and is exact.
- The read model can be rebuilt by resetting the group's offsets to the start and
  clearing the three tables (Kafka keeps events for its retention period: 7 days by
  default; older history would come from the clicks table, see Phase 11).
- Two more processes and Kafka to run. Production uses one broker; a real cluster
  needs 3 brokers and a replication factor of 3.
