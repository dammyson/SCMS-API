from __future__ import annotations

import random


def backoff_seconds(attempt: int, base: float, cap: float, retry_after: float | None = None) -> float:
    """Capped exponential backoff with full jitter, never earlier than a provider's Retry-After."""
    exp = min(cap, base * (2 ** max(0, attempt - 1)))
    delay = random.uniform(exp / 2, exp)
    if retry_after is not None:
        delay = max(delay, float(retry_after))
    return min(delay, max(cap, retry_after or 0))
