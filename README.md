# URL Shortener

A URL shortening service (like Bitly): create short links with an optional custom alias,
expiry date and tags, follow them to be redirected, and see click analytics. Users log in
with JWT tokens, and what they may do depends on their tier (Free, Premium or Admin).

Built with **FastAPI** (approved by the instructor instead of Django + DRF),
**async SQLAlchemy 2.0**, **Alembic**, **PostgreSQL**, **Redis** (cache and job queue),
**Celery** (background jobs) and **Gunicorn** (production server).

## Quick start

### With Docker

```bash
docker compose up --build
```

This starts PostgreSQL and Redis, runs the database migrations, then starts the app, a
Celery worker (saves clicks in the background) and Celery beat (the nightly archive).

- API docs (Swagger): <http://localhost:8000/docs>
- Health: <http://localhost:8000/health> (readiness), <http://localhost:8000/health/live> (liveness)

Production mode (Gunicorn with Uvicorn workers, JSON logs):

```bash
POSTGRES_PASSWORD=... JWT_SECRET_KEY=... docker compose -f docker-compose.prod.yml up --build
```

Useful Docker commands:

```bash
docker compose ps                                  # every service and its health
docker compose logs -f app celery-worker           # follow the JSON logs
docker compose restart celery-worker               # after changing a task (no hot reload)
docker compose up -d --build                       # after requirements.txt changed: rebuild ALL
                                                   # images (the code is mounted, the packages are not)
# run the nightly archive now, instead of waiting for 02:00 UTC
docker compose exec celery-worker celery -A app.worker.celery_app:celery_app call urls.archive_expired
# is the worker alive, and which tasks does it know?
docker compose exec celery-worker celery -A app.worker.celery_app:celery_app inspect registered
docker compose exec redis redis-cli -n 0 --scan --pattern 'url:redirect:*'   # cached redirects
docker compose --profile monitoring up -d prometheus   # metrics UI: http://localhost:9090
python -m app.scripts.download_geoip                   # click locations (monthly), then:
docker compose up -d celery-worker
# traces: start Jaeger, then the app and worker with tracing on (UI: http://localhost:16686)
docker compose --profile tracing up -d jaeger
OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318 docker compose up -d app celery-worker
```

### Without Docker for the app

```bash
python -m venv .venv
.venv\Scripts\activate             # macOS/Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env               # then set JWT_SECRET_KEY (see Configuration)

docker compose up -d db redis      # PostgreSQL and Redis
alembic upgrade head               # create the tables
uvicorn app.main:app --reload

# in two more terminals: the worker (saves clicks) and beat (nightly archive)
celery -A app.worker.celery_app:celery_app worker --loglevel=INFO --pool=solo   # --pool=solo on Windows
celery -A app.worker.celery_app:celery_app beat --loglevel=INFO
```

Without a worker the redirects still work; the clicks wait in the Redis queue until a
worker starts.

### Database commands

```bash
alembic upgrade head               # apply all migrations
alembic downgrade -1               # undo the last migration
python -m app.scripts.seed         # fill the database with sample data
```

## Configuration

Settings are read from environment variables (or `.env`); see [.env.example](.env.example).

| Variable | Default | Meaning |
|---|---|---|
| `JWT_SECRET_KEY` | **none (required)** | Signs the tokens. The app refuses to start if it is missing or shorter than 32 characters. Create one: `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `ACCESS_TOKEN_MINUTES` / `REFRESH_TOKEN_DAYS` | `15` / `7` | Token lifetimes |
| `LOGIN_RATE_LIMIT` | `5/minute` | Login attempts per client IP |
| `LOGIN_ACCOUNT_RATE_LIMIT` | `10/hour` | Failed logins per account (email), from any IP |
| `REGISTER_RATE_LIMIT` | `10/hour` | Registrations per client IP |
| `REFRESH_RATE_LIMIT` | `30/minute` | Token refreshes per client IP, and logouts per client IP (each its own counter) |
| `CREATE_URL_RATE_LIMIT` | `30/minute` | New short URLs per user |
| `RATE_LIMIT_STORAGE_URI` | empty | Where rate-limit counters live. Empty = `REDIS_URL` if set, else in memory |
| `REDIS_URL` | empty | Redis **DB 0**: the redirect cache and the rate limits. Empty = no cache |
| `CACHE_TTL_SECONDS` | `900` | Longest time a redirect stays cached (never past the link's expiry) |
| `CELERY_BROKER_URL` | `redis://127.0.0.1:6379/1` | Celery's job queue: Redis **DB 1**. Must differ from the cache's DB |
| `GEOIP_DATABASE_PATH` | Docker: `/app/geoip/dbip-city-lite.mmdb` | City database for click locations; get it with `python -m app.scripts.download_geoip` (free DB-IP City Lite, no account). Missing = "Unknown". See [geoip/README.md](geoip/README.md) |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | empty | Where traces go (OTLP/HTTP), e.g. `http://jaeger:4318`. Empty = tracing off |
| `OTEL_SERVICE_NAME` / `OTEL_TRACES_SAMPLER_RATIO` | `url-shortener` / `1.0` | Name in the tracing UI (`-api`, `-worker`); share of traces kept |
| `METRICS_TOKEN` | empty | When set, `GET /metrics` needs `Authorization: Bearer <token>` |
| `LOG_FORMAT` | `json` | `json`: one JSON object per line; `text`: for reading by eye |
| `WEB_CONCURRENCY` | 2 x CPU cores + 1 | Gunicorn worker processes |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `3` / `2` | Database connections per web worker (kept open / extra when busy) |
| `DB_POOL_TIMEOUT` | `10` | Seconds a request waits for a free connection |
| `DB_MAX_CONNECTIONS` | `100` | PostgreSQL's `max_connections`: Gunicorn refuses to start if the workers could need more |
| `THREAD_POOL_SIZE` | `40` | Threads per web worker for blocking calls (`.delay()`, metrics files). Password hashing has its own pool of 4 |
| `CELERY_CONCURRENCY` | `2` | Celery worker processes (counted in the connection math) |
| `BASE_URL` / `OWN_HOSTS` | `http://localhost:8000` / empty | This shortener's own host names: short links may not point to them |
| `CORS_ALLOWED_ORIGINS` | empty | Web pages allowed to call the API from a browser, e.g. `http://localhost:5173,https://app.example.com`. Empty = none. See the [frontend CORS guide](docs/frontend-cors-guide.md) |
| `PREVIEW_MODE` | `off` (Compose: `async`) | `async`: the URL is answered at once with `preview_status: pending`; an outbox event, RabbitMQ and the preview worker fill the title, description and favicon in ([ADR 0009](docs/adr/0009-async-previews-outbox-rabbitmq.md)). `sync`: creating a URL waits for the Preview Service (at most 3 s). `off`: no previews |
| `RABBITMQ_URL` | empty (Compose: `amqp://…@rabbitmq:5672/`) | RabbitMQ for `async`; used by the outbox relay and the preview worker, never by the app |
| `OUTBOX_POLL_SECONDS` / `OUTBOX_BATCH_SIZE` | `1.0` / `100` | The relay looks at an empty outbox every second; it sends up to 100 events per transaction |
| `PREVIEW_WORKER_TIMEOUT_SECONDS` | `15.0` | The worker's time per preview (nobody waits, so more than the user-facing 3 s) |
| `PREVIEW_WORKER_PREFETCH` | `10` | Messages one worker handles at once |
| `PREVIEW_JOB_MAX_ATTEMPTS` / `PREVIEW_JOB_RETRY_SECONDS` | `5` / `10.0` | Preview Service down: retry every 10 s, 5 tries in all; then `failed` + dead-letter queue |
| `ANALYTICS_EVENTS` | `false` (Compose: `true`) | Each saved click also writes a `click.recorded` event; Kafka carries it to the analytics read model ([ADR 0010](docs/adr/0010-kafka-cqrs-analytics-read-model.md)) |
| `KAFKA_BOOTSTRAP_SERVERS` / `KAFKA_CLICKS_TOPIC` | empty (Compose: `kafka:9092`) / `url.clicks` | Kafka brokers and the click topic; required when `ANALYTICS_EVENTS=true` |
| `PREVIEW_DISCOVERY` | `static` (Compose: `consul`) | `static`: use `PREVIEW_SERVICE_URL`. `consul`: ask Consul for healthy instances and pick one at random. See [ADR 0006](docs/adr/0006-service-discovery-with-consul.md) |
| `PREVIEW_SERVICE_URL` | empty (Compose: `http://preview:8001`) | Where the Preview Service listens; required for `static`, the fallback for `consul` (used while Consul cannot be reached) |
| `CONSUL_URL` | empty (Compose: `http://consul:8500`) | Consul's HTTP API; required for `PREVIEW_DISCOVERY=consul` |
| `CONSUL_TOKEN` | empty | Consul ACL token (production) |
| `PREVIEW_CONSUL_SERVICE` | `preview` | The name the Preview Service registers under |
| `PREVIEW_DISCOVERY_CACHE_SECONDS` | `10` | How long a list of healthy instances is reused before Consul is asked again |
| `PREVIEW_TIMEOUT_SECONDS` | `3.0` | The longest a user waits for a preview (all attempts and waits together); after that the URL is created with `preview_status: failed` |
| `PREVIEW_RETRY_ATTEMPTS` | `3` | Tries in total (1–5; 1 = no retry). Only temporary failures are retried: 502/503/504, refused or dropped connection. See [ADR 0004](docs/adr/0004-retry-preview-calls-with-tenacity.md) |
| `PREVIEW_RETRY_BASE_SECONDS` | `0.1` | Ceiling of the first wait; it doubles each retry. The real wait is random between 0 and the ceiling (jitter) |
| `PREVIEW_RETRY_MAX_SECONDS` | `1.0` | No wait is ever longer than this. Must be at least `PREVIEW_RETRY_BASE_SECONDS` |
| `PREVIEW_BREAKER_FAILURES` | `5` | Failures in a row that trip a circuit breaker (one for the Preview Service, one per website). See [ADR 0005](docs/adr/0005-circuit-breakers-in-redis.md) |
| `PREVIEW_BREAKER_WINDOW_SECONDS` | `60` | Failures older than this are forgotten |
| `PREVIEW_BREAKER_OPEN_SECONDS` | `30` | How long a tripped breaker skips previews (`preview_status: skipped`, instant) before one trial call |
| `CORS_ALLOW_CREDENTIALS` | `false` | Cookies on cross-site calls (not needed: tokens go in the `Authorization` header). Refused together with `*` |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Behind a reverse proxy: the proxy's IP, so the real client IP is used |

`docker compose up` sets a development-only `JWT_SECRET_KEY`; `docker-compose.prod.yml`
refuses to start without your own.

## Architecture

### Services (Docker Compose)

```mermaid
flowchart LR
    client(["Client<br/>browser, curl, Swagger UI"])

    subgraph compose["docker compose"]
        gateway["gateway (Module 9)<br/>the one public entry<br/>dev 8080, production 8000"]
        app["app (API)<br/>FastAPI on port 8000<br/>Gunicorn + Uvicorn workers in production"]
        cache[("Redis DB 0<br/>redirect cache<br/>+ rate-limit counters")]
        broker[("Redis DB 1<br/>Celery broker<br/>(job queue)")]
        worker["celery-worker<br/>saves clicks,<br/>archives expired URLs"]
        beat["celery-beat<br/>the clock: 02:00 UTC"]
        db[("PostgreSQL 17")]
        migrate["migrate<br/>alembic upgrade head<br/>once, then exits"]
        replica[("db-replica<br/>read-only, optional")]
        prometheus["prometheus<br/>(profile monitoring)"]
        jaeger["jaeger<br/>(profile tracing)"]
        preview["preview (Module 9)<br/>FastAPI on port 8001<br/>reads title, description, favicon"]
        consul["consul (Module 9)<br/>service discovery<br/>UI on 8500 (dev only)"]
        relay["outbox-relay (Module 9)<br/>outbox table → RabbitMQ<br/>every 1 s, SKIP LOCKED"]
        rabbit[("rabbitmq (Module 9)<br/>preview.requests<br/>+ retry + dead queues")]
        pworker["preview-worker (Module 9)<br/>fills previews in"]
        krelay["kafka-relay (Module 9)<br/>click events → Kafka"]
        kafka[("kafka (Module 9)<br/>topic url.clicks<br/>KRaft, keyed by URL")]
        aconsumer["analytics-consumer (Module 9)<br/>builds the read model"]
    end
    web(["Public websites"])

    client -->|HTTP| gateway
    gateway -->|"everything except /metrics<br/>and /api/v1/preview"| app
    client -.->|"dev only: port 8000 directly"| app
    app -->|"async: URL + event<br/>in ONE transaction"| db
    relay -->|"read + delete events"| db
    relay -->|"publish (confirmed)"| rabbit
    rabbit -->|"preview.requested"| pworker
    pworker -->|"POST /api/v1/preview<br/>retries, breakers, Consul"| preview
    pworker -->|"UPDATE ... WHERE pending"| db
    app -.->|"sync mode only: POST /api/v1/preview, 3 s"| preview
    worker -->|"click + click.recorded event<br/>in ONE transaction"| db
    krelay -->|"click.* events"| db
    krelay -->|"publish (acks=all)"| kafka
    kafka -->|"group analytics-read-model"| aconsumer
    aconsumer -->|"url_click_totals,<br/>url_daily_clicks"| db
    preview -->|"registers itself,<br/>Consul checks /health"| consul
    pworker -->|"healthy preview instances?<br/>(cached 10 s)"| consul
    client -.->|"try it: 127.0.0.1:8001/docs (dev only)"| preview
    preview -->|"GET page (SSRF-checked)"| web
    app -->|step 1: look up short code| cache
    app -->|step 2, on a miss: SELECT| db
    app -->|step 3: track_click_task.delay| broker
    broker -->|jobs| worker
    beat -->|nightly archive job| broker
    beat -.->|schedules jobs for, via the queue| worker
    worker -->|INSERT click, click_count + 1,<br/>bulk UPDATE archive| db
    worker -->|delete archived keys| cache
    migrate -->|tables| db
    app -.->|read-only queries, when enabled| replica
    db -.->|streaming replication| replica
    prometheus -.->|scrapes GET /metrics| app
    app -.->|spans over OTLP| jaeger
    worker -.->|spans over OTLP| jaeger
```

- **gateway** ([gateway/](gateway/), ADR 0007) is the one public entry: in production only it has
  a public port (8000), and it passes every request on to the app. It gives each request its
  `X-Request-ID`, replaces any `X-Forwarded-For` the client sent with the real address, refuses
  bodies over 64 KiB, and never lets `/metrics` or `/api/v1/preview` out to the internet.
  In dev: http://localhost:8080 (the app is still on 8000 for debugging).
- **migrate** runs the database migrations first; the app and the worker start only after it succeeded.
- **preview** ([preview_service/](preview_service/)) is a separate FastAPI app: `POST /api/v1/preview`
  with `{"url": "..."}` returns the page's title, description and favicon. It owns no data and
  has no secrets. Every address is checked against SSRF (only public IPs, re-checked after each
  redirect, connection pinned to the checked IP), with a 1 MiB / 10 s limit per page.
  See [ADR 0001](docs/adr/0001-monolith-vs-microservices.md) and [ADR 0003](docs/adr/0003-preview-service-layout-and-shared-code.md).
  The app calls it right after a new URL is saved (`PREVIEW_MODE=sync`) and stores the result with
  `preview_status` (`ok` / `failed`). A slow or stopped Preview Service never fails the request:
  the URL is created anyway (`201`, `preview_status: failed`). The app does not wait for it at
  startup either (no `depends_on`). Short hiccups are retried (ADR 0004); while it keeps failing,
  a circuit breaker skips it at once (`preview_status: skipped`, ADR 0005).
- **Async previews** (`PREVIEW_MODE=async`, the Compose default, ADR 0009): creating a URL saves
  the URL **and** a `preview.requested` event in one transaction (the outbox) and answers at once
  with `preview_status: pending`. **outbox-relay** publishes the events to **rabbitmq** and deletes
  them; **preview-worker** asks the Preview Service and stores `ok` or `failed`. A Preview Service
  outage only delays previews: the message waits in a retry queue (10 s, 5 tries), then lands in
  `preview.requests.dead`. RabbitMQ UI (dev): http://localhost:15672 (guest / guest).
- **Click events + CQRS read model** (`ANALYTICS_EVENTS=true`, ADR 0010): the Celery worker saves a
  click **and** a `click.recorded` event in one transaction. **kafka-relay** publishes `click.*`
  events to the Kafka topic `url.clicks` (keyed by URL, so one URL's clicks stay in order);
  **analytics-consumer** (group `analytics-read-model`) counts each event once into
  `url_click_totals` and `url_daily_clicks`. `GET /api/v1/analytics/{code}/daily/` reads only
  those tables: fast at any size, a moment behind the clicks (eventual consistency).
- **Sync vs async:** which interaction uses HTTP, RabbitMQ or Kafka, and why, with the numbers
  we measured: [docs/sync-vs-async.md](docs/sync-vs-async.md).
- **URL history (event sourcing, ADR 0011):** every change to a URL (created, updated, archived by
  the nightly job, deleted) is appended to `url_events` in the same transaction, numbered per URL;
  a trigger makes the table append-only. `python -m app.scripts.rebuild_urls` replays each URL's
  events and reports rows that disagree (`--apply` repairs them, `--backfill` gives URLs made
  before this a first `url.imported` event).
- **consul** is the phone book of services (ADR 0006). Each Preview Service instance registers
  itself with a `/health` check; the app asks for the healthy ones and picks one at random.
  Try two instances: `docker compose up -d --scale preview=2`, then open http://localhost:8500.
- **Observability (optional):** Prometheus scrapes `/metrics`; the app and the worker send
  trace spans to Jaeger when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. Logs are JSON on stdout.
- **One Redis server, two DB numbers:** DB 0 caches redirects and holds the rate-limit
  counters; DB 1 is Celery's job queue. Clearing the cache can never delete queued jobs.
  In production Redis evicts only keys with a TTL (`volatile-lru`), so jobs are never evicted.
- **celery-worker** takes jobs from the queue: it saves each click and runs the nightly archive.
- **celery-beat** is the clock: at 02:00 UTC it puts the archive job on the queue. Run exactly one.
- **Redis down:** redirects still work (read from the database), rate limits count in
  memory, and clicks are lost (logged). `/health/ready` answers 503.
- **db-replica** is optional: when enabled, read-only endpoints use it.

### Inside the app (layers)

| Layer | Folder | Job |
|---|---|---|
| Routes | `app/api/routes` | Receive the request, validate it, return the response |
| Auth and permissions | `app/api/auth.py`, `app/api/permissions.py` | Who is calling (Bearer token) and which tier they need |
| Schemas | `app/schemas` | The JSON coming in and going out (Pydantic) |
| Services | `app/services` | Business rules, ownership checks and the database transaction |
| Repositories | `app/repositories` | Every SQL query |
| Models | `app/models` | The database tables (SQLAlchemy) |
| Cache | `app/cache` | Redis cache-aside for redirects |
| Worker | `app/worker` | Celery app, tasks (sync SQLAlchemy with psycopg), the click tracker |

### What happens when someone opens a short link

```mermaid
sequenceDiagram
    autonumber
    actor visitor as Visitor
    participant app as FastAPI app
    participant cache as Redis DB 0 (cache)
    participant db as PostgreSQL
    participant broker as Redis DB 1 (queue)
    participant worker as Celery worker

    visitor->>app: GET /{short_code}/ (no login needed)
    app->>cache: GET url:redirect:{short_code}
    alt cache hit (and not expired)
        cache-->>app: url_id, original URL, expires_at
    else cache miss, or Redis down
        app->>db: SELECT the URL by short code
        Note over app: unknown: 404 / deleted, expired, switched off: 410
        app->>cache: SET url:redirect:{code} (TTL 15 min, never past the expiry)
    end
    app-->>visitor: 302 redirect to the original URL
    Note over app: after the response (background task)
    app->>broker: track_click_task.delay(url_id, ip, user agent, referrer, time)
    broker->>worker: the job
    worker->>db: one transaction: INSERT click + click_count = click_count + 1
```

The redirect itself never writes to the database: a cache hit needs no database at all,
and the click is saved a moment later by the worker (write-behind). **302, not 301:** a
browser remembers a 301 forever and stops asking us, so later clicks would never be counted.

## Data model

```mermaid
erDiagram
    USERS ||--o{ URLS : "owns"
    USERS ||--o{ REFRESH_TOKENS : "has"
    URLS ||--o{ CLICKS : "receives"
    URLS ||--o{ URL_TAGS : "is tagged by"
    TAGS ||--o{ URL_TAGS : "is used by"

    USERS {
        int id PK
        string email UK "stored lower-case"
        string username UK
        string hashed_password "Argon2id"
        boolean is_active "false = cannot log in"
        enum tier "free, premium or admin"
        timestamp last_login "nullable"
        timestamp tokens_valid_after "nullable: tokens issued before are refused"
        timestamp created_at
        timestamp updated_at
    }

    REFRESH_TOKENS {
        string jti PK "the token's id, never the token"
        int user_id FK "users.id, cascade"
        timestamp expires_at
        timestamp used_at "nullable: each token works once"
    }

    URLS {
        int id PK
        int owner_id FK "users.id, cascade"
        string original_url
        string short_code UK "max 10 characters"
        string custom_alias UK "nullable"
        boolean is_active
        timestamp expires_at "nullable"
        timestamp deleted_at "nullable: soft delete"
        int click_count
    }

    CLICKS {
        bigint id PK
        int url_id FK "urls.id, cascade"
        timestamp clicked_at
        inet ip_address "nullable"
        string referrer "nullable"
        string country "nullable"
    }

    TAGS {
        int id PK
        string name UK "case-insensitive"
    }

    URL_TAGS {
        int url_id PK, FK
        int tag_id PK, FK
    }
```

- **`is_premium` is not a column.** `tier` is the single source of truth, and `is_premium` is
  a read-only property (`tier` is Premium or Admin), so the two can never disagree. A
  migration removed the old column; its downgrade rebuilds it from `tier`.
- **Deleting a URL is a soft delete:** `deleted_at` is set, so the short code is never reused
  and its click history is kept. A deleted URL answers `404` in the API and `410` on redirect.
- A URL is **active** (live) when it is switched on, not deleted and not expired.

## API endpoints

| Method | Endpoint | What it does | Who may call it |
|---|---|---|---|
| `POST` | `/api/v1/auth/register/` | Create an account | Anyone (10/hour per IP) |
| `POST` | `/api/v1/auth/login/` | Log in, get an access + refresh token | Anyone (5/minute per IP) |
| `POST` | `/api/v1/auth/refresh/` | Swap a refresh token for a new pair | Anyone with a refresh token (30/minute per IP) |
| `POST` | `/api/v1/auth/logout/` | End this device's session (its refresh token in the body; its access token, if sent, is revoked at once) | Anyone with a refresh token (30/minute per IP) |
| `POST` | `/api/v1/auth/logout-all/` | End every session of the account at once | Logged in |
| `GET` | `/api/v1/auth/me/` | The logged-in user | Logged in |
| `POST` | `/api/v1/urls/` | Create a short URL. Optional `Idempotency-Key` header: the same request sent again with the same key returns the same URL (`Idempotent-Replayed: true`), never a second one; kept 24 h ([ADR 0008](docs/adr/0008-idempotency-keys.md)) | Logged in (30/minute per user) |
| `GET` | `/api/v1/urls/` | List your URLs (pages, filters, sort) | Logged in: only your own |
| `GET` | `/api/v1/urls/{short_code}/` | URL details | Owner or Admin |
| `PUT` | `/api/v1/urls/{short_code}/` | Update a URL | Owner or Admin |
| `DELETE` | `/api/v1/urls/{short_code}/` | Soft-delete a URL | Owner or Admin |
| `GET` | `/api/v1/urls/{short_code}/history/` | Every change to the URL (event sourcing), the state replayed from them, and whether it matches the stored URL ([ADR 0011](docs/adr/0011-event-sourcing-url-history.md)) | Owner or Admin |
| `GET` | `/api/v1/analytics/{short_code}/` | Click analytics | Premium or Admin; own URLs (Admin: any) |
| `GET` | `/api/v1/analytics/{short_code}/daily/` | Clicks per day from the CQRS read model (fast, may be a moment behind) | Premium or Admin; own URLs (Admin: any) |
| `GET` | `/{short_code}/` | Redirect (302) | Anyone |
| `GET` | `/health` | Readiness: PostgreSQL (`SELECT 1`) and Redis (`PING`); `200` or `503` | Anyone |
| `GET` | `/health/ready` | Same check as `/health` (for load balancers) | Anyone |
| `GET` | `/metrics` | Prometheus metrics (not in Swagger); see below | Prometheus (`METRICS_TOKEN` if set) |
| `GET` | `/health/startup` | Startup: PostgreSQL answers and its schema is at the newest migration (`current` / `outdated` / `missing` / `down`; Kubernetes `startupProbe`) | Anyone |
| `GET` | `/health/live` | Liveness: the process answers; checks nothing else (Docker `HEALTHCHECK`) | Anyone |

`GET /health` answers `200` like this, or `503` with `"status": "unhealthy"` and the failing
part `"down"` (`"disabled"` = not configured, which is fine):

```json
{"status": "healthy", "database": "ok", "replica": "disabled", "cache": "ok"}
```

Every error has the same shape:

```json
{"error": {"code": "url_not_found", "message": "Short URL 'abc1234' was not found.", "details": {"short_code": "abc1234"}}}
```

| Status | When |
|---|---|
| `401` | No token, or a bad, expired, revoked or wrong-type token (`WWW-Authenticate: Bearer`) |
| `403` | Someone else's URL, a Premium feature on Free, or the Free limit of 10 active URLs |
| `404` / `410` | Unknown or deleted URL / a short link that expired or was deleted |
| `409` | A custom alias or chosen username that is already taken |
| `413` / `422` | Body over 64 KB / invalid input |
| `429` | Too many attempts (`Retry-After` says when to try again) |

### Metrics (Prometheus)

| Metric | Type | Labels | Answers |
|---|---|---|---|
| `http_requests_total` | counter | `method`, `route`, `status` | Requests per second, error rate per endpoint |
| `http_request_duration_seconds` | histogram | `method`, `route` | p50 / p95 / p99 latency per endpoint |
| `http_requests_in_progress` | gauge | `method` | How busy the workers are right now |
| `redirect_cache_lookups_total` | counter | `result` = hit / miss / error | Cache hit ratio; Redis errors |
| `click_events_total` | counter | `outcome` = queued / lost | Lost clicks (alert when > 0) |
| `celery_tasks_total` | counter | `task`, `outcome` = success / retry / failure | Worker health; a rising retry rate = the database struggles |
| `celery_task_duration_seconds` | histogram | `task` | How long clicks and the archive take in the worker |
| `clicks_saved_total` | counter | `outcome` = saved / dropped | Clicks really written (vs queued above) |
| `urls_archived_total` | counter | - | What the nightly archive switched off |

The last four come from the **Celery worker**, on its own port (`WORKER_METRICS_PORT`, 9808),
also in multiprocess mode: the pool's child processes run the tasks, its main process
serves the sum. The folder (`PROMETHEUS_MULTIPROC_DIR`) is created by the container command
BEFORE Python starts, because prometheus_client writes its files as soon as a metric exists.

`route` is the route **template** (`/{short_code}`), never the real path, and unknown paths
are `unmatched`: one series per route instead of one per short code. Under Gunicorn every
worker writes to `PROMETHEUS_MULTIPROC_DIR` and `/metrics` adds them up (seen live: 3
workers counted 4 + 16 + 12; one scrape showed 32).

### Traces (OpenTelemetry)

With `OTEL_EXPORTER_OTLP_ENDPOINT` set, every request becomes a trace that follows it
through the API, PostgreSQL, Redis, the Celery queue and the worker (the task message
carries the W3C `traceparent`). Every JSON log line written inside a span has its
`trace_id` and `span_id`, so a log line leads to its trace and back. One real redirect,
as Jaeger showed it:

```text
+0.0 ms    77.6 ms  api     GET /{short_code}
+22.8 ms    7.8 ms  api       GET                (Redis: cache miss)
+62.8 ms   10.5 ms  api       SELECT             (PostgreSQL)
+75.8 ms    0.8 ms  api       SET                (Redis: cache filled)  -> 302 sent
+203.6 ms  28.0 ms  api     apply_async/clicks.track_click   (after the response)
+236.4 ms 335.2 ms  worker  run/clicks.track_click
+543.5 ms  14.2 ms  worker    INSERT             (the click)
+563.4 ms   2.2 ms  worker    UPDATE             (click_count + 1)
```

`/health*` and `/metrics` are not traced; SQL spans hold placeholders, never values.

### Profiling and load testing

```bash
# latency p50/p95/p99 (cache hit vs miss), CPU (cProfile) and memory (tracemalloc)
python -m app.scripts.profile_redirects --requests 300 --report docs/learning/module-8-profile.md
# load test with Locust (from its Docker image): 50 users for 30 s
SHORT_CODES=abc1234,xyz9876 docker compose --profile loadtest run --rm locust
```

Latest results in [docs/learning/module-8-profile.md](docs/learning/module-8-profile.md):
a cache hit takes 5.2 ms (p50) vs 14.0 ms for a miss; no memory leak; under load (3
Gunicorn workers) 131 requests/s, p95 190 ms, 0 errors. The load test led to two fixes:
rarer worker recycling (`max_requests` 10,000: recycling caused connection resets and the
slow tail) and Gunicorn's unused control socket switched off.

## Kubernetes

Manifests in [deploy/k8s/](deploy/k8s): the API (Deployment, Service, PodDisruptionBudget),
the Celery worker, Celery beat, the migration Job and a ConfigMap. PostgreSQL and Redis
are managed services, not part of them.

```bash
docker build -t url-shortener:0.1.0 .          # then push it to your registry
kubectl create secret generic url-shortener-secrets   --from-literal=DATABASE_URL='postgresql+asyncpg://...'   --from-literal=JWT_SECRET_KEY='...' --from-literal=METRICS_TOKEN='...'
kubectl apply -k deploy/k8s                      # everything except the Secret
```

| Probe | Path / check | If it fails |
|---|---|---|
| `startupProbe` | `/health/startup`: database reachable, schema at the newest migration (up to 150 s) | Keeps waiting; liveness and readiness do not start yet |
| `livenessProbe` | `/health/live`: the process answers (nothing else) | Pod restarted |
| `readinessProbe` | `/health/ready`: PostgreSQL + Redis | No traffic until it passes; no restart |
| worker liveness | `celery inspect ping` through the broker | Pod restarted |
| beat liveness | its process is alive | Pod restarted |

Also: rolling updates never drop below the wanted API pods (`maxUnavailable: 0`); beat is
exactly one pod with `Recreate` (two beats would send every job twice); a 5 s `preStop` pause
and a 45 s grace period let Gunicorn finish requests; `WEB_CONCURRENCY` is set explicitly
(in a container `os.cpu_count()` sees the node's cores); every container runs as user 999
with a read-only root filesystem, no privilege escalation and no capabilities. Checked by
`tests/test_kubernetes.py` (probes called for real, the connection math) and by kubeconform
in CI. The image was also run like this (read-only root, user 999): all probes 200.

### Try it on a local cluster (kind)

[kind](https://kind.sigs.k8s.io) runs a real Kubernetes cluster as Docker containers;
`deploy/kind/infra.yaml` adds a test PostgreSQL (with a volume) and Redis.

```bash
kind create cluster --name m8
docker build -t url-shortener:0.1.0 . && kind load docker-image url-shortener:0.1.0 --name m8
kubectl apply -f deploy/kind/infra.yaml
kubectl create secret generic url-shortener-secrets   --from-literal=DATABASE_URL='postgresql+asyncpg://postgres:kind-test-only@db:5432/url_shortener'   --from-literal=JWT_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"   --from-literal=METRICS_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
kubectl apply -k deploy/k8s
kubectl port-forward service/url-shortener-api 8080:80     # http://localhost:8080/docs
kind delete cluster --name m8                               # when done
```

Tested this way (Kubernetes v1.37, 2026-11-27):

| Test | Result |
|---|---|
| Deploy (migration Job + API, worker, beat) | All running, 0 restarts; the startup probe held the API pods back until the migration finished; the worker's init container downloaded the GeoIP data |
| User journey through the Service | Register, login, create, 4 redirects -> `click_count` 4; `/metrics` 401 without the token |
| Database stopped, then started | API pods not ready within 7 s, the Service sent no traffic, **0 restarts**; ready again 9 s after; data kept |
| One API pod frozen (hung process) | Liveness failed, killed and restarted after 35 s, ready after 42 s; the other pod served meanwhile |
| Rolling update under continuous traffic | **945 requests, 0 failed** |
| Beat restarted | Never more than one beat pod (96 samples) |
| Nightly archive run in the cluster | "Archived 1 expired URLs", the link then answers 410 `url_expired` |

The cluster tests found three things that are now fixed: the liveness grace period
(a hung pod waited 46 s to be killed, now 10 s), the startup check reporting an empty
database as "down" (now "missing"), and the test database losing its data (now a volume).

## Authentication

```bash
# 1. Register (email + password of 8-128 characters). Every account starts on Free.
curl -X POST http://localhost:8000/api/v1/auth/register/ \
  -H "Content-Type: application/json" \
  -d '{"email": "aline@example.com", "password": "a-long-passphrase"}'

# 2. Log in: an OAuth2 password FORM, with the email in "username"
curl -X POST http://localhost:8000/api/v1/auth/login/ \
  -d "username=aline@example.com" -d "password=a-long-passphrase"
# -> {"access_token": "eyJ...", "refresh_token": "eyJ...", "token_type": "bearer"}

# 3. Send the access token with every request
curl http://localhost:8000/api/v1/urls/ -H "Authorization: Bearer <access_token>"

# 4. After 15 minutes (401): get a new pair with the refresh token
curl -X POST http://localhost:8000/api/v1/auth/refresh/ \
  -H "Content-Type: application/json" -d '{"refresh_token": "<refresh_token>"}'

# 5. Log out this device (the access token is optional: if sent, it dies at once),
#    or every device at once
curl -X POST http://localhost:8000/api/v1/auth/logout/ \
  -H "Authorization: Bearer <access_token>" \
  -H "Content-Type: application/json" -d '{"refresh_token": "<refresh_token>"}'
curl -X POST http://localhost:8000/api/v1/auth/logout-all/ -H "Authorization: Bearer <access_token>"
```

**Logging out:** `/logout/` marks that refresh token as used (`204`, also when called
again), so a copy that comes back later is caught as a reuse. If the device also sends its
access token (`Authorization: Bearer ...`), that token's id (`jti`) goes on a **denylist**
(the `revoked_access_tokens` table) and is refused at once, not up to 15 minutes later. A row
is kept only until its token would expire anyway, so the table stays tiny. The denylist is
in PostgreSQL, not Redis: production Redis may evict keys with a TTL (`volatile-lru`), which
would bring a logged-out token back to life, and the check is part of the user lookup every
request already makes (no extra query). `/logout-all/`
revokes every refresh token and sets `users.tokens_valid_after`, so every access token stops
working at once, this one too.

**In Swagger (`/docs`):** register, then click **Authorize**, type your **email in the
`username` field** and your password (leave `client_id` and `client_secret` empty). Every
request then sends the token.

| | Access token | Refresh token |
|---|---|---|
| Used for | every request (`Authorization: Bearer ...`) | only `POST /auth/refresh/` and `/auth/logout/` |
| Lives | 15 minutes | 7 days, and works **once** |
| Contains | only `sub` (user id), `type`, `iat`, `exp`, `jti` | the same five claims |

## Authorization

Two questions are checked, in this order:

1. **Who are you?** The Bearer token (`app/api/auth.py`). Missing or bad: `401`.
2. **May you do this?** Not allowed: `403`.
   - **By tier**, as FastAPI dependencies (`require_tier`, `require_premium` in
     `app/api/permissions.py`).
   - **By ownership**, where the URL is loaded (`app/services/urls.py`): unknown or deleted
     `404`, someone else's `403`; an Admin may read, change and delete any URL.

| | Free | Premium | Admin |
|---|---|---|---|
| Active URLs | at most **10** | unlimited | unlimited |
| Custom alias | no (`403`) | yes | yes |
| Analytics | no (`403`) | own URLs | every URL |
| Other people's URLs | no | no | read, change, delete |

- The tier is read **from the database on every request**, never from the token, so a
  promotion or a downgrade counts at once. Tiers are changed only in the database: there is
  no public endpoint for it.
- The 10-URL limit belongs to the account: switching an old URL back on, or giving an expired
  one a new date, is refused too. It is checked under a row lock (`SELECT ... FOR UPDATE` on
  the owner's row, in the same transaction as the insert), so two requests at the same moment
  can never both add the 10th URL. A downgraded user keeps their URLs but cannot add more.
- `owner_id`, `click_count` and `short_code` can never be sent (`422`).

## Security

### The authentication flow

```mermaid
sequenceDiagram
    autonumber
    actor client as Client
    participant limit as Rate limits
    participant auth as Auth service
    participant guard as get_current_user<br/>+ tier check
    participant svc as URL service
    participant db as PostgreSQL

    Note over client,db: Log in
    client->>limit: POST /auth/login/ (email in "username", password)
    alt 6th try in a minute from this IP, or 11th failure in an hour for this email
        limit-->>client: 429 + Retry-After
    else allowed
        limit->>auth: check email + password
        auth->>db: read the user
        Note right of auth: Argon2id check (a dummy hash<br/>for unknown emails: same time)
        alt wrong email or password, or switched off
            auth-->>client: 401, the same answer every time (logged)
        else right
            auth-->>client: access token (15 min) + refresh token (7 days)
        end
    end

    Note over client,db: Any protected request
    client->>guard: Authorization: Bearer access token
    alt missing, forged, expired or a refresh token
        guard-->>client: 401
    else valid HS256 signature and type "access"
        guard->>db: load the user (tier, is_active, tokens_valid_after)
        alt switched off, deleted, or token revoked
            guard-->>client: 401
        else tier too low (e.g. analytics on Free)
            guard-->>client: 403 (logged)
        else
            guard->>svc: user id + Admin flag
            svc->>db: load the URL (locking the owner's row when needed)
            alt no such URL
                svc-->>client: 404
            else someone else's, or the Free limit
                svc-->>client: 403 (logged)
            else
                svc-->>client: 200 / 201 / 204
            end
        end
    end
```

### What protects the accounts

- **Passwords** are stored only as **Argon2id** hashes (pwdlib). An unknown email still runs
  one check against a dummy hash, so the response time does not show which emails exist.
- **Tokens** (PyJWT) are always decoded with `algorithms=["HS256"]` (`alg: none` is refused),
  and the `type` claim is checked: an access token is refused at `/refresh/`, a refresh token
  everywhere else.
- **Refresh tokens work once.** Their id (`jti`) is stored; using one marks it used in one
  atomic `UPDATE`. If a used one comes back, someone kept a copy, so **every token of that
  account is revoked at once** (`users.tokens_valid_after`), access tokens included.
- **No hint about which emails exist:** every failed login gets the same `401`, and register
  answers the same `202` for a new and a taken email (with the same slow hash).
- **Rate limits** stop password guessing and abuse: login per IP and per account, register
  per IP, URL creation per user. They count in Redis, shared by all workers; if Redis is
  down they count in memory and never cause an error. The client IP is never read from
  `X-Forwarded-For` (anyone can fake it).
- **Input validation:** `original_url` must be `http` or `https`, at most 2048 characters,
  with no `user:password@` and never one of our own hosts (the link would loop).
  `custom_alias` is 3-10 characters of `A-Z a-z 0-9 _ -` and may not be a reserved name
  (`api`, `docs`, `redoc`, `openapi.json`, `admin`, `health`, `static`). Unknown fields are
  refused, bodies over 64 KB get `413`.
- **Logging:** failed logins (masked email + IP), every `403` (code, path, user id) and
  rate-limit hits go to the `app.security` log. Passwords, tokens and the `Authorization`
  header are never logged, and client text is cleaned so nobody can fake a log line.
- **Clean errors:** a crash answers a plain `500` with a request id; the stack trace stays in
  the server log. Every response has `X-Content-Type-Options: nosniff` and
  `X-Frame-Options: DENY`.
- **Dependencies:** every package is pinned; CI checks them for known vulnerabilities
  (`pip-audit`) on every push and every Monday.

## Decisions and differences from the brief

| Topic | Decision | Why |
|---|---|---|
| Framework | FastAPI instead of Django + DRF | Approved by the instructor; every Django requirement has a FastAPI equivalent |
| `is_premium` | A read-only property of `tier`, not a column | One source of truth: the two can never disagree |
| Delete | Soft delete with `deleted_at` (not `is_active=False`) | `is_active` stays the owner's on/off switch; deleted codes are never reused |
| Someone else's URL | `403`; unknown code `404` | As in the brief; short codes are public anyway (the redirect is public) |
| Register answer | **`202` with one message for every email** | **Replaces brief tests #1 and #4** (`201` with `id`/`email`/`tier`, `409` for a taken email): both would tell an attacker which emails exist. `GET /auth/me/` shows the account after login |
| Rate-limit storage | **Redis** (in memory when no Redis is configured) | Goes beyond the brief (in memory, Redis in Module 8): with several workers, in-memory counts are per worker, so "5 per minute" would really be 5 x workers |
| Extra limits | Per-account failed logins, register per IP, URL creation per user | Stop botnets, account spam and mass creation of spam links |
| Token revocation | Refresh tokens work once; reuse revokes every token of the account | A stolen token stops working at once instead of after 7 days |
| Logout | **Added back for tokens:** `/logout/` (one device, refresh token in the body, its access token denylisted at once) and `/logout-all/` (every device) | The Module 6 cookie logout was removed with the cookies. The access token is optional (RFC 7009), so logout still works after the access token expired |
| Username | Optional at register, made from the email | The brief's model has no username; the existing table requires one |
| Tier values | Lower-case `free`, `premium`, `admin` | Kept from the existing database type |

## Module 8 design decisions

The Module 8 brief is written for Django; each part has a FastAPI equivalent:
`django-redis` -> `redis.asyncio` client created in the app lifespan; Celery + Redis broker
(same); Gunicorn WSGI -> Gunicorn with `uvicorn_worker.UvicornWorker` (ASGI); JSON logging
with `logging.config.dictConfig`.

### Learning objectives: where each one is met

| Objective | Where |
|---|---|
| Async/await for concurrent I/O | The whole app is async (asyncpg, `redis.asyncio`); `/health` runs its checks concurrently with `asyncio.gather`; blocking calls (`.delay()`) run in threads; clicks are written behind the response (Celery) |
| Profile CPU, memory and latency | `app/scripts/profile_redirects.py` (percentiles, `cProfile`, `tracemalloc`); Locust in `loadtest/`; results and what they changed: [docs/learning/module-8-profile.md](docs/learning/module-8-profile.md) |
| Tune Gunicorn / Uvicorn workers and threads | `gunicorn.conf.py` (`WEB_CONCURRENCY`, connection budget, `max_requests` chosen from the load test, no `threads` for Uvicorn workers); `THREAD_POOL_SIZE` for AnyIO's pool; the password pool of 4 |
| Observability: Prometheus, OpenTelemetry, structured logs | `/metrics` (multiprocess), traces API -> queue -> worker with `trace_id` in the JSON logs, `request_id` on every line |
| Kubernetes liveness, readiness, startup probes | `/health/live`, `/health/ready`, `/health/startup` (schema at the newest migration); [deploy/k8s/](deploy/k8s) |

| Decision | What we gain | What we pay |
|---|---|---|
| **Cache-aside** for redirects, key `url:redirect:{short_code}`, only `url_id`, URL and expiry | A cache hit needs no database; Redis down = slower, never broken | First visit is always a miss; invalidation is our job |
| TTL 15 min, **never past the link's expiry**; expiry checked again on read | An expired link is never served from the cache | Short-lived links are cached for less time |
| Invalidate with a 30 s **tombstone** + `SET NX` (not a plain DELETE) | A slow request cannot write the old target back after a change | For 30 s after a change every visit reads the database |
| **Write-behind clicks**: the redirect queues `track_click_task` after the response | The visitor never waits for the two writes | `click_count` is a moment behind; clicks are lost (and logged) while the broker is down |
| Task gets **only simple values** (ids, strings, the click time as text) | JSON-safe; no stale ORM object from another process | The worker reads the database itself |
| `click_count = click_count + 1` **in SQL** | Two clicks at the same moment both count (no lost update) | — |
| Retries with backoff + jitter, only for DB connection errors and deadlocks | Survives a database restart | A click may be saved up to ~2 min late |
| Worker uses a **sync** SQLAlchemy engine (psycopg), statements shared with the API | Celery's normal style; pooled connections per worker process | The same SQL runs on two drivers |
| Publishing fails fast (no retries, 1 s connect timeout) | A dead broker costs ~1 s in the background, not 6 s | One try per click |
| **Geo-location in the worker** (`maxminddb` + GeoLite2-City, optional) | Analytics per country and city; the redirect never waits for the lookup | Needs a free MaxMind account and a weekly file update; without it, "Unknown" |
| Nightly archive: **one bulk UPDATE ... RETURNING**, then clear cache keys | 1095 rows in 0.5 s (measured); a link the owner extends meanwhile is not archived | All matching rows locked for that moment |
| Archived links still answer `410 url_expired` | The visitor sees the real reason | An owner must send `is_active: true` with a new expiry to revive one |
| Cache DB 0, broker DB 1; production Redis `volatile-lru` | Clearing or evicting the cache never removes jobs | One server: one memory limit for both |
| **Prometheus metrics** with route-template labels, multiprocess mode under Gunicorn | Graphs and alerts (latency p95, lost clicks, cache hit ratio) for the whole server | A folder of metric files per server; `/metrics` must be protected or kept internal |
| **OpenTelemetry traces** (off unless an endpoint is set), API -> queue -> worker in one trace, `trace_id` in the logs | See where the time of ONE request went, across processes | More dependencies; spans are batched in memory and sent in the background; sampling needed under heavy load |
| **JSON logs** (own formatter), request id on every line via ContextVars, secrets redacted | Logs can be filtered by field; one request's lines are linked | Harder to read by eye (`LOG_FORMAT=text`) |
| **Startup probe** = schema at the newest migration | A new pod never serves before the migration job finished | Pods wait for the Job; reading the head once per process |
| **Liveness** (`/health/live`) vs **readiness** (`/health`, `/health/ready`) | A database outage never causes a restart storm | Two probes to configure |
| Redis down -> **not ready (503)** | No traffic while clicks would be lost | A strict load balancer also stops redirects that would work |
| Worker recycling rare (`max_requests` 10,000), measured: no leak; Gunicorn `threads` unused (Uvicorn workers), AnyIO pool `THREAD_POOL_SIZE` | Load test: 0 errors instead of 8 resets, p99 290 ms instead of 710 ms | A real leak would grow longer before a restart |
| Gunicorn workers `2 x CPU + 1` (`WEB_CONCURRENCY`), small pool per worker, **start refused** if `workers x (pool + overflow) + Celery` does not fit in `max_connections` | A wrong setting fails at deploy, never at peak traffic | `DB_MAX_CONNECTIONS` must match the server |

## Credits

IP geolocation by [DB-IP](https://db-ip.com) (IP to City Lite, licensed under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)). Tests use MaxMind's public test
database (MIT / Apache-2.0, see [tests/data/NOTICE.txt](tests/data/NOTICE.txt)).

## Known limits

- **Taken email at register:** the person gets the same "OK" and then cannot log in, with no
  explanation. Real systems email the address's owner; this app sends no email yet.
- **Per-account login limit:** anyone who knows an email can use up its 10 failures, so the
  owner may have to wait up to an hour (logins are slowed, never locked for good).
- **Redis down:** the rate limits count per worker until Redis is back. If the Redis host
  name cannot be resolved, the first request on each worker waits about 3 s (DNS).
- **Behind a reverse proxy**, set `FORWARDED_ALLOW_IPS` to the proxy's address, or every
  client shares the proxy's IP. HTTPS must be provided by the proxy.
- **Switching a user off** stops their tokens at once; their short links keep redirecting.
- **Click counts are a moment behind** the redirect (write-behind); while the broker is down,
  clicks are lost and each loss is logged. A worker crash in the middle of a task loses
  that click (Celery's default early acknowledgement: never counted twice).
- **Redis down slows redirects** by up to ~1 s (the cache's 0.5 s read and write timeouts)
  until it is back. A circuit breaker (skip Redis for a few seconds after a failure) would
  remove that.
- **A URL row removed by hand in the database** (the API only soft-deletes) keeps
  redirecting from the cache until its TTL ends (at most 15 minutes).
- **Running the app outside Docker on Windows:** use `127.0.0.1`, not `localhost`, in
  `REDIS_URL`. `localhost` tries IPv6 first, Docker only listens on IPv4, and every cache
  call then waits for its 0.5 s timeout (the cache looks down).
- **Click locations come from the visitor's IP:** visits from a private network (your own
  machine, `localhost`, Docker) are "Unknown"; cities are approximate (DB-IP Lite), countries
  are reliable. Refresh the data monthly with `python -m app.scripts.download_geoip`.
- **One beat container only:** if it is down at 02:00, that night's archive is skipped; the
  next run catches up (visitors get `410` for expired links either way).

## Tests

```bash
docker compose up -d db            # the tests need PostgreSQL (Redis for a few tests)
pytest                             # run all tests
pytest --cov                       # with a coverage report (CI requires 98%; it is 100%)
```

Celery tasks are tested directly and in eager mode (`task_always_eager`), on a synchronous
psycopg connection like the real worker; the HTTP tests save clicks with the same SQL
statements inside the test transaction. The nightly archive is also raced against an
owner's change on two real database connections.

The suite covers the brief's tests and many attack cases (forged and replayed tokens,
other users' URLs, mass assignment, the Free limit under concurrent requests on real
Postgres connections). `tests/test_security_properties.py` is a property-based test
(Hypothesis): it generates random sequences of actions and checks every answer against the
access rules. For a deeper run: `HYPOTHESIS_PROFILE=thorough pytest tests/test_security_properties.py`.

Code quality (also run by CI on every push):

```bash
ruff check .                       # lint
ruff format --check .              # formatting
mypy                               # type checking
```

## Project structure

```
app/
├── api/            # routes, auth (Bearer token) and permissions (tiers)
├── models/         # database models (User, URL, Click, Tag, RefreshToken)
├── schemas/        # request and response models
├── repositories/   # database queries
├── services/       # business logic, ownership checks, transactions
├── cache/          # Redis redirect cache
├── core/           # settings, security, rate limits, errors, JSON logging, metrics, tracing, sizing
├── db/             # database connection
├── worker/         # Celery app, tasks, beat schedule, click tracker, GeoIP
└── scripts/        # seed data
alembic/            # database migrations
deploy/k8s/         # Kubernetes manifests (kubectl apply -k deploy/k8s)
deploy/kind/        # test-only PostgreSQL + Redis for a local kind cluster
docs/learning/      # Module 8 notes, tradeoffs, profiling and load test results
loadtest/           # Locust load test (runs in Locust's Docker image)
gunicorn.conf.py    # production server: workers, timeouts, connection budget
tests/
```
