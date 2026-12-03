# ADR 0006: Service discovery with Consul

- **Status:** Accepted
- **Date:** 2026-12-03
- **Requirements:** R11 (Phase 7: service discovery via Consul's HTTP API)

## Context

Until Phase 6 the shortener reached the Preview Service at one fixed address,
`PREVIEW_SERVICE_URL=http://preview:8001`. That breaks down when:

- we run **several** Preview Service instances (to share the load), or
- an instance is up but **unhealthy**: the fixed address still sends users to it.

Service discovery answers "where are the healthy instances of X right now?".

## Options

1. **Fixed address / Docker DNS round-robin:** no health information; a broken
   instance keeps getting calls.
2. **A load balancer in front of the service** (nginx, HAProxy): one more hop to
   run; Phase 8 builds our own gateway for *external* traffic anyway.
3. **Consul + client-side discovery:** each instance registers itself with a health
   check; callers ask Consul for healthy instances and choose one.

## Decision

Option 3, using Consul's **HTTP API** directly (no client library):

| Part | Decision | Why |
|---|---|---|
| Registration | Each Preview Service instance registers itself at startup (`PUT /v1/agent/service/register`) with its own IP and port | Self-registration: no one else has to know which instances exist |
| Health check | Consul calls `GET /health` every 10 s (2 s timeout); critical for 1 min = removed | Callers only see instances that answer; crashed instances clean themselves up |
| Re-registration | Every 30 s in the background; first try in the background too | Survives a Consul that starts late or restarts and forgets (dev mode) |
| Shutdown | `PUT /v1/agent/service/deregister/<id>` | Callers stop at once, not after the 1-minute cleanup |
| Lookup | `GET /v1/health/service/preview?passing=true` | Healthy instances only |
| Load balancing | Random choice per attempt (client-side) | Simple, spreads load; a retry can land on another instance |
| Caching | The list is reused for 10 s (`PREVIEW_DISCOVERY_CACHE_SECONDS`) | Consul is not asked on every URL creation |
| Consul down | Keep the last list; if none, use `PREVIEW_SERVICE_URL` | Discovery problems must not stop previews |
| No healthy instance | `preview_status: failed`, blamed on the service | The service breaker (ADR 0005) trips and later calls are skipped |
| Trust | Consul's answer is validated (shape, port range) like any other service's | Never trust data from the network blindly |
| Default | `PREVIEW_DISCOVERY=static` outside Docker, `consul` in Compose | Local runs and tests need no Consul |

## Consequences

- `docker compose up -d --scale preview=2` gives two instances; the shortener spreads
  calls over both and skips one that fails its health check.
- One more container (Consul). Production uses a single server node with a volume;
  a real cluster needs 3 or 5 servers, ACLs (`CONSUL_TOKEN`) and TLS. Anyone who
  can register in Consul can attract traffic, so ACLs are required in production.
- A list can be up to 10 s old (plus Consul's 10 s check interval). Retries and the
  circuit breaker cover calls that reach an instance that just died.
- The circuit breaker is still one per *service*, not per instance: unhealthy
  instances are Consul's job, a failing service as a whole is the breaker's.
