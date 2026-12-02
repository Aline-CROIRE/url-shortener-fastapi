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
