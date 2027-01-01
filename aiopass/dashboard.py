"""The live-card data behind every page: profile, sessions, clients, events.

Never raises for upstream trouble: the failure surfaces as
profile_error/credential_error in the returned data and each page decides
how to degrade (the landing keeps its forms, the tabs answer 503 so the
browser keeps the cards it already has).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from .audit import AuditLog
from .authz import Identity, is_operator
from .config import Settings
from .mapping import MappingStore
from .pool import UpstreamPool
from .upstream import Profile, UpstreamError, UpstreamRejectedCredential, find_profile

logger = logging.getLogger("aiopass")


class Dashboard:
    def __init__(
        self,
        settings: Settings,
        pool: UpstreamPool,
        mapping: MappingStore,
        audit: AuditLog,
        gate: asyncio.Semaphore,
    ):
        self._settings = settings
        self._pool = pool
        self._mapping = mapping
        self._audit = audit
        self._gate = gate

    def resolve_mapping(
        self, identity: Identity, snapshot, config_name: str = "",
        persist: bool = True,
    ) -> str:
        """The profile name to resolve this user against.

        The persisted mapping wins. Without one and with automatch on
        (PROFILE_AUTO_MATCH, the default), the user's own name is tried
        case-insensitively against the profile names of the user's
        configuration (unmapped users always start on the default one): a
        match is persisted (automatch, audited); a miss is remembered in
        the unmatched table instead of being re-derived from the audit
        log. With automatch off, only explicit mappings resolve; the
        operator maps everyone from the Profiles tab. With persist=False
        (an operator viewing another configuration) the match is returned
        but nothing is written or audited.
        """
        mapping = self._mapping
        mapped = mapping.get(identity.user)
        if mapped is not None:
            return mapped
        if not self._settings.auto_match:
            if persist and not is_operator(identity, self._settings):
                mapping.record_unmatched(identity.user, identity.ip)
            return identity.user
        match = next(
            (
                p.name
                for p in snapshot.profiles
                if p.id and p.name and p.name.casefold() == identity.user.casefold()
            ),
            None,
        )
        if match is not None:
            if persist:
                mapping.set(identity.user, match, "auto", config_name)
                mapping.discard_unmatched(identity.user)
                self._audit.record(
                    user=identity.user, ip=identity.ip,
                    result="auto-matched", profile=match,
                )
                logger.info(
                    "user=%s ip=%s result=auto-matched profile=%s",
                    identity.user, identity.ip, match,
                )
            return match
        if persist and not is_operator(identity, self._settings):
            mapping.record_unmatched(identity.user, identity.ip)
        return identity.user

    async def data(self, identity: Identity, config_override: str = "") -> dict:
        """Everything the live cards (devices, activity, clients) render."""
        profile: Profile | None = None
        snapshot = None
        sessions: list[dict] | None = None
        agents: list[dict] | None = None
        sessions_error = False
        devices_visible = False
        credential_error = False
        owner_name = ""
        profile_names: list[str] = []
        profile_error = False
        wanted = identity.user
        is_owner = is_operator(identity, self._settings)
        mapped = self._mapping.mapping_of(identity.user)
        mapped_config = mapped[1] if mapped else ""
        # Operators may view any configuration (the sidebar selector's
        # cookie); the override only drives what the cards show — the
        # stored mapping stays the user's own. Approvals follow the viewed
        # configuration (routes/home.py resolves them there too).
        config_name = config_override if config_override else mapped_config
        viewing_override = config_name != mapped_config
        client = self._pool.client(config_name)
        try:
            async with self._gate:
                snapshot = await client.config_snapshot()
            wanted = self.resolve_mapping(
                identity, snapshot, config_name, persist=not viewing_override
            )
            # With automatch off, only explicit mappings resolve — the
            # returned wanted string is display text, never a match.
            profile = (
                find_profile(snapshot.profiles, wanted)
                if (mapped is not None or self._settings.auto_match)
                else None
            )
            devices_visible = profile is not None or is_owner
            # The operator's profile may be anything; the owner profile's
            # own name (if it has one) is shown in the target dropdowns.
            owner_profile = next((p for p in snapshot.profiles if not p.id), None)
            owner_name = owner_profile.name if owner_profile else ""
            profile_names = sorted(
                {p.name for p in snapshot.profiles if p.id and p.name}
            ) if is_owner else []
            agents = None  # owner-only durable client list
            if is_owner:
                try:
                    async with self._gate:
                        raw_agents = await client.client_agents()
                    agents = [
                        {
                            "user_agent": a.user_agent,
                            "requests": a.requests,
                            "first_seen": a.first_seen,
                            "last_seen": a.last_seen,
                        }
                        for a in raw_agents
                    ]
                except UpstreamError:
                    agents = None
            if profile or is_owner:
                if snapshot.api_key_id:
                    try:
                        async with self._gate:
                            raw = await client.sessions(snapshot.api_key_id)
                        # Only this user's devices; the key sees the whole config.
                        mine = profile.name.casefold() if profile else ""
                        keep_all = is_owner
                        # Owner sessions: UserId is the hyphenless config UUID, and
                        # their UserName is the config name, which is no profile's
                        # name. Key them to the @default stub for the dropdown.
                        owner_user_id = self._pool.uuid_for(config_name).replace(
                            "-", ""
                        ).casefold()
                        profile_names_lc = {n.casefold() for n in profile_names}
                        sessions = [
                            {
                                "profile_key": (
                                    "@default"
                                    if s.user_id.casefold() == owner_user_id
                                    or s.profile.casefold() not in profile_names_lc
                                    else s.profile
                                ),
                                "profile": (
                                    "default"
                                    if s.user_id.casefold() == owner_user_id
                                    or s.profile.casefold() not in profile_names_lc
                                    else s.profile
                                ),
                                "app": s.app,
                                "device": s.device,
                                "playing": s.playing,
                                "last_active": s.last_active,
                            }
                            for s in raw
                            if keep_all or s.profile.casefold() == mine
                        ]
                    except UpstreamError:
                        sessions_error = True
                else:
                    pass  # no key: the helper message covers it
        except UpstreamError as exc:
            logger.info(
                "user=%s ip=%s result=dashboard-upstream-failure detail=%s",
                identity.user,
                identity.ip,
                exc,
            )
            profile_error = True
            # A rejected uuid:password is its own state: the operator must
            # fix the credential, not wait for AIOStreams to come back.
            credential_error = isinstance(exc, UpstreamRejectedCredential)
        unmatched = self._mapping.unmatched()
        return {
            "profile": profile,
            "wanted": wanted,
            "profile_error": profile_error,
            "credential_error": credential_error,
            "is_owner": is_owner,
            "owner_name": owner_name,
            "profile_names": profile_names,
            "devices_visible": devices_visible,
            "sessions": sessions,
            "all_agents": agents,
            "sessions_error": sessions_error,
            "config_name": config_name,
            "audit_events": [
                {
                    **event,
                    "when": datetime.fromtimestamp(
                        event["ts"], tz=UTC
                    ).strftime("%Y-%m-%d %H:%M UTC"),
                }
                for event in self._audit.recent(
                    user=None if is_owner else identity.user
                )
            ],
            "snapshot": snapshot,
            # PUBLIC_URL overrides what AIOStreams reports; else its
            # BASE_URL from the public status endpoint; else the
            # configuration's own URL.
            "public_url": (
                self._settings.public_url
                or (snapshot.base_url if snapshot else "")
                or self._pool.url_for(config_name)
            ),
            "missing_users": [
                {
                    "user": u["user"],
                    "ip": u["ip"],
                    "when": datetime.fromtimestamp(u["last_seen"], tz=UTC).strftime(
                        "%Y-%m-%d %H:%M UTC"
                    ),
                }
                for u in unmatched[:10]
            ],
            "missing_more": max(0, len(unmatched) - 10),
        }
