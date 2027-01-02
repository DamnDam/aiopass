"""Persisted user→(profile, configuration) mapping, seeded from PROFILE_MAP.

The env var only seeds the table: afterwards mappings live in SQLite at
/data/mapping.db, edited through the Profiles tab, surviving restarts and
env changes. A seeded row the env stops naming stays mapped but is
released on restart: the Profiles tab may then remove it. Each mapping
also names the AIOStreams configuration its
profile belongs to ('' = the env-defined default; named configurations are
managed on the Operator tab). A user logging in without a mapping is
automatched by case-insensitive name against the default configuration's
profiles; when that fails the user lands in an `unmatched` table — the
operator's to-do list — instead of being re-derived from the audit log.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

logger = logging.getLogger("aiopass")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mappings (
    user TEXT PRIMARY KEY,
    profile TEXT NOT NULL,
    source TEXT NOT NULL,           -- seed | manual | auto
    config TEXT NOT NULL DEFAULT '',  -- configuration name; '' = default
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS unmatched (
    user TEXT PRIMARY KEY,
    ip TEXT NOT NULL,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL
);
"""


class MappingStore:
    def __init__(self, path: str, seed: dict[str, str] | None = None) -> None:
        try:
            if path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(path, check_same_thread=False)
            self._db.executescript(_SCHEMA)
            # Databases created before multi-config lack the column; ALTER is
            # idempotent here because the check is per-open.
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(mappings)")}
            if "config" not in columns:
                self._db.execute(
                    "ALTER TABLE mappings ADD COLUMN config TEXT NOT NULL DEFAULT ''"
                )
            self._db.commit()
        except sqlite3.Error as exc:
            raise RuntimeError(f"mapping database at {path} is unusable: {exc}") from exc
        self.seed(seed or {})

    # -- reads ------------------------------------------------------------
    def get(self, user: str) -> str | None:
        row = self._db.execute(
            "SELECT profile FROM mappings WHERE user = ?", (user,)
        ).fetchone()
        return row[0] if row else None

    def mapping_of(self, user: str) -> tuple[str, str] | None:
        """(profile, configuration name) for a user; '' = default config."""
        row = self._db.execute(
            "SELECT profile, config FROM mappings WHERE user = ?", (user,)
        ).fetchone()
        return (row[0], row[1]) if row else None

    def source(self, user: str) -> str | None:
        """Where a mapping came from: seed | manual | auto (a seed released
        by an env change reports manual; None: unmapped)."""
        row = self._db.execute(
            "SELECT source FROM mappings WHERE user = ?", (user,)
        ).fetchone()
        return row[0] if row else None

    def all(self) -> dict[str, str]:
        rows = self._db.execute("SELECT user, profile FROM mappings").fetchall()
        return {user: profile for user, profile in rows}

    def rows(self) -> list[tuple[str, str, str]]:
        """(user, profile, configuration name) triples, any order."""
        return self._db.execute(
            "SELECT user, profile, config FROM mappings"
        ).fetchall()

    def config_in_use(self, name: str) -> bool:
        """True when any mapping points at this configuration."""
        row = self._db.execute(
            "SELECT 1 FROM mappings WHERE config = ? LIMIT 1", (name,)
        ).fetchone()
        return row is not None

    def unmatched(self) -> list[dict]:
        """Users that signed in without a resolvable mapping, newest first."""
        rows = self._db.execute(
            "SELECT user, ip, first_seen, last_seen FROM unmatched ORDER BY last_seen DESC"
        ).fetchall()
        return [
            {"user": user, "ip": ip, "first_seen": first, "last_seen": last}
            for user, ip, first, last in rows
        ]

    # -- writes -----------------------------------------------------------
    def set(self, user: str, profile: str, source: str, config: str = "") -> None:
        self._db.execute(
            "INSERT INTO mappings (user, profile, source, config, updated_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(user) DO UPDATE SET profile = excluded.profile,"
            " source = excluded.source, config = excluded.config,"
            " updated_at = excluded.updated_at",
            (user, profile, source, config, int(time.time())),
        )
        self._db.commit()

    def remove(self, user: str) -> bool:
        """Drop a mapping; True when one existed."""
        cur = self._db.execute("DELETE FROM mappings WHERE user = ?", (user,))
        self._db.commit()
        return cur.rowcount > 0

    def record_unmatched(self, user: str, ip: str) -> bool:
        """Remember a user that matched no profile; True when first seen."""
        now = int(time.time())
        cur = self._db.execute(
            "INSERT INTO unmatched (user, ip, first_seen, last_seen) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(user) DO UPDATE SET ip = excluded.ip, last_seen = excluded.last_seen",
            (user, ip, now, now),
        )
        self._db.commit()
        return cur.rowcount == 1

    def discard_unmatched(self, user: str) -> bool:
        cur = self._db.execute("DELETE FROM unmatched WHERE user = ?", (user,))
        self._db.commit()
        return cur.rowcount > 0

    def seed(self, pairs: dict[str, str]) -> None:
        """Env pairs are authoritative over seeded rows only: a manual or
        automatched mapping made in the UI survives a changed PROFILE_MAP.
        Re-seeding updates the profile but keeps the row's configuration.
        Seeded rows the env no longer names are released: they stay mapped
        but report manual, so the Profiles tab can remove them. Keying is
        exact-case: a changed case in PROFILE_MAP seeds a second row and
        releases the old spelling."""
        for user, profile in pairs.items():
            row = self._db.execute(
                "SELECT profile, source, config FROM mappings WHERE user = ?", (user,)
            ).fetchone()
            if row is None:
                self.set(user, profile, "seed")
            elif row[1] == "seed" and row[0] != profile:
                self.set(user, profile, "seed", row[2])
        # Dropped seeds: keep the mapping, unlock UI deletion. updated_at is
        # untouched: a release is a restart, not an operator edit.
        if pairs:
            placeholders = ",".join("?" for _ in pairs)
            self._db.execute(
                "UPDATE mappings SET source = 'manual' WHERE source = 'seed'"
                f" AND user NOT IN ({placeholders})",
                tuple(pairs),
            )
        else:
            self._db.execute(
                "UPDATE mappings SET source = 'manual' WHERE source = 'seed'"
            )
        self._db.commit()

    def close(self) -> None:
        self._db.close()
