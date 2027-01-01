"""Routers split by surface: home/approval, profiles, operator.

Each module exposes build(ctx) -> APIRouter; main.py wires one shared
Context (stores, pool, rendering, the upstream gate) through all of them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import Request, Response

from ..audit import AuditLog
from ..authz import Identity, is_operator
from ..config import Settings
from ..config_store import ConfigStore
from ..dashboard import Dashboard
from ..i18n import N_
from ..mapping import MappingStore
from ..overview import Overview
from ..pool import UpstreamPool
from ..rendering import Pages
from ..upstream import AIOStreamsClient

VIEW_CONFIG_COOKIE = "aiopass.view_config"

# Error-page strings. They reach Pages.error as keyword arguments, which
# babel would never extract, so they live here behind the N_ marker;
# Pages.error translates them at render time.
ERROR_UNREACHABLE = N_("AIOStreams unreachable")
ERROR_UNREACHABLE_MESSAGE = N_(
    "The configuration list couldn't load. Try again in a moment."
)
ERROR_SESSION_EXPIRED = N_("Session expired")
ERROR_OPEN_HOME_AGAIN = N_("Open the home page and submit the form again.")
ERROR_OPEN_PROFILES_AGAIN = N_("Open the Profiles page and submit the form again.")
ERROR_INTERNAL = N_("Something went wrong")
ERROR_INTERNAL_MESSAGE = N_("Try again in a moment.")


@dataclass(frozen=True)
class Context:
    settings: Settings
    pages: Pages
    dashboard: Dashboard
    overview: Overview
    pool: UpstreamPool
    mapping: MappingStore
    audit: AuditLog
    configs: ConfigStore
    gate: asyncio.Semaphore
    factory: Callable[[str, str], AIOStreamsClient]


def view_override(ctx: Context, request: Request, identity: Identity) -> str:
    """Operators may view the cards of any configuration, chosen in the
    sidebar's selector (persisted in a cookie, so it scopes the AIOPass
    tabs at once); for anyone else — or an unknown name — the stored
    mapping decides."""
    requested = request.cookies.get(VIEW_CONFIG_COOKIE, "")
    if not requested or not is_operator(identity, ctx.settings):
        return ""
    return requested if ctx.configs.get(requested) is not None else ""


def config_switch(ctx: Context, current: str) -> dict | None:
    """Sidebar selector state: options and the currently viewed config.
    None when only the default configuration exists — nothing to switch,
    so the sidebar doesn't render a one-option dropdown."""
    named = ctx.configs.all()
    if not named:
        return None
    return {
        "current": current,
        "options": [{"key": "", "name": "default"}]
        + [{"key": c.name, "name": c.name} for c in named],
    }


def operator_denied(ctx: Context, request: Request, identity: Identity) -> Response | None:
    """Gate for operator-only endpoints: a 403 page unless the user is in
    the operator group; None when the request may proceed."""
    if not is_operator(identity, ctx.settings):
        return ctx.pages.forbidden(request)
    return None
