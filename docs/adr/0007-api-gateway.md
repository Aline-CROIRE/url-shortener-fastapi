# ADR 0007: Our own API gateway as the one public entry

- **Status:** Accepted
- **Date:** 2026-12-03
- **Requirements:** R11 (Phase 8: a hand-built FastAPI gateway)

## Context

With several services (shortener, Preview Service, Consul, later workers), the
public must still see ONE address. Some endpoints must never be public:

- `POST /api/v1/preview`: anyone could use our server to fetch any website
  (a free web proxy, and a bigger SSRF target).
- `/metrics`: only Prometheus reads it, from inside the network.

The shortener's per-IP rate limits also need the REAL client address, which is lost
as soon as a proxy sits in front of it.

## Options

1. **No gateway:** the app stays public; every new service needs its own public port.
2. **An off-the-shelf proxy** (nginx, Traefik, Kong): production-grade, but the
   brief asks us to build one to learn what a gateway does.
3. **Our own FastAPI gateway:** a small reverse proxy with only the rules we need.

## Decision

Option 3, in `gateway/` (its own package, image and requirements, no shared code):

| Rule | Decision | Why |
|---|---|---|
| Entry | Production: only the gateway has a public port (8000); the app has none | One door to watch |
| Routing | Everything is passed on to the app (`GATEWAY_UPSTREAM_URL`) | The app already owns versioning, CORS, auth |
| Internal paths | `/api/v1/preview*` and `/metrics*` answer `404`, checked on the path httpx really sends AND on the fully decoded, resolved path | `..` or `%2e%2e` tricks can't reach them |
| `/api/v1/preview` | Internal only (**Aline's decision**) | Our server must never be a free web fetcher |
| Client address | The gateway REPLACES `X-Forwarded-For` with the real address; the app trusts it only from private ranges (`FORWARDED_ALLOW_IPS`) | Forged headers can't dodge per-IP rate limits |
| Request id | Kept if plain, otherwise made; sent on and returned | One id through gateway → app → Preview Service |
| Body size | 64 KiB, counted as it arrives (Content-Length can be missing or lie) | Refused at the door, like the app does |
| Proxy rules | Hop-by-hop headers dropped both ways; redirects returned, not followed; raw bytes passed on (gzip stays gzip); every `Set-Cookie` kept | Correct HTTP proxying |
| Failures | Can't connect → `502 upstream_unavailable`; too slow → `504 upstream_timeout`, in the app's error shape | Clients see one error format |
| Edge | The gateway itself trusts no proxy headers (`--no-proxy-headers`) | Nothing in front of it is trusted |
| Logs | One JSON line per request: method, path WITHOUT the query, status, duration, request id | Query strings can hold tokens or emails |

## Consequences

- In production, clients keep using port 8000; nothing changes for them.
- One more hop (well under a millisecond inside the network) and one more container.
- The gateway reads whole answers into memory: fine for our small JSON answers,
  wrong for large downloads (streaming would be needed then).
- The upstream is one fixed address (`http://app:8000`); the app's Gunicorn spreads
  requests over its workers. Several app copies would need Consul lookups here too.
- No TLS in the gateway: in a real deployment a TLS terminator (or the cloud's
  load balancer) sits in front of it. The GATEWAY must then trust that one hop's
  `X-Forwarded-For` (instead of `--no-proxy-headers`), or every client would look
  like the load balancer.
- CORS, authentication and rate limits stay in the app (one place each); the gateway
  could add a coarse global rate limit later.
