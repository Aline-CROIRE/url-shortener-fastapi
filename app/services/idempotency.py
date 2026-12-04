"""Idempotency keys: the rules shared by the URL service and the nightly clean-up.

Idempotent = doing it twice has the same effect as doing it once. Creating a URL is
not idempotent by nature (two requests, two links); a client-chosen key makes it so.
"""

import hashlib
import json
from datetime import timedelta

from pydantic import BaseModel

# How long a key is remembered. A client retries within seconds or minutes; after a
# day the same key is a new request (and the table stays small)
IDEMPOTENCY_KEY_TTL = timedelta(hours=24)
# What the header may contain: 1-255 visible ASCII characters (no spaces). A UUID
# is the usual choice. Anything else could forge or flood our logs
IDEMPOTENCY_KEY_PATTERN = r"^[\x21-\x7E]{1,255}$"
IDEMPOTENCY_HEADER = "Idempotency-Key"
# Sent with a repeated answer, so a client can tell it apart from a new one
REPLAYED_HEADER = "Idempotent-Replayed"


def request_fingerprint(body: BaseModel) -> str:
    """Return the sha256 of the VALIDATED body (key order and spacing don't matter).

    Two requests with the same key must be the same request. Comparing the
    validated values, not the raw bytes, means {"a":1,"b":2} equals { "b" : 2, "a" : 1 }.
    """
    canonical = json.dumps(body.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()
