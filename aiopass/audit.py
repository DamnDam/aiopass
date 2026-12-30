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
        self._load()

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
        if not self._path:
            return
        try:
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, separators=(",", ":")) + "\n")
        except OSError as exc:  # read-only fs without a volume, disk full, …
            logger.warning("audit write failed: %s", exc)

    def recent(self, *, user: str | None = None, limit: int = _RENDER_LIMIT) -> list[dict]:
        """Most recent events first, optionally only one user's."""
        selected = [
            event for event in self._events if user is None or event["user"] == user
        ]
        return list(reversed(selected[-limit:]))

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
