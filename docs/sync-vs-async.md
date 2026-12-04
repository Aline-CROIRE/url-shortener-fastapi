# Synchronous vs asynchronous communication in the URL shortener

Module 9, Phase 12 (R12). Every number below was **measured** on this project in
Docker during Phases 4–10 (Windows host, Docker Desktop, real internet). They are
single runs, not benchmarks: they show the shape of each trade-off, not exact figures.

## 1. The three styles we use

| | Synchronous request/response | Asynchronous messaging (jobs) | Event streaming (log) |
|---|---|---|---|
| Our tool | HTTP + JSON (httpx → FastAPI) | RabbitMQ (aio-pika) | Kafka (aiokafka) |
| The caller… | waits for the answer | hands over a job and moves on | records a fact and moves on |
| A message is… | a request with one reply | a **job** for **one** worker; deleted once done | an **event** kept in an ordered log; many readers |
| If the other side is down | the caller fails or waits (timeouts, retries, breaker) | the job waits in a queue | the event waits in the log |
| Coupling in time | both must be up now | only the broker must be up | only the broker must be up |
| Consistency | immediate | eventual (seconds) | eventual (seconds) |
| Where in our system | gateway → app; app → Preview Service (`sync` mode); app → Consul | preview jobs (`preview.requested`) | click events (`click.recorded`) → read model |

A fourth piece sits under both async styles: the **transactional outbox**. The event
is written in the same database transaction as the change, so the hand-over to the
broker can't be lost (ADR 0009).

## 2. What we measured

### Creating a URL with a preview

| Situation | Sync (`PREVIEW_MODE=sync`) | Async (`PREVIEW_MODE=async`) |
|---|---|---|
| Preview Service up, fast site | `201` in **~0.8–1.8 s**, preview already filled (Phase 7) | `201` in **0.52 s** with `pending`; preview `ok` **3.9 s** later (Phase 9b) |
| First fetch of a slow site | `201` after **3.27 s**, `preview_status: failed` (the 3 s budget ran out, Phase 7) | `201` at once; the worker allows 15 s, so the preview usually still arrives |
| Website answers 503 every time | `201` after **2.46 s**: 3 attempts, then `failed` (Phase 5) | `201` at once; the worker stores `failed` (the website is to blame, so no retry) |
| Preview Service **stopped** | `201` after **3.1 s**, `failed` (Phase 4). With the 1 s connect timeout: **1.1 s** each; after 5 failures the breaker opens: **0.09 s**, `skipped` (Phase 6) | `201` in **0.14 s**; the worker retried every 10 s; service back → `ok` after **32 s** (Phase 9b) |
| RabbitMQ stopped | not involved | `201` as usual; events wait in the outbox, published when it's back |

What the table shows:

- **Sync puts every dependency's latency and failures on the user's request.**
  Retries (Phase 5) and the circuit breaker (Phase 6) limit the damage, but the best
  case is still "the user waits for a website we don't control".
- **Async makes the user's wait independent of the Preview Service.** The cost is
  `pending` for a few seconds, plus three more processes (relay, RabbitMQ, worker).
- **An outage changes meaning.** In sync mode an outage loses previews; in async
  mode it only delays them, because the work is kept and retried.

### Click analytics

| Question | Counting on read (`/analytics/{code}/`) | CQRS read model (`/analytics/{code}/daily/`) |
|---|---|---|
| How fresh? | exact, at the moment of the request | **~3 s** behind the clicks (3 clicks visible 3.0 s later, Phase 10) |
| Cost per request | `COUNT … GROUP BY` over the URL's clicks (grows with clicks) | two primary-key lookups (constant) |
| Cost per click | none extra | one outbox row, one Kafka message, one consumer transaction |

## 3. How to choose

Ask these in order:

1. **Does the caller need the answer to continue?** (login, "is this alias free?", the
   redirect itself) → **synchronous**. Protect it with timeouts, retries for
   *temporary* failures only, a circuit breaker, and service discovery.
2. **Is it work that can finish later, done once, by one worker?** (fetch a preview,
   send an email) → **a job queue (RabbitMQ)**, with retries, a dead-letter queue and
   an idempotent worker.
3. **Is it a fact that several parts of the system may care about, now or later?**
   (a click happened, a URL changed) → **an event log (Kafka)**: keep it, let every
   consumer group read it at its own pace, replay it to rebuild read models.
4. **Does the change and the message have to agree?** → write the message through the
   **outbox**, in the same transaction as the change.
5. **Can the receiver get the same message twice?** With any broker the answer is yes
   (at least once). Make it **idempotent**: `WHERE preview_status = 'pending'` in the
   worker, `processed_events` in the analytics consumer, `Idempotency-Key` for API clients.

### Our interactions, classified

| Interaction | Style | Why |
|---|---|---|
| Client → gateway → app | sync (HTTP) | the user waits for their link or redirect |
| Redirect `/{code}` | sync, inside one service | must answer in milliseconds; never calls another service |
| App → Preview Service, `sync` mode | sync (HTTP + retries + breaker + Consul) | kept for setups without RabbitMQ |
| App → Preview Service, `async` mode (default) | job (outbox → RabbitMQ → worker) | nobody needs the preview to get the link |
| Click → analytics | event (outbox → Kafka → consumer group) | a fact; other readers can be added; the read model can be rebuilt |
| URL changes → history | event log inside PostgreSQL (`url_events`) | replayable history in the same transaction (event sourcing, ADR 0011) |
| Preview Service → Consul | sync (HTTP), in the background | registration must not delay start-up |

## 4. gRPC (considered, not built)

gRPC is synchronous request/response over HTTP/2, with a typed contract (a `.proto`
file), generated client code, binary Protobuf messages and streaming. It shines for
**many small, internal, synchronous calls** between services that you own, where
JSON parsing and HTTP/1.1 connections become a measurable cost, and a strict
contract between teams helps.

We decided **not** to build it (Aline's choice, Phase 12):

- Our only service-to-service request is "preview this URL": one call per URL
  creation, and in the default `async` mode it isn't even on the user's path. The
  time goes to the remote website (seconds), not to JSON (microseconds).
- HTTP + JSON stays easy to call with curl, read in logs and test with respx; the
  gateway and Consul health checks already speak HTTP.
- It would add `grpcio`, `protobuf`, a code-generation step and a second contract to
  keep in sync, for no measurable gain here.

It would become worth it if, for example, the redirect path had to call another
service on every visit (thousands of calls a second), or a service needed to stream
results back.

## 5. Summary

| | Sync | Async (job or event) |
|---|---|---|
| Simpler to build and debug | ✔ | |
| Answer available immediately | ✔ | |
| User latency independent of other services | | ✔ |
| Survives the other side being down | only with fallbacks | ✔ (work waits) |
| Needs idempotency and duplicate handling | for retries | ✔ always |
| Extra infrastructure | none | broker, relay, worker or consumer |

Our rule: **synchronous where someone is waiting for the answer, asynchronous
everywhere else**, with the outbox in between so the two worlds never disagree.
