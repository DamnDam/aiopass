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
        # Literal pairs keep the msgids extractable.
        return ngettext("%(n)s second ago", "%(n)s seconds ago", seconds) % {
            "n": seconds,
        }
    if seconds < 7200:
        return f"{seconds // 60}m ago"
        minutes = seconds // 60
        return ngettext("%(n)s minute ago", "%(n)s minutes ago", minutes) % {
            "n": minutes,
        }
    if seconds < 172800:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"
        hours = seconds // 3600
        return ngettext("%(n)s hour ago", "%(n)s hours ago", hours) % {"n": hours}
    days = seconds // 86400
    return ngettext("%(n)s day ago", "%(n)s days ago", days) % {"n": days}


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
