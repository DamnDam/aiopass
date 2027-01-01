"""Named AIOStreams configurations (multi-config).

The env-defined instance (AIO_URL + AIO_CREDENTIAL) is always the default
configuration and is not stored here: named configurations live in SQLite
at /data/configs.db, added and removed on the Operator tab. A user's
mapping names the configuration its profile belongs to ('' = default).
Credentials are stored exactly as the operator typed them (uuid:password)
and are never rendered or logged.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS configs (
    name TEXT PRIMARY KEY COLLATE NOCASE,
    base_url TEXT NOT NULL,
    credential TEXT NOT NULL,   -- uuid:password; never rendered, never logged
    created_at INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class NamedConfig:
    name: str
    url: str
    credential: str

    @property
    def uuid(self) -> str:
        """The uuid part of uuid:password — the configuration's identity."""
        return self.credential.partition(":")[0]


class ConfigStore:
    def __init__(self, path: str) -> None:
        try:
            if path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(path, check_same_thread=False)
            self._db.executescript(_SCHEMA)
            self._migrate_nocase_names()
            self._db.commit()
        except sqlite3.Error as exc:
            raise RuntimeError(f"configuration database at {path} is unusable: {exc}") from exc

    def _migrate_nocase_names(self) -> None:
        """Rebuild a database created before the NOCASE primary key: get()
        and remove() match names case-insensitively, so uniqueness must
        too — "Foo" and "foo" must not coexist."""
        row = self._db.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'configs'"
        ).fetchone()
        if row is None or "COLLATE NOCASE" in row[0]:
            return
        self._db.execute("ALTER TABLE configs RENAME TO configs_legacy")
        self._db.executescript(_SCHEMA)
        self._db.execute(
            "INSERT OR IGNORE INTO configs (name, base_url, credential, created_at)"
            " SELECT name, base_url, credential, created_at FROM configs_legacy"
        )
        self._db.execute("DROP TABLE configs_legacy")

    # -- reads ------------------------------------------------------------
    def get(self, name: str) -> NamedConfig | None:
        row = self._db.execute(
            "SELECT name, base_url, credential FROM configs WHERE lower(name) = lower(?)",
            (name,),
        ).fetchone()
        return NamedConfig(*row) if row else None

    def all(self) -> list[NamedConfig]:
        rows = self._db.execute(
            "SELECT name, base_url, credential FROM configs ORDER BY name COLLATE NOCASE"
        ).fetchall()
        return [NamedConfig(*row) for row in rows]

    # -- writes -----------------------------------------------------------
    def add(self, name: str, url: str, credential: str) -> bool:
        """Store a configuration; False when the exact name is taken."""
        try:
            self._db.execute(
                "INSERT INTO configs (name, base_url, credential, created_at) VALUES (?, ?, ?, ?)",
                (name, url, credential, int(time.time())),
            )
            self._db.commit()
            return True
        except sqlite3.IntegrityError:
            self._db.rollback()
            return False

    def remove(self, name: str) -> bool:
        """Drop a configuration; True when one existed."""
        cur = self._db.execute(
            "DELETE FROM configs WHERE lower(name) = lower(?)", (name,)
        )
        self._db.commit()
        return cur.rowcount > 0

    def close(self) -> None:
        self._db.close()
