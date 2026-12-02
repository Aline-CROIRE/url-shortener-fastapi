# ADR 0002: Preview fields are nullable and not unique

- **Status:** Accepted in code, **waiting for instructor confirmation**
- **Date:** 2026-12-02
- **Requirement:** R1 (store title, description and favicon on the URL model)

## Context

The lab's model table marks `title`, `description` and `favicon` as **Unique**.

Our columns already exist from Module 6 (`app/models/url.py`):

| Column | Type | Nullable | Unique |
|---|---|---|---|
| `title` | `VARCHAR(255)` | yes | no |
| `description` | `TEXT` | yes | no |
| `favicon` | `TEXT` | yes | no |

### Why `UNIQUE` would break the app

- Two short links to the same website (`github.com/a` and `github.com/b`) almost
  always share the **same favicon** (`https://github.com/favicon.ico`) and often
  the same title. With a unique constraint, saving the second preview fails with
  an `IntegrityError`.
- Many users shorten the same popular pages, so the same title appears many times
  by design.
- Some pages have no `<title>` or no description. The field must be allowed to be
  empty (`NULL`). In PostgreSQL many `NULL`s are allowed even under `UNIQUE`, but
  that does not fix the first two points.

## Decision

- `nullable=True`: a missing value is stored as `NULL`, not as an empty string.
- **No unique constraint** on any of the three fields.
- Length caps: the parser trims `title` to 255 characters so it always fits the
  column. `description` and `favicon` are `TEXT`, and the parser still caps them
  to keep rows small.
- No index on these fields: we never search or filter by them.

## Consequences

- Duplicate titles and favicons are allowed, which matches the real world.
- Creating a URL can never fail because another URL has the same preview.
- If the instructor still requires `UNIQUE`, we would need a separate
  `previews` table keyed by page URL (one row per page, many URLs pointing to it).
  That is a bigger design change and would get its own ADR.
