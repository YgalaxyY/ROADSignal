"""Schedule ordinary map checks while the source and delivery remain paused."""

import math
from datetime import datetime


BACKOFF_SECONDS = (120, 300, 900, 1800, 3600)
PROBE_TIMEOUT_SECONDS = 120
STABLE_SECONDS = 600


def retry_delay(reason: str, attempt: int) -> int:
    # A rate limit without an explicit deadline gets a longer initial rest.
    return BACKOFF_SECONDS[min(attempt + (reason == "HTTP 429"), len(BACKOFF_SECONDS) - 1)]


def auto_recovery_at(record) -> float | None:
    """Earliest permitted check, never evidence that access has recovered."""
    if not isinstance(record, dict) or record.get("reason") not in ("CAPTCHA", "HTTP 429"):
        return None
    try:
        observed = datetime.fromisoformat(record["observed_at"])
        if observed.utcoffset() is None:
            return None
        earliest = observed.timestamp() + retry_delay(record["reason"], 0)
        attempt = record.get("recovery_attempt", 0)
        if type(attempt) is not int or attempt < 0:
            return None
        for field in ("retry_not_before", "auto_retry_at"):
            deadline = record.get(field, 0)
            if type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline < 0:
                return None
            earliest = max(earliest, deadline)
        return earliest
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
