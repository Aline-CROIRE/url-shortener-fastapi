# Module 9: Microservices Essentials (notes)

Short notes written while building. We build four phases, then have a learning
session (story, explain-back, quiz) before the next four.

Baseline before Module 9: **1054 passed, 3 skipped** (the 3 skipped tests need the
read replica, which runs only under the `replica` profile).

## Phase 1: Monolith vs microservices (R7)

**Goal.** Decide how to split the system before adding the URL preview feature,
and write the decision down.

**Story.** One big kitchen (monolith) vs a food court of stalls (microservices).
The food court survives a fire in one stall and can open a second pizza stall, but
it needs a front gate (gateway), a map of stalls (service discovery) and runners
between stalls (network calls that can get lost or arrive late).

**What changed**

| File | Change |
|---|---|
| `docs/adr/README.md` | What an ADR is, the list of ADRs, a template |
| `docs/adr/0001-monolith-vs-microservices.md` | Decision: modular monolith + satellite services (preview, workers, gateway) |
| `docs/adr/0002-preview-metadata-fields-not-unique.md` | Decision: `title`/`description`/`favicon` nullable, **not** unique (waiting for the instructor) |

**Key sentences for the review**

- "Microservices don't remove complexity; they move it from the code to the network."
- "Our shortener is a *modular monolith*: one app with clean layers inside. We split
  out only the Preview Service, because it talks to websites we don't trust."
- "A *distributed monolith* is many services that cannot live without each other.
  Our redirect never calls the Preview Service, so it can't become one."

**Tradeoffs**

| Choice | Gain | Cost |
|---|---|---|
| Preview as its own service | A slow or hostile site can't slow redirects or reach our database | One more container; network calls that can fail |
| Users + URLs + clicks stay together | One SQL join, one transaction | They scale together, not separately |
| Preview fields not unique | Two links to one site both get a preview | None (uniqueness never made sense here) |

**Questions for the learning session**

1. The Preview Service crashes. A visitor opens `/abc1234`. What happens, and why?
2. Give two reasons the preview fetcher is a separate service and not a function in
   `app/services/urls.py`.
3. Why not split users and URLs into two services too?
4. What is a distributed monolith? Name two things in our design that prevent it.
5. Why would `UNIQUE` on `favicon` break link creation?

## Phase 2: API versioning + CORS (R5, R6)

**Goal.** Every API endpoint under `/api/v1`, and browsers from our own frontend
allowed to call it (CORS), with nothing else allowed.

**Story.** CORS is a security guard at the door of every web page (the browser).
A page from `localhost:5173` wants to read an answer from `localhost:8000`, so the guard
asks our API: "do you accept visitors from 5173?" Our answer is a list on the door
(`Access-Control-Allow-*` headers). Not on the list = the page only sees "CORS error".

**What we found.** Versioning was already done in Module 6 (`APIRouter(prefix="/api/v1")`
in `app/api/router.py`). The redirect `/{short_code}` and `/health*`, `/metrics` stay
unversioned on purpose. Both slash forms (`/urls/` and `/urls`) are registered, so
nothing relies on FastAPI's `307` "add the slash" redirect (a browser does not follow
a redirect on a preflight).

**What changed**

| File | Change |
|---|---|
| `app/core/config.py` | `CORS_ALLOWED_ORIGINS` (comma list, checked: `scheme://host[:port]`, lowercase, no path); `CORS_ALLOW_CREDENTIALS` (default off); `"*"` + credentials refused at startup |
| `app/core/middleware.py` | `add_cors()`: Starlette's `CORSMiddleware` with only our methods (`GET POST PUT DELETE`), request headers (`Authorization`, `Content-Type`, `X-Request-ID`), exposed headers (`X-Request-ID`, `Retry-After`), preflight cache 600 s. No origins = no middleware |
| `app/main.py` | `add_cors()` added just outside the body-size limit |
| `.env.example`, `README.md` | The two new settings |
| `docs/frontend-cors-guide.md` | What CORS is, preflight, every header, a React login / refresh / create-URL example |
| `tests/test_cors.py` | Settings checks, preflight allowed/refused, both slash forms, error responses carry CORS headers, credentials only when on |
| `tests/test_api_versioning.py` | Old unversioned paths give 404, `/docs` `/health` `/metrics` not swallowed by the redirect, Swagger lists only `/api/v1` paths |

**Why the middleware order matters.** Middlewares are layers of an onion; the last one
added is the outermost. CORS sits **inside** logging/security headers (so a preflight
still gets a request ID and a log line) and **outside** the body-size limit (so a `413`
still carries the CORS headers; otherwise the frontend sees "CORS error" instead of our JSON).

**Why the redirect route is included last.** `/{short_code}` matches almost any one-word
path. FastAPI tries routes in order, so it must come after `/health`, `/docs`, `/metrics`.

**One honest exception.** `POST /urls/` answers `405 Method Not Allowed`, not `404`:
`/urls/` looks like a short link, and short links only allow `GET`. No API code runs.

**Tradeoffs**

| Choice | Gain | Cost |
|---|---|---|
| Origins from settings, empty by default | Secure by default; each environment lists its own frontend | Must be set before a frontend works |
| Credentials off | No cookie-based CSRF risk; `"*"` would even be possible | A cookie-based login would need it switched on |
| Short allow-lists of methods and headers | Less a malicious page can try | A new header (Phase 9's `Idempotency-Key`) must be added to the list |
| Both slash forms registered | No `307`, preflights work on both | Each route is declared twice (hidden alias) |

**Questions for the learning session**

1. Who enforces CORS: the browser or the server? Why does curl ignore it?
2. What is a preflight request, and when does the browser send one?
3. Why is `"*"` with credentials refused?
4. Why must the redirect router be included last?
5. Why does CORS sit outside the body-size middleware?

## Phase 3: The Preview Service + SSRF protection (R1, R2)

**Goal.** A separate FastAPI app that visits a public web page and returns its
title, description and favicon, and that can never be used to reach our own systems.

**Story.** The Preview Service is a messenger we send to strangers' houses to copy
the name on their door. A trickster can hand the messenger the address of OUR
safe ("127.0.0.1", "redis:6379", "169.254.169.254"). So before every trip the
messenger checks the address in the phone book (DNS), refuses any private address,
then drives to the exact address it checked (IP pinning). If the house says "we
moved, go to X", the messenger checks X again before going (redirects). It only
reads the first page of the letter (1 MiB), leaves after 10 seconds, and accepts only
letters (HTML), not parcels (images, PDFs).

**What changed**

| File | Change |
|---|---|
| `preview_service/main.py` | App factory; ONE shared `httpx.AsyncClient` made in the lifespan (timeouts, no redirects, no proxy, no keep-alive, bot User-Agent, `Accept-Encoding: identity`); JSON errors in our usual shape |
| `preview_service/config.py` | `PREVIEW_*` settings: timeouts (3 s connect, 5 s read, 10 s total), 1 MiB, 3 redirects |
| `preview_service/api/preview.py` | `POST /api/v1/preview` (+ slash alias) |
| `preview_service/api/health.py` | `GET /health` |
| `preview_service/schemas.py` | `PreviewRequest` (`HttpUrl`: http/https only), `PreviewResponse`, error models |
| `preview_service/services/url_safety.py` | SSRF guard: scheme, no credentials, DNS, EVERY address must be public, IPv4 hidden in IPv6 caught, `SafeTarget` (pinned URL, Host header, SNI name) |
| `preview_service/services/fetcher.py` | Manual redirects (each checked), status and content-type checks, streamed read up to the limit, total deadline |
| `preview_service/services/parser.py` | BeautifulSoup: og:title → `<title>`; meta description → og:description; icon → apple-touch-icon → `/favicon.ico`; `<base href>`; absolute URLs; caps |
| `preview_service/services/errors.py` | One exception class per failure, each with a code and an HTTP status |
| `preview_service/Dockerfile`, `.dockerignore`, `requirements.txt` | Own image (non-root, healthcheck), own dependencies |
| `docker-compose.yml` / `.prod.yml` | `preview` service (dev: port 8001 on this computer only; prod: no port) |
| `pyproject.toml`, `requirements-dev.txt`, `ci.yml` | Tests, coverage, mypy and the vulnerability audit include the new service; `respx` for fake websites |
| `docs/adr/0003-...` | Why `preview_service/` is its own package, and why services share contracts, not code |
| `preview_service/tests/` (113 tests), `tests/test_preview_compose.py` | Parser fallbacks, SSRF blocks, redirects, size and time limits, API answers, compose rules |

**Error answers (they matter for Phase 5's retries)**

| Code | HTTP | Retry? |
|---|---|---|
| `blocked_url`, `unresolvable_host`, `not_html`, `too_many_redirects`, `target_status` (4xx) | 422 | No: same answer every time |
| `target_status` (5xx), `target_unreachable` | 502 | Maybe: the site may recover |
| `target_timeout` | 504 | Maybe |

**SSRF defences, one line each**

1. Only `http`/`https` (no `file://`, `gopher://`, `ftp://`).
2. No `user:password@` in the URL.
3. Resolve the name; **every** address must be public (`ipaddress.is_global`, not multicast).
4. IPv4 hidden in IPv6 (`::ffff:127.0.0.1`, NAT64, 6to4) is unpacked and checked.
5. **IP pinning:** connect to the checked IP, send the real name in `Host` and TLS SNI,
   so a second DNS answer (DNS rebinding) cannot change where we go.
6. Redirects followed by hand, each new address checked again; at most 3.
7. Limits: 3 s connect, 5 s per read, 10 s in total, 1 MiB, HTML only.
8. No proxy variables, no kept-alive connections, uncompressed answers only.

**Proved for real (Docker, live internet)**: python.org and github.com previews work
over HTTPS with IP pinning; `http://redis:6379/`, `http://169.254.169.254/` and
`http://2130706433/` (127.0.0.1 written as one number) are blocked.

**Tradeoffs**

| Choice | Gain | Cost |
|---|---|---|
| Separate service | Risky network code far from the database and secrets | One more container, a network hop |
| IP pinning | Stops DNS rebinding | More code than `client.get(url)`; we follow redirects ourselves |
| No keep-alive | Each fetch starts clean | A new TCP/TLS handshake per page (fine: each page is a new site) |
| Read only 1 MiB | Memory stays small | A page whose `<head>` is after 1 MiB gets no title (very rare) |
| `html.parser` (built into Python) | No C library to install | Slower than `lxml` (irrelevant for one page) |

**Questions for the learning session**

1. What is SSRF? Give two internal addresses an attacker would try, and why.
2. Why check the address again after every redirect?
3. What is DNS rebinding, and how does IP pinning stop it?
4. Why do we send the real name in the `Host` header and in TLS SNI?
5. Why one shared `httpx.AsyncClient` created in the lifespan, not one per request?
6. Why BeautifulSoup and not a regular expression?
7. Which error codes should be retried later, and which never? Why?

## Phase 4: The shortener calls the Preview Service (R1, R2, R11 sync side)

**Goal.** When a user creates a short URL, fill its title, description and favicon
from the Preview Service, and never fail the request because of it.

**Story.** The shortener is a shop clerk who registers your parcel (the URL) and
hands you the receipt. Since Module 9, before handing it over, the clerk phones the
"preview office" to ask what is inside. The clerk waits at most 3 seconds. If nobody
answers, the receipt says "preview: failed", but you still get your receipt. The
clerk also writes the parcel number (X-Request-ID) on the phone note, so both
offices' notebooks (logs) can be matched later.

**What changed**

| File | Change |
|---|---|
| `app/models/url.py` | `PreviewStatus` (pending / ok / failed / skipped); columns `preview_status` (NULL = never asked) and `preview_fetched_at`; a CHECK constraint |
| `alembic/versions/..._add_preview_status_...py` | Adds the two columns + the CHECK (written by hand: autogenerate does not see CHECKs). Nullable, no default: old rows untouched |
| `app/clients/preview_client.py` | `PreviewClient` (a Protocol = the interface), `HttpPreviewClient` (httpx), `PreviewOutcome`. Never raises: every problem becomes `failed`. Sends `X-Request-ID`. Cuts values to our column sizes, keeps only http(s) favicons |
| `app/core/config.py` | `PREVIEW_MODE` (off / sync), `PREVIEW_SERVICE_URL` (required unless off), `PREVIEW_TIMEOUT_SECONDS` (3 s) |
| `app/main.py` | One shared `httpx.AsyncClient` for the Preview Service, made in the lifespan, closed at shutdown |
| `app/api/dependencies.py` | `get_preview_client` -> injected into `URLService` with `Depends` |
| `app/services/urls.py` | `_attach_preview()`: AFTER the URL's transaction committed, ask for the preview, store it in a second short transaction |
| `app/repositories/url.py` | `save_preview_statement()`: `COALESCE(title, :new)` never overwrites the owner's own value; `updated_at` unchanged |
| `app/schemas/url.py` | `URLRead` shows `preview_status` and `preview_fetched_at` |
| `preview_service/request_log.py` | The Preview Service keeps the caller's `X-Request-ID`, logs every request as JSON with it, logs failures with the host only |
| `requirements.txt` | `httpx` is now a runtime dependency of the shortener |
| Compose files, `.env.example`, `README.md` | `PREVIEW_MODE=sync`, `PREVIEW_SERVICE_URL=http://preview:8001`; deliberately no `depends_on: preview` |

**Why create first, preview second (two transactions)?**

| If we fetched the preview INSIDE the create transaction... | What we do instead |
|---|---|
| The user's row lock and a DB connection are held up to 3 s while we wait on the network: other requests queue up, the pool runs dry | Commit first, then call the network with nothing locked |
| A refused request (alias taken, Free limit) would still cost a preview call | Only created URLs are previewed |
| A preview problem could roll back the URL | The URL exists whatever happens; only `preview_status` says how it went |

**A bug the tests caught (and the fix).** If saving the preview failed, the rollback
EXPIRED every object in the session, including the new URL. Reading `url.id` then
tried to reload it from the database inside a log call, giving a `500` for a URL that
was already saved. Fix: the preview's UPDATE runs inside a SAVEPOINT
(`session.begin_nested()`): a failure undoes only that UPDATE, the loaded URL stays usable.

**Proved for real (Docker)**

- Preview up: python.org's title and favicon stored, `preview_status: ok`, `updated_at == created_at`.
- `X-Request-ID: demo-trace-001` appears in the app's AND the Preview Service's log lines.
- Preview stopped: `201` after about 3.1 s, `preview_status: failed`. A user waited 3 s for
  nothing: Phase 6's circuit breaker will make that answer instant.

**Tradeoffs**

| Choice | Gain | Cost |
|---|---|---|
| Sync mode (wait for the preview) | The answer already has the title | Creating a URL can take up to 3 s longer (Phase 9's async mode fixes this) |
| Failure = a value (`PreviewOutcome.failed()`), not an exception | The URL service stays simple, can't forget a try/except | Details of the failure are only in the logs |
| Interface (`PreviewClient`) + `Depends` | Tests use fakes; Phase 7 can change how the service is found | One more small class |
| `COALESCE` | An owner's own title always wins | The page's newer title never replaces an older one |

**Questions for the learning session**

1. What is the difference between `preview_status = NULL` and `"failed"`?
2. Why is the preview fetched AFTER the URL's transaction committed?
3. Why does the client return a `failed` outcome instead of raising an exception?
4. Why does the app have no `depends_on: preview` in Docker Compose?
5. How does `X-Request-ID` let you follow one request through two services?
6. Why do we cut and check the Preview Service's data even though it is "our" service?
7. What does `COALESCE(title, :new)` protect?
8. Why does a failed preview UPDATE run inside a SAVEPOINT instead of rolling back everything?

## Phase 5: Retries with backoff (R11)

**Goal.** A short hiccup of the Preview Service (restarting, busy) must not lose a
preview, and retrying must never make things worse.

**Story.** You phone the preview office and the line is busy. You don't redial 50
times in one second (that jams the line for everyone). You wait a moment and try
again, then wait a little longer. And you don't all wait exactly 1 minute: if 1000
people hang up together and redial together, the line is jammed again. So each person
waits a *random* time (jitter). If the office said "we don't deliver to that address"
(a 422), calling again is pointless: the answer won't change. And you stop calling
when the shop closes (the 3 s budget).

**Decision (Aline):** tenacity, not a hand-written loop. See ADR 0004.

**What changed**

| File | Change |
|---|---|
| `app/clients/preview_client.py` | `RetryPolicy` (attempts, base, max), `is_temporary()`, `RetryableAnswerError` (a 502/503/504 answer raised so tenacity sees it), `_post()` = one attempt, `_retrying()` = the tenacity rules, `_log_retry()` |
| `app/core/config.py` | `PREVIEW_RETRY_ATTEMPTS` (3, 1–5), `PREVIEW_RETRY_BASE_SECONDS` (0.1), `PREVIEW_RETRY_MAX_SECONDS` (1.0); base > max refused at startup |
| `app/main.py` | `RetryPolicy.from_settings(settings)` passed to the client |
| `requirements.txt` | `tenacity==9.2.1` |
| `docs/adr/0004-...` | Why tenacity, what is retried, why one layer only |
| `.env.example`, `README.md` | The three settings |
| `tests/test_preview_retries.py` (new), `tests/test_url_preview.py` | What is and isn't retried, waits grow/capped/random, the budget, same request id, logs, settings; end-to-end hiccup → `ok` |

**The rules in one table**

| Failure | Retry? | Why |
|---|---|---|
| `502`, `504` (the website failed) / `503` (service busy) | Yes | Temporary |
| Connection refused / dropped | Yes | The service is restarting |
| `4xx` (e.g. `422 blocked_url`) | No | A decision: same answer every time |
| `500` | No | A bug: same answer every time |
| Bad JSON | No | Retrying can't fix a broken contract |
| Timeout | No | A slow service gets slower if we send the work twice |

**The tenacity code, line by line**

```python
AsyncRetrying(
    # 3 tries, or stop early when there is no time left
    stop=stop_after_attempt(3) | stop_before_delay(budget),
    # random 0..0.1, then 0..0.2, then 0..0.4 ... never more than 1 s
    wait=wait_random_exponential(multiplier=0.1, max=1.0),
    retry=retry_if_exception(is_temporary),  # only temporary failures
    before_sleep=self._log_retry,  # one log line per retry
    sleep=self._sleep,  # tests pass a fake clock
    reraise=True,  # the real last error, not RetryError
)
```
`asyncio.timeout(budget)` still wraps everything: tenacity decides *when* to retry,
the timeout guarantees the user never waits longer than 3 s.

**Key ideas for the review**

- **Exponential backoff:** each wait doubles (0.1 → 0.2 → 0.4 s), giving the service time to recover.
- **Jitter (full jitter):** the real wait is random between 0 and that ceiling, so callers that failed together don't come back together (no thundering herd).
- **Idempotent:** asking for a preview changes nothing, so it is safe to repeat. `POST /urls` is not: retrying it could create two links (Phase 9's `Idempotency-Key`).
- **Retry at one layer only:** the Preview Service does not retry websites; otherwise 3 x 3 = 9 calls per user request (retry amplification).
- **Retries don't help when the service is DOWN:** every user still waits for every attempt. That's the circuit breaker's job (Phase 6).

**Tradeoffs**

| Choice | Gain | Cost |
|---|---|---|
| tenacity | Well-tested rules in a few lines | One more dependency; must learn its API |
| Full jitter | Spreads load best | Sometimes waits almost 0 (fine) |
| No retry on timeout | Protects a struggling service | A one-off slow answer is not retried |
| Retries inside the 3 s budget | User wait never grows | Fewer retries possible when attempts are slow |

**Questions for the learning session**

1. Which failures do we retry, which never, and why?
2. What is exponential backoff? What problem does jitter solve on top of it?
3. Why is it safe to retry the preview call but not `POST /api/v1/urls`?
4. Why don't we retry a timeout?
5. What is retry amplification, and how do we avoid it?
6. How do the retries and the 3 s budget work together?
7. The Preview Service is completely down. What do retries do for the user, and what will fix it?

## Phase 6: Circuit breaker in Redis (R11)

**Goal.** When the Preview Service (or one website) keeps failing, stop calling it
for a while: users get their URL at once, and the sick service gets time to recover.

**Story.** The fuse box at home. When a cable is faulty, the fuse "trips" and cuts
the power at once, instead of letting the cable burn. Later you push the switch up
ONCE to test: if it holds, power is back; if it trips again, wait longer. Our house
has one main fuse (the Preview Service) and one small fuse per room (per website):
a broken lamp in the kitchen must not cut the power in the whole house.

**The three states**

| State | What happens to a call | Leaves the state when |
|---|---|---|
| CLOSED | Goes out; failures are counted | 5 failures in a row within 60 s → OPEN |
| OPEN | Refused at once: `preview_status: skipped` | 30 s have passed → HALF_OPEN |
| HALF_OPEN | ONE trial call goes out; all others are refused | Trial works → CLOSED; fails → OPEN |

**Why Redis, and how (4 keys, TTLs are the timers)**

| Key | Lives | Means |
|---|---|---|
| `cb:<name>:failures` | 60 s from the first failure | The failure counter (fixed window) |
| `cb:<name>:open` | 30 s | Exists = OPEN. Redis deletes it, which ends the OPEN state |
| `cb:<name>:tripped` | 1 day | "Must prove itself": no `open` + `tripped` = HALF_OPEN |
| `cb:<name>:trial` | the call budget | Who is doing the one trial (`SET NX`: one winner among all workers) |

All Gunicorn workers and all copies of the app share ONE breaker. Each step is ONE
atomic Redis command (`INCR`, `SET NX`, `MGET`), so no lock is needed.

**Who is to blame?**

| Failure | Blame | Breaker that counts it |
|---|---|---|
| Cannot connect (1 s connect timeout), `500`, `503`, bad JSON | Preview Service | `preview-service` |
| `502` (website failed), `504` / slow answer (website too slow) | The website | `preview-domain:<host>` |
| `4xx` (`blocked_url`...) | Nobody: a decision | None |

**Proved for real (Docker):** see the Phase 6 summary; previews are `skipped` in
milliseconds after the breaker trips, and the keys are visible in Redis.

**What changed**

| File | Change |
|---|---|
| `app/resilience/circuit_breaker.py` (new) | `CircuitBreaker`, `BreakerPolicy`, `BreakerState`, the `BreakerStore` interface, `RedisBreakerStore`, `MemoryBreakerStore` |
| `app/clients/preview_breaker.py` (new) | `CircuitBreakingPreviewClient`: a `PreviewClient` that wraps another one (decorator pattern), service + per-website breakers |
| `app/clients/preview_client.py` | `Fault` (service / target), `PreviewOutcome.fault`, `PreviewOutcome.skipped()`, who-is-to-blame rules |
| `app/main.py` | 1 s connect timeout; Redis store (memory without Redis); the wrapper around the client |
| `app/core/config.py` | `PREVIEW_BREAKER_FAILURES` (5), `_WINDOW_SECONDS` (60), `_OPEN_SECONDS` (30) |
| `app/schemas/url.py` | `skipped` explained in Swagger |
| `docs/adr/0005-...` | Why hand-written, why Redis, fail open, known gap |
| Tests | `test_circuit_breaker.py` (states with a fake clock, stores against REAL Redis), `test_preview_breaker.py`, `test_preview_breaker_redis.py`, end-to-end in `test_url_preview.py` |

**Key ideas for the review**

- **Fail fast:** an open breaker answers in milliseconds instead of a 3 s timeout.
- **Fail open:** if Redis (the breaker's memory) is down, calls go through. A safety device must never become a new way to fail.
- **Half-open with ONE trial:** a recovering service is not flooded by every waiting caller at once.
- **Bulkhead thinking:** one breaker per website, so one bad site can't stop all previews.
- **Retries + breaker together:** retries inside one call (short hiccup); the breaker across many calls (real outage). One logical call = one success or failure for the breaker.

**Tradeoffs**

| Choice | Gain | Cost |
|---|---|---|
| State in Redis | All workers agree at once | 2 small Redis round trips per URL creation |
| Fail open | Redis down never stops previews | No protection while Redis is down |
| Fixed window (TTL from the first failure) | One atomic command, simple | Less exact than a sliding window |
| `skipped`, not `failed` | We know these were never tried: easy to backfill | One more status to explain |

**Questions for the learning session**

1. Name the three states and what moves the breaker from one to the next.
2. Why one trial call in HALF_OPEN, not all of them?
3. Why keep the breaker's state in Redis and not in a Python variable?
4. How does a Redis TTL replace a timer?
5. Why one breaker per website as well as one for the service?
6. Who is to blame for a `502` from the Preview Service? For a `503`? For a `422`?
7. Redis is down. What does our breaker do, and why?
8. What is the difference between retries and a circuit breaker? Why use both?

## Phase 7: Service discovery with Consul (R11)

**Goal.** The shortener finds the Preview Service by asking "which instances are
healthy right now?", instead of using one fixed address.

**Story.** Consul is the phone book of a city where shops open, close and move
every day. Each shop (instance) writes its own entry when it opens, and an
inspector (the health check) visits every 10 seconds: a shop that doesn't answer
the door is hidden from the book, and removed after a minute. The shortener looks
up "preview", gets only the open shops, and picks one at random so no shop gets
all the customers. It copies the page into its notebook for 10 seconds instead of
reading the book on every visit. If the phone book office burns down, it keeps
using its notebook (or the one address it knows by heart).

**The flow**

1. Preview Service starts → `PUT /v1/agent/service/register` (its IP, port 8001, check `GET /health` every 10 s). In the background, so a missing Consul never delays its start; again every 30 s.
2. Consul calls `/health` on each instance; failing ones are hidden; critical for 1 min = removed.
3. Shortener creates a URL → `GET /v1/health/service/preview?passing=true` (cached 10 s) → random healthy instance → `POST /api/v1/preview`.
4. A retry asks the locator again, so it can go to another instance.
5. Preview Service stops → `PUT /v1/agent/service/deregister/<id>`.

**What changed**

| File | Change |
|---|---|
| `preview_service/discovery.py` (new) | `Registration` (its entry + health check), `ConsulRegistrar` (register, deregister, `keep_registered` loop) |
| `preview_service/main.py`, `config.py` | Registers during the lifespan when `PREVIEW_CONSUL_URL` is set; `PREVIEW_ADVERTISE_*`, `PREVIEW_CONSUL_TOKEN` |
| `app/clients/discovery.py` (new) | `ServiceLocator` (interface), `StaticLocator`, `ConsulLocator` (healthy only, random, 10 s cache, stale list or fallback when Consul is down) |
| `app/clients/preview_client.py` | Asks the locator on every attempt; no instance = `failed`, blamed on the service |
| `app/main.py`, `app/core/config.py` | `PREVIEW_DISCOVERY` (static / consul), `CONSUL_URL`, `CONSUL_TOKEN`, `PREVIEW_CONSUL_SERVICE`, `PREVIEW_DISCOVERY_CACHE_SECONDS` |
| `docker-compose.yml` / `.prod.yml` | `consul` (dev: UI on 127.0.0.1:8500; prod: server with a volume, no ports); preview ports `8001-8003` for `--scale` |
| `docs/adr/0006-...` | Why Consul, client-side discovery, the trade-offs |

**Key ideas for the review**

- **Service registry:** a live list of instances. **Self-registration:** each instance writes its own entry.
- **Health checks** are done by Consul, not by the caller: callers only ever see healthy instances.
- **Client-side load balancing:** the caller picks the instance (vs a load balancer in the middle).
- **Caching + fallback:** discovery must not become a new single point of failure.
- **Discovery vs circuit breaker:** Consul hides one *instance* that is sick; the breaker stops calls when the whole *service* is failing.

**Tradeoffs**

| Choice | Gain | Cost |
|---|---|---|
| Consul (vs fixed address) | Several instances, unhealthy ones skipped | One more container to run and secure |
| Client-side choice (vs load balancer) | No extra hop | Every caller needs discovery code |
| 10 s cache | Consul not asked on every request | A list can be a little out of date |
| Stale list / fallback when Consul is down | Previews keep working | Might call an instance that just died (retries + breaker cover it) |
| Dev mode Consul | Zero setup | Forgets everything on restart (we re-register every 30 s) |

**Questions for the learning session**

1. What problem does service discovery solve that a fixed address can't?
2. Who registers the Preview Service in Consul, when, and what is in the entry?
3. Who runs the health check, and what happens to an instance that fails it?
4. Why does the shortener cache Consul's answer, and what does it do when Consul is down?
5. What is client-side load balancing? Where does it happen in our code?
6. Why ask the locator again on every retry?
7. Why does the Preview Service register in the background instead of before it starts?
8. Consul hides a sick instance; the circuit breaker stops calls. What is the difference?

## Phase 8: Our own API gateway (R11)

**Goal.** One public door in front of everything, which keeps internal endpoints
internal and tells the app who the client really is.

**Story.** The reception desk of an office building. Every visitor enters through
ONE door. The receptionist gives each visit a ticket number (`X-Request-ID`), writes
the visitor's real name on the slip (`X-Forwarded-For`) and throws away any name
badge the visitor made themselves, refuses parcels that are too big (413), and never
lets anyone into the server room (`/metrics`) or the staff-only lab
(`/api/v1/preview`). The offices behind the desk have no street door of their own.

**Decision (Aline):** `/api/v1/preview` is internal only: the gateway never routes it.

**What a proxy must get right**

| Rule | Why |
|---|---|
| Drop hop-by-hop headers (`Connection`, `Keep-Alive`, `TE`, `Upgrade`, `Proxy-Authorization`, and any header named in `Connection`) | They describe ONE connection, not the journey (RFC 9110) |
| Don't follow redirects | A short link's `302` is the answer the client wants |
| Pass raw bytes | A gzip answer must stay gzip with its `Content-Encoding` |
| Keep repeated headers | Two `Set-Cookie` headers must stay two |
| Replace `X-Forwarded-For` | A client could send `1.2.3.4` and dodge per-IP rate limits |
| Check the REAL path | `/api/../metrics` becomes `/metrics`; `/api/%2e%2e/metrics` might too on another server |
| Count body bytes as they arrive | `Content-Length` can be missing (chunked) or lie |

**Trusting the forwarded address, safely.** The app trusts `X-Forwarded-For` only
from private Docker addresses (`FORWARDED_ALLOW_IPS=10.0.0.0/8,172.16.0.0/12,
192.168.0.0/16`). That is safe ONLY because in production the app has no public port:
a test checks that the gateway is the only public service. The gateway itself trusts
no proxy headers (`--no-proxy-headers`): it is the edge.

**What changed**

| File | Change |
|---|---|
| `gateway/` (new) | `config.py` (`GATEWAY_*`), `proxy.py` (`ReverseProxy`, internal paths, header rules, body limit), `request_log.py` (request id + JSON logs), `main.py` (`/gateway/health` + catch-all route, `--factory`), Dockerfile (non-root), requirements |
| `docker-compose.yml` | `gateway` on 8080 (dev, live reload); app trusts private ranges |
| `docker-compose.prod.yml` | `gateway` on public port 8000; the app has NO public port anymore |
| `pyproject.toml`, `requirements-dev.txt`, `ci.yml` | Tests, coverage, mypy, ruff, pip-audit include the gateway |
| `docs/adr/0007-api-gateway.md` | The decision and its limits |
| Tests | `gateway/tests/` (40), `tests/test_gateway_compose.py` |

**Key ideas for the review**

- **API gateway / single entry point / edge:** one place for cross-cutting rules (ids, limits, what is public).
- **Reverse proxy:** clients talk to the gateway; the gateway talks to the services.
- **Defense in depth:** the SSRF guard protects `/preview`, AND the gateway never lets the public reach it.
- **Trust boundary:** headers from the internet are untrusted; the gateway is where they are cleaned.

**Tradeoffs**

| Choice | Gain | Cost |
|---|---|---|
| Hand-built gateway | We understand every rule | Less battle-tested than nginx/Traefik |
| Whole answers in memory | Simple | Not for large downloads (would need streaming) |
| CORS, auth, rate limits stay in the app | One place each | The gateway can't reject bad tokens early |
| App trusts private ranges | No fixed IPs needed | Only safe while the app has no public port (tested) |

**Questions for the learning session**

1. What does an API gateway do that the app alone can't?
2. Why is `/api/v1/preview` not routed, even though it has its own SSRF guard?
3. What are hop-by-hop headers, and why are they dropped?
4. Why does the gateway REPLACE `X-Forwarded-For` instead of adding to it?
5. Why may the app trust `X-Forwarded-For` from private addresses, and what would make that unsafe?
6. How could `/api/%2e%2e/metrics` reach `/metrics`, and how does the gateway stop it?
7. Why must the gateway not follow redirects?
8. Why count the body bytes instead of trusting `Content-Length`?

## Phase 9a: Idempotency keys (R11)

**Goal.** A client can safely send `POST /api/v1/urls` again after a lost answer, and
never get a second link.

**Story.** A cloakroom ticket. You hand in your coat and get ticket 17. If you're not
sure the attendant heard you, you can say "ticket 17" again: you get the SAME coat
back, not a second hook with a second coat. If you say "ticket 17" but hand over a
different coat, the attendant refuses: that ticket is taken. Tickets are thrown
away at the end of the day (24 hours).

**The rules**

| Request | Answer |
|---|---|
| No `Idempotency-Key` | Exactly as before |
| New key | `201`, the URL is created and the key remembered |
| Same key + same body (within 24 h) | `201`, the SAME URL, `Idempotent-Replayed: true` |
| Same key + different body | `422 idempotency_key_reused` |
| Request failed (`409` alias taken...) | Nothing stored: the key can be used again |

**Why it is safe (the key design choice).** The key is checked AFTER locking the
owner's row (`SELECT ... FOR UPDATE`, the same lock as the Free limit), and stored in
the SAME transaction as the URL. Two requests with one key run one after the other:
the second finds the key. A crash leaves either URL + key, or neither: no stuck
"in progress" state. The primary key `(owner_id, key)` is the last guard.

**What changed**

| File | Change |
|---|---|
| `app/models/idempotency_key.py` (new) + migration `7b3d9e2a4c11` | Table `idempotency_keys`: `(owner_id, key)` primary key, `request_hash`, `url_id`, `created_at` (indexed) |
| `app/services/idempotency.py` (new) | `request_fingerprint()` (sha256 of the sorted, validated body), the 24 h TTL, header names |
| `app/repositories/idempotency.py` (new) | get / add / remove; the nightly DELETE statement |
| `app/services/urls.py` | `create_once()` returns `(url, replayed)`; `_earlier_result()`; `create()` unchanged for other callers |
| `app/api/routes/urls.py` | `Idempotency-Key` header (pattern checked, in Swagger); `Idempotent-Replayed: true` on a replay |
| `app/core/exceptions.py` | `IdempotencyKeyReusedError` (422) |
| `app/core/middleware.py` | CORS allows `Idempotency-Key`, exposes `Idempotent-Replayed` |
| `app/worker/tasks.py`, `celery_app.py` | `purge_idempotency_keys_task`, every night at 02:30 UTC |
| Docs | ADR 0008, README endpoint row, frontend guide (`crypto.randomUUID()` per click) |

**Key ideas for the review**

- **Idempotent:** doing it twice = doing it once. `GET`, `PUT`, `DELETE` already are; `POST` (create) is not, until a key makes it so.
- **At-least-once:** networks and message queues may deliver twice; the receiver must make a duplicate harmless.
- **Atomic:** the URL and its key are one unit of work (one transaction).
- **Scope per user:** a key is only meaningful together with who sent it.

**Questions for the learning session**

1. Why is `POST /api/v1/urls` not idempotent, but `PUT` and `DELETE` are?
2. A client gets a timeout after creating a URL. Without a key, what can go wrong if it retries? If it doesn't?
3. Why is the key stored in the same transaction as the URL, not in a separate "in progress" step?
4. What stops two requests with the same key, sent at the same moment, from creating two URLs?
5. Why does the same key with a different body give `422` instead of the first URL?
6. Why is the fingerprint taken from the validated body and not from the raw bytes?
7. Why does a failed request store nothing?
8. Why are keys per user, and why only 24 hours?

## Phase 9b: Async previews with an outbox, RabbitMQ and a dead-letter queue (R11)

**Goal.** Creating a URL never waits for a website again, and a preview request is
never lost, even when RabbitMQ or the Preview Service is down.

**Story.** A restaurant. The waiter (the API) takes your order and writes it on the
order pad AT THE SAME MOMENT as the bill (the outbox: one transaction). You get your
receipt at once ("pending"). A runner (the relay) checks the order pad every second
and carries new orders to the kitchen's ticket rail (RabbitMQ). A cook (the worker)
takes one ticket at a time. If the oven is broken (Preview Service down), the ticket
goes on the "come back in 10 minutes" hook (the retry queue). After 5 tries, or if
the ticket is unreadable, it goes in the manager's tray (the dead-letter queue): never
in the bin. And if the same ticket shows up twice, the cook sees the dish is already
served (status no longer "pending") and does nothing.

**Decision (Aline):** the relay POLLS every second with `FOR UPDATE SKIP LOCKED`
(not `LISTEN/NOTIFY`).

**The flow**

1. `POST /api/v1/urls` → ONE transaction: INSERT the URL (`preview_status = pending`) + INSERT a `preview.requested` event into `outbox_events` → `201` in ~0.1–0.5 s.
2. Relay (every 1 s): `SELECT … FOR UPDATE SKIP LOCKED` → publish each (RabbitMQ confirms) → `DELETE` → commit.
3. RabbitMQ: exchange `url_shortener.events` → queue `preview.requests`.
4. Worker: Preview Service (retries, breakers, Consul) → `UPDATE … WHERE preview_status = 'pending'` → ack.
   - Service down / breaker open → copy to `preview.requests.retry` (waits 10 s, comes back), up to 5 tries.
   - Broken message, or 5th failed try → reject → `preview.requests.dead`.

**Proved for real (Docker, through the gateway)**

- Normal: `201` in 0.52 s with `pending`; 3.9 s later `ok`, "Welcome to Python.org"; outbox empty, queues empty.
- One trace id (`demo-async-1`) in the gateway, app, worker and Preview Service logs.
- Preview Service stopped: `201` in 0.14 s; worker tries 1, 2, 3 "service unavailable" (10 s apart); service back → try 4 `ok` (32 s).
- A broken message → straight to `preview.requests.dead`.
- A real bug a test found: with aio-pika 10, `mandatory=True` alone does NOT make an unroutable message an error (only a log line), so the relay would have deleted an event that reached no queue. Fix: the channel is opened with `on_return_raises=True`.

**What changed**

| File | Change |
|---|---|
| `app/models/outbox_event.py` + migration `bacb54203efa` | Table `outbox_events` |
| `app/repositories/outbox.py` | `add()`, `claim_statement()` (FOR UPDATE SKIP LOCKED), `delete_statement()` |
| `app/messaging/events.py` | The `preview.requested` contract (`PreviewRequested`) |
| `app/messaging/rabbit.py` | `Topology` (names), `declare_topology()`, `open_publisher_channel()`, `RabbitPublisher` |
| `app/messaging/outbox_relay.py` | `relay_once()`, `run_relay()`, the process entry point |
| `app/messaging/preview_worker.py` | `PreviewJobHandler` (DONE / RETRY / DEAD), `process_message()` (ack / retry copy / reject), `retry_sender()`, entry point |
| `app/clients/factory.py` | One recipe for the preview client stack (API sync mode + worker) |
| `app/services/urls.py`, `app/api/dependencies.py` | async mode: `pending` + outbox event in the create transaction |
| `app/repositories/url.py` | `save_preview_statement(only_if_pending=True)` for the worker |
| `app/core/config.py` | `PREVIEW_MODE=async`, `RABBITMQ_URL` (a secret), relay and worker settings |
| `requirements.txt` | `aio-pika` 10.2.3 + its dependencies |
| Compose (dev/prod), CI | `rabbitmq` 4.2, `outbox-relay`, `preview-worker`; CI runs a RabbitMQ service |
| Docs | ADR 0009, README diagram + settings |

**Key ideas for the review**

- **Dual-write problem:** two systems can't be written "at the same time"; a crash in between loses or invents events.
- **Transactional outbox:** the event is data in the SAME database transaction; a relay publishes it later.
- **At-least-once delivery** + **idempotent consumer** = effectively once.
- **SKIP LOCKED:** several relays (or workers) share rows without waiting for each other or taking the same row.
- **Publisher confirms:** "RabbitMQ has stored it" before we delete it from the outbox.
- **Dead-letter queue:** nothing is thrown away; poison messages stop looping.
- **Retry queue with a TTL:** a delayed retry built from plain RabbitMQ features.
- **Back-pressure:** prefetch 10 = a worker never takes more than it can handle.

**Tradeoffs**

| Choice | Gain | Cost |
|---|---|---|
| Async (vs sync) | Fast answers; outages only delay previews | `pending` at first; 3 more processes |
| Outbox (vs publishing in the request) | No lost or phantom events | A table, a relay, ~1 s delay |
| Polling (vs LISTEN/NOTIFY) | One mechanism, never misses anything | One small query per second when idle |
| Delete after publishing | The table stays tiny | No history of sent events (logs only) |
| Worker in the app's code base | Reuses the client stack and the urls table | Not its own deployable service (it isn't meant to be) |

**Questions for the learning session**

1. What is the dual-write problem? Show how "commit, then publish" can lose an event.
2. How does the transactional outbox solve it?
3. What does `FOR UPDATE SKIP LOCKED` do, and why do we need both parts?
4. Why is delivery "at least once" and not "exactly once"? How does the worker make a duplicate harmless?
5. Which outcomes are retried, which are final, and which go to the dead-letter queue? Why?
6. How does the retry queue make a message come back after 10 seconds?
7. Why must the relay delete an event only after RabbitMQ confirmed it? What bug did a test find?
8. RabbitMQ is down for 5 minutes. What happens to new URLs, to their previews, and to the outbox?

## Phase 10: Kafka and a CQRS read model (R11)

**Goal.** Daily click analytics read from tables kept ready by a consumer, instead
of counting the clicks table on every request.

**Story.** A shop's till roll (Kafka) records every sale, in order, and is kept. The
cashier (the write side) only adds lines to it. The manager's whiteboard (the read
model: "sales today", "total") is updated by an assistant (the consumer) who reads
the roll line by line and remembers which line they reached (the offset). If the
whiteboard is wiped, the assistant re-reads the roll from the start. A line read twice
is noticed (the receipt number is in the "already counted" list) and not counted again.

**RabbitMQ vs Kafka (why both)**

| | RabbitMQ (Phase 9b) | Kafka (Phase 10) |
|---|---|---|
| A message is… | a JOB for one worker | an EVENT in a log |
| After it's handled | deleted | kept (days), readable again |
| Readers | competing workers | any number of consumer groups, each with its own position |
| We use it for | "make a preview" | "a click happened" → read models |

**The flow**

1. Redirect → Celery task: INSERT click + `click_count + 1` + outbox `click.recorded` (ONE transaction).
2. `kafka-relay`: claims `click.*` outbox rows (`SKIP LOCKED`), publishes to `url.clicks` (key = url_id, `acks=all`), deletes them.
3. `analytics-consumer` (group `analytics-read-model`): per event, ONE transaction: `processed_events` insert (duplicate → stop), upsert `url_click_totals` and `url_daily_clicks`; THEN commit the offset.
4. `GET /api/v1/analytics/{code}/daily/` → two primary-key lookups.

**What changed**

| File | Change |
|---|---|
| `app/messaging/events.py` | `click.recorded` (`ClickRecorded`), which events go to RabbitMQ / Kafka |
| `app/services/clicks.py`, `app/worker/tasks.py` | `click_statements(publish_event=…)` adds the outbox row |
| `app/repositories/outbox.py`, `app/messaging/outbox_relay.py` | Relays claim only their own event types |
| `app/messaging/kafka.py` | `KafkaPublisher`, `new_producer` (acks=all, idempotent), the Kafka relay process |
| `app/models/analytics_read_model.py` + migration `3534a3ec598d` | `url_click_totals`, `url_daily_clicks`, `processed_events` |
| `app/repositories/analytics_read_model.py` | `apply_click()` (idempotent upserts), reads |
| `app/messaging/analytics_consumer.py` | `ClickProjection`, `handle_record`, `consume`, the consumer process (dead-letter topic `url.clicks.dead`) |
| `app/services/analytics.py`, `app/api/routes/analytics.py`, `app/schemas/analytics.py` | `GET /api/v1/analytics/{code}/daily/` |
| Compose, CI, `requirements.txt` | `kafka` (KRaft), `kafka-relay`, `analytics-consumer`; CI runs Kafka; `aiokafka` 0.15.0 |

**Key ideas for the review**

- **CQRS:** separate models for writing (normalised: urls, clicks) and reading (shaped for one screen).
- **Eventual consistency:** the read side lags a little; the write side is the truth.
- **Event log + offsets + consumer groups:** Kafka remembers per group how far it read; commit AFTER the work = at least once.
- **Partition key:** same key → same partition → in order (one URL's clicks).
- **Inbox (processed events):** makes an at-least-once consumer count exactly once.
- **Replay:** reset a group's offsets to rebuild a read model (within the topic's retention).

**Questions for the learning session**

1. What is CQRS? Which part of our code is the "command" side and which the "query" side?
2. Why Kafka for clicks when we already have RabbitMQ for previews?
3. What is an offset, and why do we commit it only AFTER updating the read model?
4. A click event is delivered twice. Walk through what the consumer does the second time.
5. Why is the message key the url_id?
6. What is eventual consistency? Show it with `/analytics/{code}/` vs `/analytics/{code}/daily/`.
7. Why does the click event carry no IP address or user agent?
8. How would you rebuild the read model from scratch?

## Phase 11: Event sourcing for URL history (R11)

**Goal.** Know every change to every URL (who, what, when), and be able to rebuild
a URL from its history.

**Story.** A bank statement vs a balance. The balance (the `urls` row) says what you
have now; the statement (`url_events`) lists every deposit and withdrawal, numbered,
and is never edited (a correction is a new line). Add up the statement and you get
the balance. If the balance ever disagrees with the statement, the statement wins,
and the bank can recompute the balance (the rebuild script).

**The events**

| Event | When | Data |
|---|---|---|
| `url.created` | `POST /api/v1/urls` | Full snapshot (url, alias, expiry, active, title, description, tags, code) |
| `url.updated` | `PUT` with changes | Only the fields sent (`tags` sorted) |
| `url.archived` | Nightly archive | `{"is_active": false}`, actor = system (NULL) |
| `url.deleted` | `DELETE` | `{}` |
| `url.imported` | `rebuild_urls --backfill` | Snapshot of a URL older than the history |

**What changed**

| File | Change |
|---|---|
| `app/models/url_event.py` + migration `97e75b851f86` | `url_events` (UNIQUE url_id + version) + the append-only trigger |
| `app/services/url_events.py` | Event types, `snapshot()`, `changes()`, `apply()`, `replay()`, `differences()` |
| `app/repositories/url_events.py` | `append()` (version = max + 1), `for_url()`, the archive's bulk events |
| `app/services/urls.py` | create / update / delete append events in their transaction; `history()` |
| `app/repositories/url.py`, `app/worker/tasks.py` | The archive returns ids and writes `url.archived` events |
| `app/api/routes/urls.py`, `app/schemas/url.py` | `GET /api/v1/urls/{code}/history/` |
| `app/scripts/rebuild_urls.py` | Report / `--apply` / `--backfill` |

**Key ideas for the review**

- **Event sourcing:** state = replay of an append-only, ordered list of events.
- **Event vs state:** events are facts ("it was archived"), state is a conclusion.
- **Projection:** our `urls` row is a projection of the events (like Phase 10's read model).
- **Optimistic concurrency:** UNIQUE (url_id, version): two writers can't both be version 3.
- **Append-only, enforced by the database** (a trigger), not just by convention.
- **Replay is pure:** a fold function with no I/O, so it's easy to test and trust.

**Questions for the learning session**

1. What is event sourcing? How is it different from just keeping an `updated_at` column?
2. Why must the event be written in the same transaction as the change?
3. What does UNIQUE (url_id, version) protect against?
4. Why does a trigger refuse UPDATE on `url_events`, and why is `actor_id → NULL` allowed?
5. Why does the nightly archive write `url.archived` events? What would replay get wrong without them?
6. What does `replay()` do with an event type it doesn't know, and why?
7. Someone ran `UPDATE urls SET original_url = …` by hand. How do you find and fix it?
8. Why are a preview's title/description and `click_count` NOT in the history?

## Phase 12: Sync vs async (R12)

**Goal.** Explain, with our own measurements, when to call another service and wait,
and when to hand work over and move on.

**Decision (Aline):** the comparison document only, no gRPC stretch.

**Story.** Ordering food. At a counter (sync) you wait until your plate is ready;
if the kitchen is slow, you're slow. With a buzzer (async) you get a receipt at once,
sit down, and the food comes when it's ready; if the oven breaks, the order waits
instead of being lost. A buzzer needs more machinery, and you don't have your food
the moment you pay.

**What changed:** `docs/sync-vs-async.md` (new), a README link, these notes.

**Key numbers (measured)**

- Sync preview: 0.8–1.8 s per create when everything works; 3.1 s when the Preview Service is down (1.1 s with the connect timeout, 0.09 s once the breaker is open).
- Async preview: 0.14–0.52 s per create, always; the preview follows ~4 s later, or after an outage (32 s).
- CQRS read model: ~3 s behind; two primary-key lookups instead of `COUNT … GROUP BY`.

**Questions for the learning session**

1. What is the difference between synchronous and asynchronous communication? Give one example of each from our system.
2. Why is the redirect synchronous and the preview asynchronous?
3. What is the difference between a job queue (RabbitMQ) and an event log (Kafka)?
4. What does "eventual consistency" cost the user in our analytics, and what does it buy?
5. Why does every asynchronous receiver need to be idempotent?
6. What is gRPC, and why didn't we use it here? When would we?
