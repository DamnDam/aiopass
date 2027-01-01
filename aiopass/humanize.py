"""Locale-bound relative-time formatters for the cards.

The templates call {{ rel(ts) }} / {{ rel_iso(iso) }} with the helpers a
page render passes in (one pair per request locale): "31s ago" in English,
"il y a 31 s" in French.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime

Gettext = Callable[[str], str]
NGettext = Callable[[str, str, int], str]


def humanizers(gettext: Gettext, ngettext: NGettext):
    """(rel, rel_iso) for one locale; see dashboard/rendering."""

    def rel(epoch_ms: int) -> str:
        if epoch_ms <= 0:
            return gettext("?")
        return human(
            int(time.time() * 1000) - epoch_ms, gettext, ngettext
        )

    def rel_iso(iso: str) -> str:
        try:
            when = datetime.fromisoformat(iso)
        except ValueError:
            return iso or gettext("?")
        return human(
            int((datetime.now(UTC) - when).total_seconds() * 1000),
            gettext,
            ngettext,
        )

    return rel, rel_iso


def human(delta_ms: int, gettext: Gettext, ngettext: NGettext) -> str:
    """Epoch/ISO timestamps as "4m ago" strings, in the page's language."""
    seconds = max(0, delta_ms // 1000)
    if seconds < 5:
        return gettext("just now")
    if seconds < 120:
        # Literal pairs keep the msgids extractable.
        return ngettext("%(n)s second ago", "%(n)s seconds ago", seconds) % {
            "n": seconds,
        }
    if seconds < 7200:
        minutes = seconds // 60
        return ngettext("%(n)s minute ago", "%(n)s minutes ago", minutes) % {
            "n": minutes,
        }
    if seconds < 172800:
        hours = seconds // 3600
        return ngettext("%(n)s hour ago", "%(n)s hours ago", hours) % {"n": hours}
    days = seconds // 86400
    return ngettext("%(n)s day ago", "%(n)s days ago", days) % {"n": days}
