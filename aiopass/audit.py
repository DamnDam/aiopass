"""Append-only audit of approval attempts.

The Quick Connect code is never recorded — only the outcome and who/where.
Events live in memory (bounded ring) and, when AUDIT_FILE is set, are
persisted as one JSON object per line; the last events are re-read at startup
so a restart keeps the recent history.
"""

import json
import logging
import time
from collections import deque
from pathlib import Path

logger = logging.getLogger("aiopass")

_MEMORY_LIMIT = 200
_RENDER_LIMIT = 15


class AuditLog:
    def __init__(self, path: str | None = None) -> None:
        self._path = path
        self._events: deque[dict] = deque(maxlen=_MEMORY_LIMIT)
        self._writable = self._probe()
        self._load()

    def _probe(self) -> bool:
        """Check the audit file is writable now, so a broken setup is visible
        in the startup logs instead of a warning on every event."""
        if not self._path:
            return False
        parent = Path(self._path).parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a", encoding="utf-8"):
                pass
            logger.info("audit file %s: writable", self._path)
            return True
        except OSError as exc:
            logger.warning(
                "audit file %s is not writable (%s) — events are kept in memory "
                "and lost on restart; set AUDIT_FILE empty or mount a writable "
                "volume on %s",
                self._path,
                exc,
                parent,
            )
            return False

    def record(
        self,
        *,
        user: str,
        ip: str,
        result: str,
        profile: str = "",
        device: str = "",
    ) -> None:
        event = {
            "ts": int(time.time()),
            "user": user,
            "ip": ip,
            "result": result,
            "profile": profile,
            "device": device,
        }
        self._events.append(event)
        if not self._path or not self._writable:
            return
        try:
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, separators=(",", ":")) + "\n")
        except OSError as exc:  # became unwritable mid-run: disk full, volume gone
            logger.warning("audit write failed: %s", exc)
            self._writable = False  # don't warn on every event

    def recent(self, *, user: str | None = None, limit: int = _RENDER_LIMIT) -> list[dict]:
        """Most recent events first, optionally only one user's."""
        selected = [
            event for event in self._events if user is None or event["user"] == user
        ]
        return list(reversed(selected[-limit:]))

    def missing_mappings(self) -> list[dict]:
        """Users that hit the dashboard without a profile mapping, once each,
        newest first — the operator's to-do list."""
        latest: dict[str, dict] = {}
        for event in self._events:
            if event["result"] == "no-profile":
                latest[event["user"]] = event
        return sorted(latest.values(), key=lambda e: e["ts"], reverse=True)

    def _load(self) -> None:
        if not self._path:
            return
        path = Path(self._path)
        if not path.exists():
            return
        try:
            lines = path.read_text(encoding="utf-8").splitlines()[-_MEMORY_LIMIT:]
        except OSError as exc:
            logger.warning("audit read failed: %s", exc)
            return
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                self._events.append(event)
