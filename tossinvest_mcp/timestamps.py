"""Strict, lossless candle-time identity without changing display/trading dates.

The supported RFC 3339 subset requires an explicit offset and at most six
fractional digits. Reject leap seconds and finer precision rather than silently
rounding distinct instants together. Source strings remain on returned candles.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})"
)


def timestamp_datetime(value: Any) -> datetime:
    """Validate before cache lookup, including unhashable/missing input."""
    if not isinstance(value, str) or _TIMESTAMP.fullmatch(value) is None:
        raise ValueError(
            "Candle timestamp must be an offset-aware date-time with at most 6 fractional digits"
        )
    return _parse(value)


@lru_cache(maxsize=8192)
def _parse(value: str) -> datetime:
    if value[-1:] not in ("Z", "z"):
        if int(value[-5:-3]) > 23 or int(value[-2:]) > 59:
            raise ValueError("Candle timestamp has an invalid UTC offset")
    try:
        parsed = datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
        parsed.astimezone(timezone.utc)  # reject UTC overflow at datetime limits
    except (ValueError, OverflowError) as exc:
        raise ValueError("Candle timestamp is not a valid date-time") from exc
    return parsed


def utc_key(value: Any) -> str:
    """Canonical fixed-width UTC key: equivalent offsets/fractions compare equal."""
    return (
        timestamp_datetime(value)
        .astimezone(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )
