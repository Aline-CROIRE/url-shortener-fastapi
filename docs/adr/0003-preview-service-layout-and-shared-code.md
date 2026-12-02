# ADR 0003: Preview Service layout, and no shared code package

- **Status:** Accepted
- **Date:** 2026-12-02
- **Requirements:** R1, R2 (separate Preview Service, called over HTTP)

## Context

The Preview Service is our first separate service. Two questions:

1. **Where does it live, and how is its code named?** The brief suggests
   `preview_service/app/main.py`. But the shortener is already the Python package
   `app`. Two packages called `app` in one repository would collide: tests, mypy
   and coverage run from the repository root and would import the wrong one.
2. **Do services share code?** Later services also need small helpers: a circuit
   breaker, a Consul client, JSON logging, the error format.

## Options

For the layout:

| Option | Problem |
|---|---|
| `preview_service/app/...` (as in the brief) | Name collision with the shortener's `app` package |
| **`preview_service/` is itself the package** (`preview_service/main.py`, `preview_service.main:app`) | None; the name says which service it is |

For shared code:

| Option | Gain | Cost |
|---|---|---|
| **A. Copy small pieces into each service** | Each service builds, tests and deploys alone; changing one never breaks another | The same few lines exist twice and can drift apart |
| B. A shared internal package (`common/`) | One copy of each helper | Every service depends on it: one change forces every service to be rebuilt and redeployed together (a step towards a distributed monolith, ADR 0001) |

## Decision

- `preview_service/` at the repository root is the package. It has its own
  `requirements.txt`, `Dockerfile` (build context = that folder only) and `tests/`.
- **Option A: no shared code package.** Services share only **contracts**: the
  HTTP API (`POST /api/v1/preview`, its JSON in and out) and the error shape
  `{"error": {"code", "message", "details"}}`. A small helper used by two services
  is copied, kept short, and tested in each service.
- A test checks that `preview_service` never imports `app`.

## Consequences

- The Preview Service image holds only its own code: no shortener code, no
  database driver, no secrets.
- A few lines may exist twice (for example the error format). We accept this,
  following the saying "a little copying is better than a little dependency".
- **When to revisit:** if a helper grows big or needs the same bug fix in several
  services, publish it as a versioned package that each service pins on its own.
  Then each service can upgrade at its own pace.
- Locally one virtual environment runs every service's tests. `requirements-dev.txt`
  includes `preview_service/requirements.txt`, and the shared packages use the same
  versions.
