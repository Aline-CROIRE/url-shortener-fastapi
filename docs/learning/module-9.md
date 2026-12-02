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
