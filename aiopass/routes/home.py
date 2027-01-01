"""Landing, device/activity cards, the approval POST, health and favicon."""

from __future__ import annotations

import hmac
import logging
import re
import time
from pathlib import Path

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from ..authz import is_operator, require_bridge_access
from ..flash import (
    CSRF_COOKIE,
    failure_flash,
    json_flash,
    redirect_with_flash,
)
from ..ratelimit import SlidingWindowLimiter
from ..routes import (
    ERROR_OPEN_HOME_AGAIN,
    ERROR_SESSION_EXPIRED,
    ERROR_UNREACHABLE,
    ERROR_UNREACHABLE_MESSAGE,
    config_switch,
    view_override,
)
from ..upstream import (
    OWNER_SENTINEL,
    UpstreamError,
    find_profile,
)

logger = logging.getLogger("aiopass")

CODE_PATTERN = re.compile(r"\d{6}")

_NO_PROFILE_COOLDOWN = 600.0  # one audit row per user per 10 minutes


def build(ctx) -> APIRouter:
    router = APIRouter()
    settings = ctx.settings
    pages = ctx.pages
    per_user = SlidingWindowLimiter(settings.user_rate_limit, 60.0)
    per_ip = SlidingWindowLimiter(settings.ip_rate_limit, 60.0)
    no_profile_seen: dict[str, float] = {}

    @router.get("/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @router.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        # AIOStreams' logo; served as SVG regardless of the .ico name.
        return FileResponse(
            Path(__file__).parents[1] / "static" / "favicon.svg",
            media_type="image/svg+xml",
        )

    def _landing_response(request: Request, identity, data: dict) -> Response:
        if data["is_owner"]:
            data["config_switch"] = config_switch(ctx, data["config_name"])
        # Operators know what a missing mapping means; don't audit their visits.
        if data["profile"] is None and not data["profile_error"] and not data["is_owner"]:
            now = time.time()
            last = no_profile_seen.get(identity.user, 0.0)
            if now - last > _NO_PROFILE_COOLDOWN:
                no_profile_seen[identity.user] = now
                if len(no_profile_seen) > 1024:  # drop visitors long gone
                    for gone in [
                        u for u, t in no_profile_seen.items()
                        if now - t > _NO_PROFILE_COOLDOWN and u != identity.user
                    ]:
                        del no_profile_seen[gone]
                ctx.audit.record(user=identity.user, ip=identity.ip, result="no-profile")
                logger.info(
                    "user=%s ip=%s result=profile-missing", identity.user, identity.ip
                )
        return pages.page_with_flash(request, identity, "landing.html", **data)

    @router.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> Response:
        identity = require_bridge_access(request, settings)
        data = await ctx.dashboard.data(
            identity, config_override=view_override(ctx, request, identity)
        )
        return _landing_response(request, identity, data)

    async def _page(request: Request, template: str, operator_only: bool = False) -> Response:
        identity = require_bridge_access(request, settings)
        data = await ctx.dashboard.data(
            identity, config_override=view_override(ctx, request, identity)
        )
        if data["is_owner"]:
            data["config_switch"] = config_switch(ctx, data["config_name"])
        if data["profile_error"]:
            return pages.error(
                request,
                status=503,
                title=ERROR_UNREACHABLE,
                message=ERROR_UNREACHABLE_MESSAGE,
                severity="warning",
                config_switch=data.get("config_switch"),
                is_owner=data["is_owner"],
            )
        if operator_only and not data["is_owner"]:
            return pages.forbidden(request)
        return pages.render(request, template, user=identity.user, **data)

    @router.get("/devices", response_class=HTMLResponse)
    async def devices_page(request: Request) -> Response:
        return await _page(request, "devices.html")

    @router.get("/activity", response_class=HTMLResponse)
    async def activity_page(request: Request) -> Response:
        return await _page(request, "activity.html")

    @router.get("/partials/devices")
    async def partial_devices(request: Request) -> Response:
        return await _card(request, "devices")

    @router.get("/partials/activity")
    async def partial_activity(request: Request) -> Response:
        return await _card(request, "activity")

    async def _card(request: Request, name: str) -> Response:
        """One live card, for the tabs' periodic async refresh."""
        identity = require_bridge_access(request, settings)
        data = await ctx.dashboard.data(
            identity, config_override=view_override(ctx, request, identity)
        )
        if data["profile_error"]:
            # Upstream unreachable: the browser keeps the cards it already has.
            return Response(status_code=503)
        return pages.render(request, f"partials/{name}.html", user=identity.user, **data)

    @router.post("/approve")
    async def approve(request: Request) -> Response:
        identity = require_bridge_access(request, settings)

        # The page submits with fetch: errors come back as JSON and render as
        # a toast on the dashboard instead of a full page. No-JS fallback
        # keeps the redirect/page behaviour.
        wants_json = (
            request.headers.get("x-requested-with") == "fetch"
            or "application/json" in request.headers.get("accept", "")
        )

        def finish(payload: dict):
            return json_flash(payload, identity, settings.csrf_secret) if wants_json \
                else redirect_with_flash(payload, identity, settings.csrf_secret)

        if not per_user.allow(f"user:{identity.user}") or not per_ip.allow(
            f"ip:{identity.ip}"
        ):
            logger.warning("rate limited: user=%s ip=%s", identity.user, identity.ip)
            ctx.audit.record(user=identity.user, ip=identity.ip, result="rate-limited")
            if wants_json:
                return json_flash({"kind": "rate_limited"}, identity, settings.csrf_secret)
            return pages.render(request, "rate_limited.html", status=429)

        form = await request.form()
        form_token = str(form.get("csrf") or "")
        cookie_token = request.cookies.get(CSRF_COOKIE) or ""
        if (
            not form_token
            or not cookie_token
            or not hmac.compare_digest(form_token, cookie_token)
        ):
            logger.warning("csrf mismatch: user=%s ip=%s", identity.user, identity.ip)
            if wants_json:
                return Response(status_code=403)
            return pages.error(
                request,
                status=403,
                title=ERROR_SESSION_EXPIRED,
                message=ERROR_OPEN_HOME_AGAIN,
                severity="warning",
            )

        code = str(form.get("code") or "").strip()
        target_name = str(form.get("target") or "").strip()
        if not CODE_PATTERN.fullmatch(code):
            logger.info(
                "user=%s ip=%s result=bad-format", identity.user, identity.ip
            )
            ctx.audit.record(user=identity.user, ip=identity.ip, result="invalid-code")
            return finish({"kind": "bad_format"})

        # Approvals follow the viewed configuration when one is selected —
        # the landing's target dropdown lists that configuration's profiles.
        override = view_override(ctx, request, identity)
        async with ctx.gate:
            try:
                mapped = ctx.mapping.mapping_of(identity.user)
                config_name = override or (mapped[1] if mapped else "")
                client = ctx.pool.client(config_name)
                snapshot = await client.config_snapshot()
                wanted = ctx.dashboard.resolve_mapping(
                    identity, snapshot, config_name, persist=not override
                )
                profile = find_profile(snapshot.profiles, wanted)
                if target_name:
                    # Only an operator (a member of the operator group) may
                    # approve a code for a profile other than their own.
                    if not is_operator(identity, settings):
                        logger.warning(
                            "user=%s target=%s ip=%s result=target-forbidden",
                            identity.user,
                            target_name,
                            identity.ip,
                        )
                        return finish({"kind": "target_forbidden"})
                    if target_name == OWNER_SENTINEL:
                        # The configuration's own profile; not findable by name.
                        target = next(
                            (p for p in snapshot.profiles if p.id == ""), None
                        )
                    else:
                        target = find_profile(snapshot.profiles, target_name)
                    if target is None:
                        ctx.audit.record(
                            user=identity.user,
                            ip=identity.ip,
                            result="no-profile",
                            profile=target_name,
                        )
                        return finish({"kind": "profile_missing", "profile": target_name})
                    profile = target
                if profile is None:
                    logger.info(
                        "user=%s wanted=%s ip=%s result=profile-missing",
                        identity.user,
                        wanted,
                        identity.ip,
                    )
                    ctx.audit.record(user=identity.user, ip=identity.ip, result="no-profile")
                    return finish({"kind": "profile_missing", "profile": wanted})
                if profile.locked:
                    logger.info(
                        "user=%s profile=%s ip=%s result=profile-locked",
                        identity.user,
                        profile.id,
                        identity.ip,
                    )
                    ctx.audit.record(
                        user=identity.user,
                        ip=identity.ip,
                        result="pin-protected",
                        profile=profile.name,
                    )
                    return finish({"kind": "pin_protected"})
                device = await client.approve(code, profile.id)
            except UpstreamError as exc:
                payload, result = failure_flash(exc)
                ctx.audit.record(user=identity.user, ip=identity.ip, result=result)
                logger.info(
                    "user=%s ip=%s result=%s detail=%s",
                    identity.user,
                    identity.ip,
                    result,
                    exc,
                )
                return finish(payload)

        device_label = f"{device.app} on {device.name}" if device.app else device.name
        ctx.audit.record(
            user=identity.user,
            ip=identity.ip,
            result="approved",
            profile=profile.name or "@default",
            device=device_label,
        )
        logger.info(
            "user=%s profile=%s device=%s ip=%s result=approved%s",
            identity.user,
            profile.name,
            f"{device.app} on {device.name}",
            identity.ip,
            f" for={target_name}" if target_name else "",
        )
        return finish(
            {
                "kind": "approved",
                "profile": profile.name or "the default profile",
                "device": device_label,
                # The banner renders "app on name" in the page's language.
                "device_app": device.app,
                "device_name": device.name,
            }
        )

    return router
