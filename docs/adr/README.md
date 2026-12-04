# Architecture Decision Records (ADRs)

An ADR is a short page that records **one** important design decision: the
situation, the options we compared, what we chose, and what it costs us.
ADRs are never rewritten. If a decision changes, a new ADR replaces the old one
and the old one's status becomes "Superseded by ADR-XXXX".

| ADR | Decision | Status |
|---|---|---|
| [0001](0001-monolith-vs-microservices.md) | Modular monolith with a few satellite services | Accepted |
| [0002](0002-preview-metadata-fields-not-unique.md) | Preview fields are nullable and not unique | Waiting for instructor |
| [0003](0003-preview-service-layout-and-shared-code.md) | `preview_service/` is its own package; services share contracts, not code | Accepted |
| [0004](0004-retry-preview-calls-with-tenacity.md) | Retry temporary Preview Service failures with tenacity: full-jitter backoff, inside the time budget, at one layer only | Accepted |
| [0005](0005-circuit-breakers-in-redis.md) | Hand-written circuit breakers (service + per website), state in Redis, fail open | Accepted |
| [0006](0006-service-discovery-with-consul.md) | Service discovery with Consul's HTTP API: self-registration + health checks, client-side load balancing, cached lookups with a fallback | Accepted |
| [0007](0007-api-gateway.md) | Our own FastAPI gateway as the one public entry; `/api/v1/preview` and `/metrics` stay internal | Accepted |
| [0008](0008-idempotency-keys.md) | `Idempotency-Key` on URL creation: key stored in the same transaction as the URL, replay returns the URL, 24 h | Accepted |
| [0009](0009-async-previews-outbox-rabbitmq.md) | Async previews: transactional outbox, polling relay (SKIP LOCKED), RabbitMQ with retry and dead-letter queues, an idempotent worker | Accepted |
| [0010](0010-kafka-cqrs-analytics-read-model.md) | Click events through the outbox to Kafka; a consumer group builds a CQRS read model for daily analytics | Accepted |
| [0011](0011-event-sourcing-url-history.md) | An append-only `url_events` history per URL, replayable; the urls row is a checked copy | Accepted |

## Template

```markdown
# ADR NNNN: <decision in a few words>

- **Status:** Proposed | Accepted | Superseded by ADR-XXXX
- **Date:** YYYY-MM-DD

## Context      <- the problem and the facts
## Options      <- what we could do
## Decision     <- what we chose and why
## Consequences <- what gets better, what it costs, when to revisit
```
