"""Edge checks: trusted source, forward-auth identity, group membership."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass

from starlette.requests import Request

from .config import Settings


@dataclass(frozen=True)
class Identity:
    user: str
    groups: frozenset[str]
    ip: str  # the client IP: the peer, or X-Forwarded-For's first hop behind the proxy
    proto: str  # "https" when the trusted proxy said so; drives the cookie Secure flag
    via_proxy: bool


class Forbidden(Exception):
    """The request was refused at the edge; the reason goes to logs, not the page."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _split_groups(raw: str) -> frozenset[str]:
    # Auth servers have used space- and comma-separated group lists; accept both.
    return frozenset(g for g in raw.replace(",", " ").split() if g)


def _first_header(request: Request, names: tuple[str, ...]) -> str:
    for name in names:
        value = request.headers.get(name, "")
        if value:
            return value
    return ""


def resolve_identity(request: Request, settings: Settings) -> Identity:
    """Derive who is asking and from where, honouring XFF only from trusted peers."""
    peer_raw = request.client.host if request.client else ""
    try:
        peer = ipaddress.ip_address(peer_raw)
    except ValueError as exc:
        raise Forbidden("request has no client address") from exc

    via_proxy = any(peer in cidr for cidr in settings.trusted_cidrs)
    if via_proxy:
        first = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        try:
            client = ipaddress.ip_address(first)
        except ValueError:
            client = peer
        proto = request.headers.get("x-forwarded-proto", "http").split(",")[0].strip().lower()
    else:
        client = peer
        proto = "http"

    return Identity(
        user=_first_header(request, settings.remote_user_headers).strip(),
        groups=_split_groups(_first_header(request, settings.remote_groups_headers)),
        ip=str(client),
        proto=proto,
        via_proxy=via_proxy,
    )


def is_operator(identity: Identity, settings: Settings) -> bool:
    """Operators are named by the forward-auth group, not by profile."""
    return bool(settings.operator_group) and settings.operator_group in identity.groups


def require_bridge_access(request: Request, settings: Settings) -> Identity:
    """All of GET / and POST /approve must pass every gate."""
    identity = resolve_identity(request, settings)
    if not identity.via_proxy:
        raise Forbidden(f"untrusted source {identity.ip} (not in TRUSTED_PROXY_CIDR)")
    if not identity.user:
        raise Forbidden("missing identity headers")
    if settings.allowed_group not in identity.groups:
        raise Forbidden(f"user {identity.user} lacks group {settings.allowed_group}")
    return identity
