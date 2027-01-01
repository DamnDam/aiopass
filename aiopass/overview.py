"""Per-configuration live state: the Configurations card, the issues list
and the Profiles tab's per-config profile lists all read from it.

Probing a configuration never raises: a dead or rejected instance
degrades to a status badge and an issue row, never an error page.
"""

from __future__ import annotations

import asyncio
import re

from .config import Settings
from .config_store import ConfigStore, NamedConfig
from .pool import UpstreamPool
from .upstream import ConfigSnapshot, UpstreamError, UpstreamRejectedCredential

CONFIG_PROBE_TIMEOUT = 10.0  # per named configuration; bounds a dead instance
CONFIG_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,31}")


class Overview:
    def __init__(
        self,
        settings: Settings,
        pool: UpstreamPool,
        configs: ConfigStore,
        gate: asyncio.Semaphore,
    ):
        self._settings = settings
        self._pool = pool
        self._configs = configs
        self._gate = gate

    def configure_url(self, snapshot: ConfigSnapshot, fallback_url: str,
                      fallback_uuid: str) -> str:
        """The signed-in configure URL: uuid + hashed password token (the
        configure app matches stremio/<uuid>/<token>/configure); falls back
        to the configuration's bare base when the instance doesn't return
        the token."""
        base = self._settings.public_url or snapshot.base_url or fallback_url
        uid = snapshot.uuid or fallback_uuid
        return (
            f"{base}/stremio/{uid}/{snapshot.encrypted_password}/configure"
            if snapshot.encrypted_password
            else base
        )

    async def rows(
        self, identity_snapshot: ConfigSnapshot | None = None,
        identity_config: str = "",
    ) -> list[dict]:
        """One row per configuration — default first, then named — with its
        live snapshot state."""
        rows: list[dict] = []
        entries: list[tuple[NamedConfig | None, str]] = [(None, "")]
        entries += [(config, config.name) for config in self._configs.all()]
        for spec, client_name in entries:
            url = spec.url if spec else self._settings.aio_url
            row = {
                "key": spec.name if spec else "",
                "name": spec.name if spec else "default",
                "env": spec is None,
                "url": url,
                "snapshot": None,
                "status": "",
            }
            # The cards already fetched a snapshot for the viewed
            # configuration; reuse it instead of probing twice.
            if client_name == identity_config and identity_snapshot is not None:
                row["snapshot"] = identity_snapshot
                row["status"] = "ok"
            else:
                try:
                    async with self._gate:
                        async with asyncio.timeout(CONFIG_PROBE_TIMEOUT):
                            row["snapshot"] = await self._pool.client(
                                client_name
                            ).config_snapshot()
                except UpstreamRejectedCredential:
                    row["status"] = "rejected"
                except (UpstreamError, TimeoutError):
                    row["status"] = "unreachable"
                else:
                    row["status"] = "ok"
            snapshot = row["snapshot"]
            row["profiles"] = len(snapshot.profiles) if snapshot else 0
            row["configure_url"] = (
                self.configure_url(snapshot, url, self._pool.uuid_for(client_name))
                if snapshot
                else ""
            )
            rows.append(row)
        return rows

    def issues(self, rows: list[dict], only: str = "") -> list[dict]:
        """Config problems with their resolution notes, for the Operator
        tab's issues card. Scoped like the cards: only the configuration
        the selector views (`only`, "" = the default one); the
        Configurations card on the Profiles tab still shows every
        configuration's status badge. Empty when it is healthy."""
        issues: list[dict] = []
        for row in rows:
            if row["key"] != only:
                continue
            snapshot = row["snapshot"]
            if row["status"] == "rejected":
                if row["env"]:
                    issues.append({
                        "severity": "danger",
                        "title": "AIOStreams rejected the credential",
                        "note": "The configured AIO_CREDENTIAL (uuid:password) was "
                                "refused. Update it and restart AIOPass; everything "
                                "on this page depends on it.",
                    })
                else:
                    issues.append({
                        "severity": "danger",
                        "title": f"Configuration “{row['name']}” rejected its credential",
                        "note": "AIOStreams refused its uuid:password. Remove it on "
                                "the Configurations card and add it again with the "
                                "right one.",
                    })
            elif row["status"] == "unreachable":
                if row["env"]:
                    issues.append({
                        "severity": "warning",
                        "title": "AIOStreams is unreachable",
                        "note": "The configuration list couldn't load. Check the "
                                "instance is up and AIO_URL is right, then try again.",
                    })
                else:
                    issues.append({
                        "severity": "warning",
                        "title": f"Configuration “{row['name']}” is unreachable",
                        "note": "Check the instance is up and the URL is right "
                                "(Configurations card), then try again.",
                    })
            elif snapshot is not None and not snapshot.api_key_id:
                issues.append({
                    "severity": "warning",
                    "title": ("No AIOStreams API key" if row["env"]
                              else f"Configuration “{row['name']}” has no AIOStreams API key"),
                    "note": "Device sessions need an API key: open the "
                            "configuration, go to Connect → API keys, add one "
                            "named exactly aiopass and save.",
                    "link": row["configure_url"] + "/?page=app",
                    "link_text": "open the configuration",
                })
        return issues
