# ADR 0001: Modular monolith with a few satellite services

- **Status:** Accepted
- **Date:** 2026-12-02
- **Requirement:** R7 (monolith vs microservices trade-offs)

## Context

The URL shortener is one FastAPI application (`app/`) with PostgreSQL, Redis and
Celery. One developer builds and runs it.

Module 9 adds a **URL preview** feature: when a link is created, we download the
destination page and read its title, description and favicon. That page lives on a
website we do not control. It can be slow, huge, broken or hostile (it can redirect
us to `http://localhost`, `http://redis:6379` or the cloud metadata address
`169.254.169.254`).

We have to decide how to split the system before we add this feature.

## Options

| | Option | In short |
|---|---|---|
| 1 | **Pure monolith** | Add preview fetching as a function inside `app/services/urls.py` |
| 2 | **Full microservices** | Split users, URLs, clicks and analytics into separate services, each with its own database |
| 3 | **Modular monolith + satellite services** | Keep the shortener as one well-organised app; move only risky or background work out (Preview Service, workers, gateway) |

### Trade-offs we compared

| Topic | Monolith | Microservices |
|---|---|---|
| Deployment | One unit, simple; every change redeploys everything | Each service deploys alone; many pipelines to maintain |
| Scaling | Copy the whole app | Scale only the busy service |
| Failure isolation | One bug can stop everything | One service fails, the others continue (only if designed for it) |
| Data ownership | One database, joins and transactions are easy | One database per service, no cross-service joins, harder consistency |
| Latency | In-process calls (nanoseconds) | Network calls (milliseconds) that can time out |
| Debugging | One log, one stack trace | Needs request IDs and tracing across services |
| Team size | Fits small teams | Pays off when many teams must work independently |
| Operational cost | Few containers | More containers, monitoring and configuration |

## Decision

**Option 3: a modular monolith plus a few satellite services.**

- The shortener stays one application, split inside into clear layers
  (`api/`, `services/`, `repositories/`, `models/`).
- **The Preview Service is a separate application.** Fetching strangers' pages is
  slow and risky. On its own it gets its own timeouts, its own resources and an SSRF
  guard. If an attacker tricks it into calling an internal address, it reaches a
  service that holds **no database password and no data**. A slow website can slow
  the Preview Service, but never redirects.
- **Users, URLs and clicks stay together.** They share data tightly: a URL belongs
  to a user and a click belongs to a URL. "List my URLs" with owner checks is one
  SQL query today. Split, every request would need a network call between services
  and we would lose single-transaction safety. The services could not be deployed
  apart, so we would build a *distributed monolith* (below).
- Background work runs in **workers** (Celery today, RabbitMQ and Kafka consumers
  later), and one **API gateway** is the single public entrance.

### The anti-pattern we avoid: the distributed monolith

A *distributed monolith* has many services that cannot work without each other:
one crashes when another is down, they share database tables, or they must all be
deployed together. It has every cost of microservices and none of the benefits.

Our guards against it:

- The redirect path (`GET /{short_code}`) never calls the Preview Service.
- Creating a URL never fails because of the Preview Service: on any error the URL
  is saved with `preview_status = "failed"` (Phase 4).
- Timeouts, retries and circuit breakers on every network call (Phases 5 and 6).
- Asynchronous messages, so the shortener does not wait at all (Phase 9).
- The Preview Service owns no data and has no database access. It only returns
  data, and the shortener stores it.

## Consequences

**Good**

- Redirects keep working if the Preview Service crashes.
- Risky network code is isolated from the database and from the users' data.
- The core app keeps simple joins and transactions.

**Costs**

- More containers to run and watch.
- Network calls can fail or be slow, so they need timeouts, retries and circuit
  breakers.
- One request can cross several services, so logs need a shared `X-Request-ID`.

**When to revisit**

If analytics traffic grows much faster than the rest, analytics could become its
own service. The read model built in Phase 10 (CQRS) prepares for that split.
