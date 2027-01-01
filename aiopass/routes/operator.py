"""The Operator tab: instance info, named configurations, live clients."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from ..authz import is_operator, require_bridge_access
from ..flash import csrf_ok, redirect_with_flash
from ..overview import CONFIG_NAME_PATTERN, CONFIG_PROBE_TIMEOUT
from ..routes import (
    ERROR_OPEN_PROFILES_AGAIN,
    ERROR_SESSION_EXPIRED,
    config_switch,
    operator_denied,
    view_override,
)
from ..upstream import UpstreamError, UpstreamRejectedCredential

logger = logging.getLogger("aiopass")


def build(ctx) -> APIRouter:
    router = APIRouter()
    settings = ctx.settings
    pages = ctx.pages
    configs = ctx.configs
    mapping = ctx.mapping
    pool = ctx.pool
    gate = ctx.gate

    @router.get("/operator", response_class=HTMLResponse)
    async def operator_page(request: Request) -> Response:
        identity = require_bridge_access(request, settings)
        data = await _operator_page_data(request, identity)
        if isinstance(data, Response):
            return data
        if data["is_owner"]:
            data["config_switch"] = config_switch(ctx, data["config_name"])
        snapshot = data["snapshot"]
        if snapshot is not None:
            base = settings.public_url or snapshot.base_url or pool.url_for(
                data["config_name"]
            )
            data["api_info"] = {
                "instance": base,
                "api_key": snapshot.api_key_name,
                "profile_count": len(snapshot.profiles),
                "version": snapshot.version,
                "configure_url": ctx.overview.configure_url(
                    snapshot,
                    pool.url_for(data["config_name"]),
                    pool.uuid_for(data["config_name"]),
                ),
            }
        else:
            data["api_info"] = None
        return pages.page_with_flash(request, identity, "operator.html", **data)

    async def _operator_page_data(request: Request, identity) -> dict | Response:
        """Cards + config issues; upstream failures degrade the page
        (issues card) instead of erroring. The sidebar selector scopes the
        info card and the clients card to the viewed configuration."""
        data = await ctx.dashboard.data(
            identity, config_override=view_override(ctx, request, identity)
        )
        if not data["is_owner"]:
            return pages.forbidden(request)
        data["config_rows"] = await ctx.overview.rows(
            data["snapshot"], data["config_name"]
        )
        # Scoped like the cards: only the viewed configuration's problems.
        data["issues"] = ctx.overview.issues(
            data["config_rows"], only=data["config_name"]
        )
        return data

    @router.get("/partials/clients")
    async def partial_clients(request: Request) -> Response:
        identity = require_bridge_access(request, settings)
        data = await ctx.dashboard.data(identity)
        if data["profile_error"]:
            return Response(status_code=503)
        if not data["is_owner"]:
            return pages.forbidden(request)
        return pages.render(
            request, "partials/clients.html", user=identity.user, **data
        )

    async def _csrf_denied(request: Request, identity) -> Response:
        logger.warning(
            "403 csrf-mismatch: user=%s ip=%s", identity.user, identity.ip
        )
        return pages.error(
            request,
            status=403,
            title=ERROR_SESSION_EXPIRED,
            message=ERROR_OPEN_PROFILES_AGAIN,
            severity="warning",
            is_owner=is_operator(identity, ctx.settings),
        )

    @router.post("/configs/add", response_class=HTMLResponse)
    async def configs_add(request: Request) -> Response:
        """Add a named configuration: validated live against its instance
        before it is stored, so a bad URL or credential never persists."""
        identity = require_bridge_access(request, settings)
        denied = operator_denied(ctx, request, identity)
        if denied is not None:
            return denied
        form = await request.form()
        if not csrf_ok(request, form):
            return await _csrf_denied(request, identity)
        name = str(form.get("name") or "").strip()
        raw_url = str(form.get("url") or "").strip().rstrip("/")
        credential = str(form.get("credential") or "").strip()
        if not CONFIG_NAME_PATTERN.fullmatch(name) or name.casefold() == "default":
            return redirect_with_flash(
                {"kind": "config_bad_name"}, identity, settings.csrf_secret,
                path="/profiles",
            )
        if raw_url and not raw_url.startswith(("http://", "https://")):
            return redirect_with_flash(
                {"kind": "config_bad_url"}, identity, settings.csrf_secret,
                path="/profiles",
            )
        uuid_part, sep, password = credential.partition(":")
        if not sep or not uuid_part or not password:
            return redirect_with_flash(
                {"kind": "config_bad_credential_format"}, identity,
                settings.csrf_secret, path="/profiles",
            )
        if configs.get(name) is not None:
            return redirect_with_flash(
                {"kind": "config_duplicate", "profile": name}, identity,
                settings.csrf_secret, path="/profiles",
            )
        url = raw_url or settings.aio_url  # same instance as the default, most common
        probe = ctx.factory(url, credential)
        try:
            async with gate:
                async with asyncio.timeout(CONFIG_PROBE_TIMEOUT):
                    await probe.config_snapshot()
        except UpstreamRejectedCredential:
            return redirect_with_flash(
                {"kind": "config_bad_credential"}, identity, settings.csrf_secret,
                path="/profiles",
            )
        except (UpstreamError, TimeoutError):
            return redirect_with_flash(
                {"kind": "config_unreachable"}, identity, settings.csrf_secret,
                path="/profiles",
            )
        finally:
            await probe.aclose()
        if not configs.add(name, url, credential):
            return redirect_with_flash(
                {"kind": "config_duplicate", "profile": name}, identity,
                settings.csrf_secret, path="/profiles",
            )
        # No profile is touched by this event; the Activity table's
        # Profile cell shows its dash for it.
        ctx.audit.record(user=identity.user, ip=identity.ip, result="config-added")
        logger.info(
            "config=%s url=%s operator=%s ip=%s result=config-added",
            name, url, identity.user, identity.ip,
        )
        return redirect_with_flash(
            {"kind": "config_added", "profile": name}, identity,
            settings.csrf_secret, path="/profiles",
        )

    @router.post("/configs/remove", response_class=HTMLResponse)
    async def configs_remove(request: Request) -> Response:
        identity = require_bridge_access(request, settings)
        denied = operator_denied(ctx, request, identity)
        if denied is not None:
            return denied
        form = await request.form()
        if not csrf_ok(request, form):
            return await _csrf_denied(request, identity)
        name = str(form.get("name") or "").strip()
        if configs.get(name) is None:
            return RedirectResponse("/profiles", status_code=303)
        if mapping.config_in_use(name):
            return redirect_with_flash(
                {"kind": "config_in_use", "profile": name}, identity,
                settings.csrf_secret, path="/profiles",
            )
        if configs.remove(name):
            # A re-added configuration (the credential-fix flow) must build
            # a fresh client, not serve the evicted name's old one.
            await pool.drop(name)
            ctx.audit.record(
                user=identity.user, ip=identity.ip, result="config-removed",
            )
            logger.info(
                "config=%s operator=%s ip=%s result=config-removed",
                name, identity.user, identity.ip,
            )
            return redirect_with_flash(
                {"kind": "config_removed", "profile": name}, identity,
                settings.csrf_secret, path="/profiles",
            )
        return RedirectResponse("/profiles", status_code=303)

    return router
