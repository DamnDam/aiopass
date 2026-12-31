"""Epoch/ISO timestamps as "4m ago" strings for the cards."""

from __future__ import annotations

import time
from datetime import UTC, datetime


def human(delta_ms: int) -> str:
    seconds = max(0, delta_ms // 1000)
    if seconds < 5:
        return "just now"
    if seconds < 120:
        return f"{seconds}s ago"
    if seconds < 7200:
        return f"{seconds // 60}m ago"
    if seconds < 172800:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def rel_ms(epoch_ms: int) -> str:
    if epoch_ms <= 0:
        return "?"
    return human(int(time.time() * 1000) - epoch_ms)


def rel_iso(iso: str) -> str:
    try:
        when = datetime.fromisoformat(iso)
    except ValueError:
        return iso or "?"
    return human(int((datetime.now(UTC) - when).total_seconds() * 1000))
