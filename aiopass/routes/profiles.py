"""The Profiles tab: the user → (profile, configuration) mapping."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from ..authz import is_operator, require_bridge_access
from ..flash import csrf_ok, redirect_with_flash, request_csrf
from ..routes import ERROR_OPEN_PROFILES_AGAIN, ERROR_SESSION_EXPIRED, operator_denied
from ..upstream import OWNER_SENTINEL, UpstreamError, find_profile

logger = logging.getLogger("aiopass")


def build(ctx) -> APIRouter:
    router = APIRouter()
    settings = ctx.settings
    pages = ctx.pages
    mapping = ctx.mapping
    configs = ctx.configs
    pool = ctx.pool
    gate = ctx.gate

    def _profile_rows() -> list[dict]:
        """One row per mapped user. Unmatched users live in the missing
        mappings card instead; profiles nobody maps to are not listed."""
        return [
            {"user": user, "profile": profile, "config": config}
            for user, profile, config in sorted(mapping.rows())
        ]

    async def _profiles_tab_data(data: dict) -> None:
        """Rows, per-configuration profile lists and configure links for the
        Profiles card — set for the page AND its async fragment, so a
        refresh swap can't empty the table."""
        data["profile_rows"] = _profile_rows()
        overview = data.get("config_rows")
        if overview is None:
            overview = await ctx.overview.rows(
                data.get("snapshot"), data.get("config_name", "")
            )
            data["config_rows"] = overview
        data["named_configs"] = [
            {"key": row["key"], "name": row["name"]}
            for row in overview
            if not row["env"]
        ]
        data["profile_options"] = {
            row["key"]: sorted(
                {p.name for p in row["snapshot"].profiles if p.id and p.name}
            )
            for row in overview
            if row["snapshot"] is not None
        }
        # The default profile's own name per configuration, for the
        # "Default profile (Name)" selector labels.
        data["owner_names"] = {
            row["key"]: next(
                (p.name for p in row["snapshot"].profiles if not p.id), ""
            )
            for row in overview
            if row["snapshot"] is not None
        }
        data["configure_urls"] = {
            row["key"]: row["configure_url"] for row in overview if row["configure_url"]
        }
        data["configure_url"] = data["configure_urls"].get("", pool.url_for(""))

    async def _operator_page_data(request: Request, identity) -> dict | Response:
        """Cards + config issues for the operator tabs; upstream failures
        degrade the page (issues card) instead of erroring."""
        data = await ctx.dashboard.data(identity)
        if not data["is_owner"]:
            return pages.forbidden(request)
        data["config_rows"] = await ctx.overview.rows(
            data["snapshot"], data["config_name"]
        )
        data["issues"] = ctx.overview.issues(data["config_rows"])
        return data

    @router.get("/profiles", response_class=HTMLResponse)
    async def profiles_page(request: Request) -> Response:
        identity = require_bridge_access(request, settings)
        data = await _operator_page_data(request, identity)
        if isinstance(data, Response):
            return data
        await _profiles_tab_data(data)
        return pages.page_with_flash(request, identity, "profiles.html", **data)

    @router.get("/partials/profiles_tab")
    async def partial_profiles_tab(request: Request) -> Response:
        identity = require_bridge_access(request, settings)
        data = await ctx.dashboard.data(identity)
        if data["profile_error"]:
            return Response(status_code=503)
        if not data["is_owner"]:
            return pages.forbidden(request)
        await _profiles_tab_data(data)
        return pages.render(
            request, "partials/profiles_tab.html", user=identity.user,
            csrf=request_csrf(request), **data,
        )

    async def _csrf_denied(request: Request, identity, page: str) -> Response:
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

    @router.post("/profiles/add", response_class=HTMLResponse)
    async def profiles_add(request: Request) -> Response:
        identity = require_bridge_access(request, settings)
        denied = operator_denied(ctx, request, identity)
        if denied is not None:
            return denied
        form = await request.form()
        if not csrf_ok(request, form):
            return await _csrf_denied(request, identity, "Profiles")
        user = str(form.get("user") or "").strip()
        profile_name = str(form.get("profile") or "").strip()
        config_name = str(form.get("config") or "").strip()
        if not user or not profile_name:
            return RedirectResponse("/profiles", status_code=303)
        if config_name and configs.get(config_name) is None:
            return RedirectResponse("/profiles", status_code=303)
        client = pool.client(config_name)
        async with gate:
            try:
                snapshot = await client.config_snapshot()
            except UpstreamError:
                return redirect_with_flash(
                    {"kind": "config_unreachable"}, identity,
                    settings.csrf_secret, path="/profiles",
                )
        match = find_profile(snapshot.profiles, profile_name)
        if match is None:
            return redirect_with_flash(
                {"kind": "mapping_bad_profile"}, identity,
                settings.csrf_secret, path="/profiles",
            )
        # The default profile is stored as the sentinel even when the
        # instance gave it a name — only the sentinel resolves back to it
        # (a name lookup never matches the owner profile).
        profile_label = OWNER_SENTINEL if not match.id else match.name
        mapping.set(user, profile_label, "manual", config_name)
        mapping.discard_unmatched(user)
        ctx.audit.record(
            user=user, ip=identity.ip, result="mapping-added", profile=profile_label
        )
        logger.info(
            "user=%s mapped=%s profile=%s config=%s ip=%s result=mapping-added",
            user, identity.user, profile_label,
            config_name or "default", identity.ip,
        )
        return redirect_with_flash(
            {"kind": "mapping_added", "profile": user, "device": profile_label},
            identity, settings.csrf_secret, path="/profiles",
        )

    @router.post("/profiles/config", response_class=HTMLResponse)
    async def profiles_config(request: Request) -> Response:
        """Move a mapped user to another configuration; the profile stays and
        must exist there. Unmapped users have nothing to move."""
        identity = require_bridge_access(request, settings)
        denied = operator_denied(ctx, request, identity)
        if denied is not None:
            return denied
        form = await request.form()
        if not csrf_ok(request, form):
            return await _csrf_denied(request, identity, "Profiles")
        user = str(form.get("user") or "").strip()
        config_name = str(form.get("config") or "").strip()
        current = mapping.mapping_of(user)
        if not user or current is None or (
            config_name and configs.get(config_name) is None
        ):
            return RedirectResponse("/profiles", status_code=303)
        profile_name = current[0]
        if config_name:
            async with gate:
                try:
                    snapshot = await pool.client(config_name).config_snapshot()
                except UpstreamError:
                    return redirect_with_flash(
                        {"kind": "config_unreachable"}, identity,
                        settings.csrf_secret, path="/profiles",
                    )
            if find_profile(snapshot.profiles, profile_name) is None:
                return redirect_with_flash(
                    {
                        "kind": "config_profile_missing",
                        "profile": user,
                        "device": config_name,
                    },
                    identity, settings.csrf_secret, path="/profiles",
                )
        mapping.set(user, profile_name, "manual", config_name)
        logger.info(
            "user=%s config=%s operator=%s ip=%s result=config-mapped",
            user, config_name or "default", identity.user, identity.ip,
        )
        return redirect_with_flash(
            {
                "kind": "config_mapped",
                "profile": user,
                "device": config_name or "default",
            },
            identity, settings.csrf_secret, path="/profiles",
        )

    @router.post("/profiles/remove", response_class=HTMLResponse)
    async def profiles_remove(request: Request) -> Response:
        identity = require_bridge_access(request, settings)
        denied = operator_denied(ctx, request, identity)
        if denied is not None:
            return denied
        form = await request.form()
        if not csrf_ok(request, form):
            return await _csrf_denied(request, identity, "Profiles")
        user = str(form.get("user") or "").strip()
        if mapping.source(user) == "seed":
            return redirect_with_flash(
                {"kind": "mapping_seeded", "profile": user}, identity,
                settings.csrf_secret, path="/profiles",
            )
        if mapping.remove(user):
            ctx.audit.record(user=user, ip=identity.ip, result="mapping-removed")
            logger.info(
                "user=%s mapped=%s ip=%s result=mapping-removed",
                user, identity.user, identity.ip,
            )
            return redirect_with_flash(
                {"kind": "mapping_removed", "profile": user}, identity,
                settings.csrf_secret, path="/profiles",
            )
        if mapping.discard_unmatched(user):
            ctx.audit.record(user=user, ip=identity.ip, result="unmatched-removed")
            logger.info(
                "user=%s mapped=%s ip=%s result=unmatched-removed",
                user, identity.user, identity.ip,
            )
            return redirect_with_flash(
                {"kind": "unmatched_removed", "profile": user}, identity,
                settings.csrf_secret, path="/profiles",
            )
        return RedirectResponse("/profiles", status_code=303)

    return router
