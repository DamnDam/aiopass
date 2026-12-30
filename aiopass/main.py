"""FastAPI routes: the dashboard, the approval, and the health probe."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
)
from fastapi.templating import Jinja2Templates

from . import __version__
from .audit import AuditLog
from .authz import Forbidden, require_bridge_access
from .config import Settings
from .mapping import MappingStore
from .ratelimit import SlidingWindowLimiter
from .upstream import (
    AIOStreamsClient,
    InvalidCode,
    OWNER_SENTINEL,
    PinProtected,
    Profile,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejectedCredential,
    find_profile,
)

logger = logging.getLogger("aiopass")

CODE_PATTERN = re.compile(r"\d{6}")
CSRF_COOKIE = "aiopass.csrf"
FLASH_COOKIE = "aiopass.flash"


def _seal_flash(payload: dict, secret: bytes) -> str:
    blob = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    tag = hmac.new(secret, blob.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{blob}.{tag}"


def _open_flash(request: Request, secret: bytes) -> dict | None:
    raw = request.cookies.get(FLASH_COOKIE, "")
    blob, sep, tag = raw.rpartition(".")
    if not sep or not blob:
        return None
    expected = hmac.new(secret, blob.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(tag, expected):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4)))
    except (ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) and "kind" in payload else None


def _flash_context(payload: dict) -> dict:
    """Turn a signed flash payload into banner text (template escapes the values)."""
    kind = str(payload.get("kind", ""))
    profile = str(payload.get("profile") or "")
    device = str(payload.get("device") or "")
    if kind == "approved":
        return {
            "severity": "success",
            "text": f"{device or 'The device'} is signed in as {profile}.",
        }
    if kind == "invalid_code":
        return {
            "severity": "warning",
            "text": "That code is unknown, expired or already approved. "
            "Generate a new one on the device and try again.",
        }
    if kind == "bad_format":
        return {
            "severity": "danger",
            "text": "Enter the six-digit code exactly as your device shows it.",
        }
    if kind == "profile_missing":
        # No profile names here: an authenticated outsider doesn't need the list.
        return {
            "severity": "warning",
            "text": f'Your profile isn\'t set up yet. Ask the operator to map your account ("{profile}").',
        }
    if kind == "pin_protected":
        return {
            "severity": "warning",
            "text": "This profile has a PIN, which AIOPass doesn't hold. "
            "Ask the operator to remove it.",
        }
    if kind == "target_forbidden":
        return {
            "severity": "warning",
            "text": "Only the operator can approve a code for another profile.",
        }
    if kind == "rate_limited":
        return {
            "severity": "warning",
            "text": "Too many attempts. Wait a minute before trying again.",
        }
    if kind == "credential":
        return {
            "severity": "danger",
            "text": "AIOStreams rejected the bridge's credential. "
            "The operator needs to update AIO_CREDENTIAL.",
        }
    if kind == "upstream_rate_limited":
        return {
            "severity": "warning",
            "text": "AIOStreams asked the bridge to slow down. "
            "Wait a few seconds and try again.",
        }
    if kind == "mapping_added":
        return {
            "severity": "success",
            "text": f"Mapped {profile or 'the user'} to {device or 'the profile'}.",
        }
    if kind == "mapping_removed":
        return {
            "severity": "success",
            "text": f"Removed the mapping for {profile or 'the user'}.",
        }
    if kind == "unmatched_removed":
        return {
            "severity": "success",
            "text": f"Dismissed the unmatched user {profile or ''}.",
        }
    if kind == "mapping_bad_profile":
        return {
            "severity": "danger",
            "text": "That profile doesn't exist in AIOStreams.",
        }
    if kind == "mapping_seeded":
        return {
            "severity": "warning",
            "text": f"{profile or 'That user'} comes from PROFILE_MAP — remove the "
            "env line (and restart) to drop this mapping.",
        }
    return {
        "severity": "danger",
        "text": "The bridge couldn't complete the request. Try again in a moment; "
        "if it keeps failing, tell the operator.",
    }


def _human(delta_ms: int) -> str:
    seconds = max(0, delta_ms // 1000)
    if seconds < 5:
        return "just now"
    if seconds < 120:
        return f"{seconds}s ago"
    if seconds < 7200:
        return f"{seconds // 60}m ago"
    if seconds < 172800:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def _rel_ms(epoch_ms: int) -> str:
    if epoch_ms <= 0:
        return "?"
    return _human(int(time.time() * 1000) - epoch_ms)


def _rel_iso(iso: str) -> str:
    try:
        when = datetime.fromisoformat(iso)
    except ValueError:
        return iso or "?"
    return _human(int((datetime.now(UTC) - when).total_seconds() * 1000))


def _failure_flash(exc: UpstreamError) -> tuple[dict, str]:
    """Map an upstream failure to (flash payload, log result tag)."""
    if isinstance(exc, InvalidCode):
        return {"kind": "invalid_code"}, "invalid-code"
    if isinstance(exc, PinProtected):
        return {"kind": "pin_protected"}, "pin-protected"
    if isinstance(exc, UpstreamRejectedCredential):
        return {"kind": "credential"}, "credential-rejected"
    if isinstance(exc, UpstreamRateLimited):
        return {"kind": "upstream_rate_limited"}, "upstream-rate-limited"
    return {"kind": "upstream"}, "upstream-unavailable"


AUDIT_PATH = "/data/audit.jsonl"  # forced: the audit always persists to the volume
MAPPING_DB_PATH = "/data/mapping.db"  # forced: mappings live on the volume too


def _require_data_mount() -> None:
    """Refuse to start unless /data is a mountpoint: the audit trail and
    the mapping database always persist there, and without a volume they
    would silently live in RAM."""
    if not os.path.ismount("/data"):
        raise RuntimeError(
            "/data is not a mountpoint — the audit trail and the mapping "
            "database must be persisted. Mount a volume there (compose.yaml "
            "does) or a tmpfs for RAM-only"
        )


def create_app(
    settings: Settings | None = None,
    upstream: AIOStreamsClient | None = None,
    audit: AuditLog | None = None,
    mapping: MappingStore | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    if audit is None:
        _require_data_mount()
        audit = AuditLog(AUDIT_PATH)
    if mapping is None:
        _require_data_mount()
        mapping = MappingStore(MAPPING_DB_PATH, seed=settings.profile_map)
    owns_upstream = upstream is None
    upstream = upstream or AIOStreamsClient(
        settings.aio_url, settings.aio_credential, settings.upstream_timeout
    )
    # Starlette defaults the environment to autoescape on.
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

    per_user = SlidingWindowLimiter(settings.user_rate_limit, 60.0)
    per_ip = SlidingWindowLimiter(settings.ip_rate_limit, 60.0)
    # Serialise upstream work: AIOStreams' per-IP limiter allows only 5 requests
    # per 5 s on /api/v1, so concurrent page loads would spend that budget.
    upstream_gate = asyncio.Semaphore(1)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        logger.info(
            "aiopass %s up; AIOStreams at %s; credential withheld",
            __version__,
            settings.aio_url,
        )
        yield
        if owns_upstream:
            await upstream.aclose()

    app = FastAPI(
        title="aiopass",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    build_sha = os.environ.get("AIOPASS_BUILD_SHA", "dev")[:7]
    build_date = os.environ.get("AIOPASS_BUILD_DATE", "")

    app.mount(
        "/static",
        StaticFiles(directory=str(Path(__file__).parent / "static")),
        name="static",
    )

    _ICONS = {
        "home": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 9.5 12 3l9 6.5V20a1 1 0 0 1-1 1h-5v-6h-6v6H4a1 1 0 0 1-1-1z"/></svg>',
        "devices": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="13" rx="2"/><path d="M8 21h8M12 17v4"/></svg>',
        "activity": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></svg>',
        "operator": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2 4 5.5v5c0 5.3 3.4 9.4 8 11 4.6-1.6 8-5.7 8-11v-5z"/></svg>',
        "profiles": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c0-3.6 2.9-6 6.5-6s6.5 2.4 6.5 6"/><circle cx="17.5" cy="9" r="2.5"/><path d="M16 14.5c2.8.3 5.5 2.3 5.5 5.5"/></svg>',
    }

    def _is_operator(identity) -> bool:
        """Operators are named by the forward-auth group, not by profile."""
        return bool(settings.operator_group) and settings.operator_group in identity.groups

    def _resolve_mapping(identity, snapshot) -> str:
        """The profile name to resolve this user against.

        The persisted mapping wins. Without one, the user's own name is
        tried case-insensitively against the profile names: a match is
        persisted (automatch, audited); a miss is remembered in the
        unmatched table instead of being re-derived from the audit log.
        """
        mapped = mapping.get(identity.user)
        if mapped is not None:
            return mapped
        match = next(
            (
                p.name
                for p in snapshot.profiles
                if p.id and p.name and p.name.casefold() == identity.user.casefold()
            ),
            None,
        )
        if match is not None:
            mapping.set(identity.user, match, "auto")
            mapping.discard_unmatched(identity.user)
            audit.record(
                user=identity.user, ip=identity.ip, result="auto-matched", profile=match
            )
            logger.info(
                "user=%s ip=%s result=auto-matched profile=%s", identity.user, identity.ip, match
            )
            return match
        if not _is_operator(identity):
            mapping.record_unmatched(identity.user, identity.ip)
        return identity.user

    def _nav_items(path: str, is_owner: bool) -> list[dict]:
        items = [
            ("Home", "/", "home"),
            ("Devices", "/devices", "devices"),
            ("Activity", "/activity", "activity"),
        ]
        if is_owner:
            items += [("Profiles", "/profiles", "profiles"), ("Operator", "/operator", "operator")]
        return [
            {
                "title": title,
                "href": href,
                "icon": _ICONS[icon],
                "active": path == href or (href != "/" and path.startswith(href)),
            }
            for title, href, icon in items
        ]

    def render(request: Request, name: str, status: int = 200, **context):
        context.setdefault("logout_url", settings.logout_url)
        context.setdefault(
            "nav_items",
            _nav_items(request.url.path, bool(context.get("is_owner"))),
        )
        context.setdefault("version", __version__)
        context.setdefault("build_sha", build_sha)
        context.setdefault("build_date", build_date)
        return templates.TemplateResponse(
            request=request, name=name, context=context, status_code=status
        )

    def redirect_with_flash(payload: dict, identity, path: str = "/"):
        response = RedirectResponse(path, status_code=303)
        response.set_cookie(
            FLASH_COOKIE,
            _seal_flash(payload, settings.csrf_secret),
            httponly=True,
            samesite="lax",
            secure=identity.proto == "https",
            path="/",
        )
        return response

    # HTTP status per flash kind, for fetch submissions; the page reads the
    # JSON body either way.
    _KIND_STATUS = {
        "bad_format": 400,
        "invalid_code": 409,  # unknown, expired or already approved
        "target_forbidden": 422,
        "profile_missing": 404,
        "pin_protected": 428,
        "rate_limited": 429,
        "credential": 502,
        "upstream_rate_limited": 429,
        "upstream": 503,
        "mapping_bad_profile": 404,
        "mapping_seeded": 409,
    }

    def json_flash(payload: dict, identity) -> Response:
        """Answer for fetch submissions: success carries the flash cookie, the
        page reloads for the banner; errors are bodyless status codes — the
        page builds its own message."""
        context = _flash_context(payload)
        status = _KIND_STATUS.get(payload.get("kind", ""), 200)
        if context["severity"] != "success":
            return Response(status_code=status)
        response = JSONResponse({"ok": True}, status_code=status)
        # Banner survives the reload the page performs next.
        response.set_cookie(
            FLASH_COOKIE,
            _seal_flash(payload, settings.csrf_secret),
            httponly=True,
            samesite="lax",
            secure=identity.proto == "https",
            path="/",
        )
        return response

    @app.exception_handler(Forbidden)
    async def on_forbidden(request: Request, exc: Forbidden):
        peer = request.client.host if request.client else "?"
        logger.warning("403: %s (peer %s)", exc.reason, peer)
        return render(request, "forbidden.html", status=403)

    @app.exception_handler(Exception)
    async def on_unexpected(request: Request, _: Exception):
        logger.exception("unhandled error")
        return render(
            request,
            "error.html",
            status=500,
            title="Something went wrong",
            message="Try again in a moment.",
            severity="danger",
        )

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        # AIOStreams' logo; served as SVG regardless of the .ico name.
        return FileResponse(Path(__file__).parent / "static" / "favicon.svg",
                            media_type="image/svg+xml")

    async def _cards_data(identity):
        """Everything the live cards (devices, activity, clients) render.

        Never raises: upstream failure shows up as profile_error/sessions_error
        and the caller decides (index renders the degraded page, /refresh
        answers 503 so the browser keeps the cards it already has).
        """
        profile: Profile | None = None
        snapshot = None
        sessions: list[dict] | None = None
        agents: list[dict] | None = None
        sessions_error = False
        devices_visible = False
        credential_error = False
        is_owner = False
        owner_name = ""
        profile_names: list[str] = []
        profile_error = False
        wanted = identity.user
        is_owner = _is_operator(identity)
        try:
            async with upstream_gate:
                snapshot = await upstream.config_snapshot()
            wanted = _resolve_mapping(identity, snapshot)
            profile = find_profile(snapshot.profiles, wanted)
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
                    async with upstream_gate:
                        raw_agents = await upstream.client_agents()
                    agents = [
                        {
                            "user_agent": a.user_agent,
                            "requests": a.requests,
                            "first_seen_rel": _rel_ms(a.first_seen),
                            "last_seen_rel": _rel_ms(a.last_seen),
                        }
                        for a in raw_agents
                    ]
                except UpstreamError:
                    agents = None
            if profile or is_owner:
                if snapshot.api_key_id:
                    try:
                        async with upstream_gate:
                            raw = await upstream.sessions(snapshot.api_key_id)
                        # Only this user's devices; the key sees the whole config.
                        mine = profile.name.casefold() if profile else ""
                        keep_all = is_owner
                        # Owner sessions: UserId is the hyphenless config UUID, and
                        # their UserName is the config name, which is no profile's
                        # name. Key them to the @default stub for the dropdown.
                        cred_uuid = settings.aio_credential.split(":", 1)[0]
                        owner_user_id = cred_uuid.replace("-", "").casefold()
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
                                "last_active_rel": _rel_iso(s.last_active),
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
            # fix AIO_CREDENTIAL, not wait for AIOStreams to come back.
            credential_error = isinstance(exc, UpstreamRejectedCredential)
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
                "audit_events": [
                    {
                        **event,
                        "when": datetime.fromtimestamp(
                            event["ts"], tz=UTC
                        ).strftime("%Y-%m-%d %H:%M UTC"),
                    }
                    for event in audit.recent(
                        user=None if is_owner else identity.user
                    )
                ],
                "snapshot": snapshot,
                # PUBLIC_URL overrides what AIOStreams reports; else its
                # BASE_URL from the public status endpoint; else AIO_URL.
                "public_url": (
                    settings.public_url
                    or (snapshot.base_url if snapshot else "")
                    or settings.aio_url
                ),
                "missing_users": [
                    {
                        "user": u["user"],
                        "ip": u["ip"],
                        "when": datetime.fromtimestamp(u["last_seen"], tz=UTC).strftime(
                            "%Y-%m-%d %H:%M UTC"
                        ),
                    }
                    for u in mapping.unmatched()[:10]
                ],
            }

    _NO_PROFILE_COOLDOWN = 600.0  # one audit row per user per 10 minutes
    _no_profile_seen: dict[str, float] = {}

    def _page_with_flash(
        request: Request, identity, template: str, status: int = 200, **data
    ) -> Response:
        """Render a page that may show a one-shot flash banner and needs a
        CSRF token (the landing form and the Profiles tab both do)."""
        flash_payload = _open_flash(request, settings.csrf_secret)
        flash_ctx = _flash_context(flash_payload) if flash_payload else None
        token = request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(32)
        response = render(
            request,
            template,
            user=identity.user,
            csrf=token,
            flash=flash_ctx,
            **data,
        )
        if request.cookies.get(CSRF_COOKIE) != token:
            response.set_cookie(
                CSRF_COOKIE,
                token,
                httponly=True,
                samesite="lax",
                secure=identity.proto == "https",
                path="/",
            )
        if flash_payload:
            response.delete_cookie(FLASH_COOKIE, path="/")
        return response

    def _landing_response(request: Request, identity, data: dict) -> Response:
        # Operators know what a missing mapping means; don't audit their visits.
        if data["profile"] is None and not data["profile_error"] and not data["is_owner"]:
            now = time.time()
            last = _no_profile_seen.get(identity.user, 0.0)
            if now - last > _NO_PROFILE_COOLDOWN:
                _no_profile_seen[identity.user] = now
                audit.record(user=identity.user, ip=identity.ip, result="no-profile")
                logger.info(
                    "user=%s ip=%s result=profile-missing", identity.user, identity.ip
                )
        return _page_with_flash(request, identity, "landing.html", **data)

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> Response:
        identity = require_bridge_access(request, settings)
        data = await _cards_data(identity)
        return _landing_response(request, identity, data)

    async def _page(request: Request, template: str, operator_only: bool = False) -> Response:
        identity = require_bridge_access(request, settings)
        data = await _cards_data(identity)
        if data["profile_error"]:
            return render(request, "error.html", title="AIOStreams unreachable",
                          message="The configuration list couldn't load. Try again in a moment.",
                          severity="warning", status=503)
        if operator_only and not data["is_owner"]:
            return render(request, "forbidden.html", status=403)
        return render(request, template, user=identity.user, **data)

    @app.get("/devices", response_class=HTMLResponse)
    async def devices_page(request: Request) -> Response:
        return await _page(request, "devices.html")

    @app.get("/activity", response_class=HTMLResponse)
    async def activity_page(request: Request) -> Response:
        return await _page(request, "activity.html")

    def _configure_url(snapshot) -> str:
        """The signed-in configure URL: uuid + hashed password token (the
        configure app matches stremio/<uuid>/<token>/configure); falls back
        to the bare base when the instance doesn't return the token."""
        base = settings.public_url or snapshot.base_url or settings.aio_url
        uid = snapshot.uuid or settings.aio_credential.split(":", 1)[0]
        return (
            f"{base}/stremio/{uid}/{snapshot.encrypted_password}/configure"
            if snapshot.encrypted_password
            else base
        )

    def _profile_rows(data: dict) -> list[dict]:
        """One row per mapped user. Unmatched users live in the missing
        mappings card instead; profiles nobody maps to are not listed."""
        return [
            {"user": user, "profile": profile}
            for user, profile in sorted(mapping.all().items())
        ]

    def _issues_for(data: dict) -> list[dict]:
        """Config problems with their resolution notes, for the Operator
        tab's issues card. Empty when everything is healthy."""
        if data.get("credential_error"):
            return [{
                "severity": "danger",
                "title": "AIOStreams rejected the credential",
                "note": "The configured AIO_CREDENTIAL (uuid:password) was "
                        "refused. Update it and restart AIOPass; everything "
                        "on this page depends on it.",
            }]
        if data.get("profile_error"):
            return [{
                "severity": "warning",
                "title": "AIOStreams is unreachable",
                "note": "The configuration list couldn't load. Check the "
                        "instance is up and AIO_URL is right, then try again.",
            }]
        snapshot = data.get("snapshot")
        if snapshot is not None and not snapshot.api_key_id:
            return [{
                "severity": "warning",
                "title": "No AIOStreams API key",
                "note": "Device sessions need an API key: open the "
                        "configuration, go to Connect → API keys, add one "
                        "named exactly aiopass and save.",
                "link": _configure_url(snapshot) + "/?page=app",
                "link_text": "open the configuration",
            }]
        return []

    async def _operator_page_data(request: Request, identity) -> dict | Response:
        """Shared pre-work for the operator-only tabs: cards + config issues.
        Upstream failures degrade the page (issues card) instead of erroring."""
        data = await _cards_data(identity)
        if not data["is_owner"]:
            return render(request, "forbidden.html", status=403)
        data["issues"] = _issues_for(data)
        return data

    def _profiles_tab_data(data: dict) -> None:
        """Rows + configure link for the Profiles card — set for the page AND
        its async fragment, so a refresh swap can't empty the table."""
        data["profile_rows"] = _profile_rows(data)
        data["configure_url"] = (
            _configure_url(data["snapshot"])
            if data["snapshot"] is not None
            else (settings.public_url or settings.aio_url)
        )

    @app.get("/profiles", response_class=HTMLResponse)
    async def profiles_page(request: Request) -> Response:
        identity = require_bridge_access(request, settings)
        data = await _operator_page_data(request, identity)
        if isinstance(data, Response):
            return data
        _profiles_tab_data(data)
        return _page_with_flash(request, identity, "profiles.html", **data)

    def _operator_post(request: Request, identity) -> Response | None:
        """Gate for mapping edits: operator group + CSRF, 403 page otherwise."""
        if not _is_operator(identity):
            return render(request, "forbidden.html", status=403)
        return None

    def _request_csrf(request: Request) -> str:
        """The browser's CSRF token, for re-rendering form-bearing fragments
        (the Profiles tab's async refresh must keep the forms working)."""
        return request.cookies.get(CSRF_COOKIE) or ""

    async def _mapping_csrf_ok(request: Request, form) -> bool:
        token = str(form.get("csrf") or "")
        cookie = request.cookies.get(CSRF_COOKIE) or ""
        return bool(token) and bool(cookie) and hmac.compare_digest(token, cookie)

    @app.post("/profiles/add", response_class=HTMLResponse)
    async def profiles_add(request: Request) -> Response:
        identity = require_bridge_access(request, settings)
        denied = _operator_post(request, identity)
        if denied is not None:
            return denied
        form = await request.form()
        if not await _mapping_csrf_ok(request, form):
            logger.warning(
                "403 csrf-mismatch: user=%s ip=%s", identity.user, identity.ip
            )
            return render(request, "error.html", status=403, title="Session expired",
                          message="Open the Profiles page and submit the form again.",
                          severity="warning")
        user = str(form.get("user") or "").strip()
        profile_name = str(form.get("profile") or "").strip()
        if not user or not profile_name:
            return RedirectResponse("/profiles", status_code=303)
        async with upstream_gate:
            try:
                snapshot = await upstream.config_snapshot()
            except UpstreamError:
                return RedirectResponse("/profiles", status_code=303)
        match = find_profile(snapshot.profiles, profile_name)
        if match is None:
            return redirect_with_flash(
                {"kind": "mapping_bad_profile"}, identity, path="/profiles"
            )
        mapping.set(user, match.name, "manual")
        mapping.discard_unmatched(user)
        audit.record(
            user=user, ip=identity.ip, result="mapping-added", profile=match.name
        )
        logger.info(
            "user=%s mapped=%s profile=%s ip=%s result=mapping-added",
            user, identity.user, match.name, identity.ip,
        )
        return redirect_with_flash(
            {"kind": "mapping_added", "profile": user, "device": match.name},
            identity,
            path="/profiles",
        )

    @app.post("/profiles/remove", response_class=HTMLResponse)
    async def profiles_remove(request: Request) -> Response:
        identity = require_bridge_access(request, settings)
        denied = _operator_post(request, identity)
        if denied is not None:
            return denied
        form = await request.form()
        if not await _mapping_csrf_ok(request, form):
            logger.warning(
                "403 csrf-mismatch: user=%s ip=%s", identity.user, identity.ip
            )
            return render(request, "error.html", status=403, title="Session expired",
                          message="Open the Profiles page and submit the form again.",
                          severity="warning")
        user = str(form.get("user") or "").strip()
        if mapping.source(user) == "seed":
            return redirect_with_flash(
                {"kind": "mapping_seeded", "profile": user}, identity,
                path="/profiles",
            )
        if mapping.remove(user):
            audit.record(user=user, ip=identity.ip, result="mapping-removed")
            logger.info(
                "user=%s mapped=%s ip=%s result=mapping-removed", user, identity.user, identity.ip
            )
            return redirect_with_flash(
                {"kind": "mapping_removed", "profile": user}, identity, path="/profiles"
            )
        if mapping.discard_unmatched(user):
            audit.record(user=user, ip=identity.ip, result="unmatched-removed")
            logger.info(
                "user=%s mapped=%s ip=%s result=unmatched-removed", user, identity.user, identity.ip
            )
            return redirect_with_flash(
                {"kind": "unmatched_removed", "profile": user}, identity, path="/profiles"
            )
        return RedirectResponse("/profiles", status_code=303)

    @app.get("/operator", response_class=HTMLResponse)
    async def operator_page(request: Request) -> Response:
        identity = require_bridge_access(request, settings)
        data = await _operator_page_data(request, identity)
        if isinstance(data, Response):
            return data
        snapshot = data["snapshot"]
        if snapshot is not None:
            base = settings.public_url or snapshot.base_url or settings.aio_url
            data["api_info"] = {
                "instance": base,
                "api_key": snapshot.api_key_name,
                "profile_count": len(snapshot.profiles),
                "version": snapshot.version,
                "configure_url": _configure_url(snapshot),
            }
        else:
            data["api_info"] = None
        return render(request, "operator.html", user=identity.user, **data)

    @app.get("/partials/{name}")
    async def partials(request: Request, name: str) -> Response:
        """One live card, for the tabs' periodic async refresh."""
        if name not in {"devices", "activity", "clients", "profiles_tab"}:
            return Response(status_code=404)
        identity = require_bridge_access(request, settings)
        if name in {"clients", "profiles_tab"}:
            data = await _cards_data(identity)
            if data["profile_error"]:
                return Response(status_code=503)
            if not data["is_owner"]:
                return render(request, "forbidden.html", status=403)
            if name == "profiles_tab":
                _profiles_tab_data(data)
            return render(request, f"partials/{name}.html", user=identity.user,
                          csrf=_request_csrf(request), **data)
        data = await _cards_data(identity)
        if data["profile_error"]:
            # Upstream unreachable: the browser keeps the cards it already has.
            return Response(status_code=503)
        return render(request, f"partials/{name}.html", user=identity.user, **data)

    @app.post("/approve")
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
            return json_flash(payload, identity) if wants_json \
                else redirect_with_flash(payload, identity)

        if not per_user.allow(f"user:{identity.user}") or not per_ip.allow(
            f"ip:{identity.ip}"
        ):
            logger.warning("rate limited: user=%s ip=%s", identity.user, identity.ip)
            audit.record(user=identity.user, ip=identity.ip, result="rate-limited")
            if wants_json:
                return json_flash({"kind": "rate_limited"}, identity)
            return render(request, "rate_limited.html", status=429)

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
            return render(
                request,
                "error.html",
                status=403,
                title="Session expired",
                message="Open the home page and submit the form again.",
                severity="warning",
            )

        code = str(form.get("code") or "").strip()
        target_name = str(form.get("target") or "").strip()
        if not CODE_PATTERN.fullmatch(code):
            logger.info(
                "user=%s ip=%s result=bad-format", identity.user, identity.ip
            )
            audit.record(user=identity.user, ip=identity.ip, result="invalid-code")
            return finish({"kind": "bad_format"})

        async with upstream_gate:
            try:
                snapshot = await upstream.config_snapshot()
                wanted = _resolve_mapping(identity, snapshot)
                profile = find_profile(snapshot.profiles, wanted)
                if target_name:
                    # Only an operator (a member of the operator group) may
                    # approve a code for a profile other than their own.
                    if not _is_operator(identity):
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
                        audit.record(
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
                    audit.record(user=identity.user, ip=identity.ip, result="no-profile")
                    return finish({"kind": "profile_missing", "profile": wanted})
                if profile.locked:
                    logger.info(
                        "user=%s profile=%s ip=%s result=profile-locked",
                        identity.user,
                        profile.id,
                        identity.ip,
                    )
                    audit.record(
                        user=identity.user,
                        ip=identity.ip,
                        result="pin-protected",
                        profile=profile.name,
                    )
                    return finish({"kind": "pin_protected"})
                device = await upstream.approve(code, profile.id)
            except UpstreamError as exc:
                payload, result = _failure_flash(exc)
                audit.record(user=identity.user, ip=identity.ip, result=result)
                logger.info(
                    "user=%s ip=%s result=%s detail=%s",
                    identity.user,
                    identity.ip,
                    result,
                    exc,
                )
                return finish(payload)

        device_label = f"{device.app} on {device.name}" if device.app else device.name
        audit.record(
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
            }
        )

    return app
