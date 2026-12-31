"""Signed one-shot flash banners, and the CSRF cookie they pair with.

Flash payloads travel in an HMAC-sealed JSON cookie and turn into a banner
on the next page render. Fetch submissions render their banner text from
the page itself and only need a status code from us; successes still carry
the flash cookie for the reload the page performs next.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

from fastapi import Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from .authz import Identity
from .upstream import (
    InvalidCode,
    PinProtected,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejectedCredential,
)

CSRF_COOKIE = "aiopass.csrf"
FLASH_COOKIE = "aiopass.flash"


def seal_flash(payload: dict, secret: bytes) -> str:
    blob = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    tag = hmac.new(secret, blob.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{blob}.{tag}"


def open_flash(request: Request, secret: bytes) -> dict | None:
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


def flash_context(payload: dict) -> dict:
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
    if kind == "config_added":
        return {
            "severity": "success",
            "text": f"Configuration {profile or ''} added.",
        }
    if kind == "config_removed":
        return {
            "severity": "success",
            "text": f"Configuration {profile or ''} removed.",
        }
    if kind == "config_mapped":
        return {
            "severity": "success",
            "text": f"{profile or 'The user'} now uses the {device or 'default'} configuration.",
        }
    if kind == "config_in_use":
        return {
            "severity": "warning",
            "text": f"“{profile or 'That configuration'}” still has mapped users. "
            "Remove those mappings on the Profiles tab first.",
        }
    if kind == "config_duplicate":
        return {
            "severity": "warning",
            "text": f"A configuration named “{profile or ''}” already exists.",
        }
    if kind == "config_profile_missing":
        return {
            "severity": "warning",
            "text": f"“{device or 'That configuration'}” doesn't have a "
            f"“{profile or ''}” profile. Remove the mapping and add it again "
            "on that configuration.",
        }
    if kind == "config_unreachable":
        return {
            "severity": "warning",
            "text": "The configuration didn't answer. Check its URL and that the "
            "instance is up, then try again.",
        }
    if kind == "config_bad_credential":
        return {
            "severity": "danger",
            "text": "AIOStreams rejected that uuid:password. Check the credential "
            "and try again.",
        }
    if kind == "config_bad_name":
        return {
            "severity": "danger",
            "text": "Use a name of letters, digits, spaces, dots, dashes or "
            "underscores — “default” is reserved.",
        }
    if kind == "config_bad_url":
        return {
            "severity": "danger",
            "text": "The URL must start with http:// or https://.",
        }
    if kind == "config_bad_credential_format":
        return {
            "severity": "danger",
            "text": "The credential must be uuid:password.",
        }
    return {
        "severity": "danger",
        "text": "The bridge couldn't complete the request. Try again in a moment; "
        "if it keeps failing, tell the operator.",
    }


# HTTP status per flash kind, for fetch submissions; the page reads the
# JSON body either way.
FLASH_STATUS = {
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
    "config_in_use": 409,
    "config_duplicate": 409,
    "config_profile_missing": 404,
    "config_unreachable": 503,
    "config_bad_credential": 502,
    "config_bad_name": 400,
    "config_bad_url": 400,
    "config_bad_credential_format": 400,
}


def redirect_with_flash(
    payload: dict, identity: Identity, secret: bytes, path: str = "/"
) -> Response:
    response = RedirectResponse(path, status_code=303)
    response.set_cookie(
        FLASH_COOKIE,
        seal_flash(payload, secret),
        httponly=True,
        samesite="lax",
        secure=identity.proto == "https",
        path="/",
    )
    return response


def json_flash(payload: dict, identity: Identity, secret: bytes) -> Response:
    """Answer for fetch submissions: success carries the flash cookie, the
    page reloads for the banner; errors are bodyless status codes — the
    page builds its own message."""
    context = flash_context(payload)
    status = FLASH_STATUS.get(payload.get("kind", ""), 200)
    if context["severity"] != "success":
        return Response(status_code=status)
    response = JSONResponse({"ok": True}, status_code=status)
    # Banner survives the reload the page performs next.
    response.set_cookie(
        FLASH_COOKIE,
        seal_flash(payload, secret),
        httponly=True,
        samesite="lax",
        secure=identity.proto == "https",
        path="/",
    )
    return response


def request_csrf(request: Request) -> str:
    """The browser's CSRF token, for re-rendering form-bearing fragments
    (the Profiles tab's async refresh must keep the forms working)."""
    return request.cookies.get(CSRF_COOKIE) or ""


def csrf_ok(request: Request, form) -> bool:
    """The submitted CSRF token matches the browser's cookie."""
    token = str(form.get("csrf") or "")
    cookie = request.cookies.get(CSRF_COOKIE) or ""
    return bool(token) and bool(cookie) and hmac.compare_digest(token, cookie)


def failure_flash(exc: UpstreamError) -> tuple[dict, str]:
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
