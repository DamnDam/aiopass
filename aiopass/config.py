"""Environment-driven settings; every problem is a fail-fast ConfigError."""

from __future__ import annotations

import ipaddress
import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class ConfigError(RuntimeError):
    """A startup-time configuration problem; the message is operator-facing."""


def _get(env: Mapping[str, str], name: str) -> str:
    return (env or os.environ).get(name, "")


def read_secret_file(path: str, what: str = "secret file") -> str:
    """A secret's file path (Docker-secret style): the file's text, stripped."""
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigError(f"{what} could not be read: {exc}") from exc


def parse_credential(credential: str, what: str = "credential") -> tuple[str, str]:
    """Split 'uuid:password', the basic-auth credential the configure page
    uses; the uuid part may be a configuration alias. `what` names the
    source in errors."""
    uuid, sep, password = credential.partition(":")
    if not sep or not uuid.strip() or not password.strip():
        raise ConfigError(
            f"{what} must be 'uuid:password' (an alias is accepted for uuid)"
        )
    return uuid.strip(), password


def _secret(env: Mapping[str, str], name: str) -> str:
    """Read NAME, or NAME_FILE (a Docker secret). Never logged, never rendered."""
    direct = _get(env, name).strip()
    file_env = _get(env, f"{name}_FILE").strip()
    if direct and file_env:
        raise ConfigError(f"Set {name} or {name}_FILE, not both")
    if file_env:
        return read_secret_file(file_env, f"{name}_FILE")
    if not direct:
        raise ConfigError(f"{name} (or {name}_FILE) is required")
    return direct


def _cidrs(value: str) -> tuple[IPNetwork, ...]:
    out: list[IPNetwork] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except ValueError as exc:
            raise ConfigError(f"TRUSTED_PROXY_CIDR: not a CIDR: {part!r}") from exc
    if not out:
        raise ConfigError("TRUSTED_PROXY_CIDR must list at least one CIDR")
    return tuple(out)


def _profile_map(value: str) -> dict[str, str]:
    """Comma-separated user=profile-name pairs; values must not contain commas."""
    mapping: dict[str, str] = {}
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        user, sep, profile = part.partition("=")
        if not sep or not user.strip() or not profile.strip():
            raise ConfigError(f"PROFILE_MAP: expected user=profile-name, got {part!r}")
        mapping[user.strip()] = profile.strip()
    return mapping


def _int_env(env: Mapping[str, str], name: str, default: int, minimum: int = 1) -> int:
    raw = _get(env, name).strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name}: not a number: {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}")
    return value


def _bool_env(env: Mapping[str, str], name: str, default: bool) -> bool:
    """Boolean env switch: empty keeps the default; 0/false/off/no
    disable (any letter case); anything else is a config error."""
    raw = _get(env, name).strip().lower()
    if not raw:
        return default
    if raw in ("0", "false", "off", "no"):
        return False
    if raw in ("1", "true", "on", "yes"):
        return True
    raise ConfigError(f"{name} must be a boolean (on/off), not {raw!r}")


def _header_names(
    env: Mapping[str, str], name: str, default: str
) -> tuple[str, ...]:
    """Header names to try, first match wins; comma-separated, case-insensitive."""
    raw = _get(env, name).strip()
    names = [part.strip() for part in raw.split(",") if part.strip()]
    return tuple(names) if names else (default,)


@dataclass(frozen=True)
class Settings:
    aio_url: str
    aio_credential: str  # "uuid:password"; never logged, never rendered
    allowed_group: str
    trusted_cidrs: tuple[IPNetwork, ...]
    remote_user_headers: tuple[str, ...]
    remote_groups_headers: tuple[str, ...]
    operator_group: str  # forward-auth group whose members get operator powers
    profile_map: dict[str, str]  # seeds the persisted mapping (mapping.db)
    auto_match: bool  # first login matching a profile name maps automatically
    logout_url: str  # optional auth-server logout link shown in the sidebar
    public_url: str  # optional AIOStreams address shown on the landing page
    user_rate_limit: int  # approvals per user per minute
    ip_rate_limit: int  # requests per client IP per minute
    upstream_timeout: float
    ui_lang: str  # UI language: a locale code or "auto" (Accept-Language)
    csrf_secret: bytes

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = env if env is not None else os.environ

        aio_url = _get(env, "AIO_URL").strip().rstrip("/")
        if not aio_url.startswith(("http://", "https://")):
            raise ConfigError("AIO_URL must be an http(s) URL")

        credential = _secret(env, "AIO_CREDENTIAL")
        parse_credential(credential, "AIO_CREDENTIAL")

        allowed_group = _get(env, "ALLOWED_GROUP").strip()
        if not allowed_group:
            raise ConfigError("ALLOWED_GROUP is required (the auth group name)")

        cidr_env = _get(env, "TRUSTED_PROXY_CIDR").strip()
        if not cidr_env:
            raise ConfigError(
                "TRUSTED_PROXY_CIDR is required (the subnet of the reverse proxy)"
            )

        # A stable secret keeps CSRF tokens valid across restarts; a random one
        # is fine for a single process and merely expires in-flight forms.
        secret_env = _get(env, "SECRET_KEY").strip()
        csrf_secret = secret_env.encode("utf-8") if secret_env else secrets.token_bytes(32)

        return cls(
            aio_url=aio_url,
            aio_credential=credential,
            allowed_group=allowed_group,
            trusted_cidrs=_cidrs(cidr_env),
            remote_user_headers=_header_names(env, "REMOTE_USER_HEADER", "Remote-User"),
            remote_groups_headers=_header_names(
                env, "REMOTE_GROUPS_HEADER", "Remote-Groups"
            ),
            profile_map=_profile_map(_get(env, "PROFILE_MAP")),
            auto_match=_bool_env(env, "PROFILE_AUTO_MATCH", True),
            operator_group=_get(env, "OPERATOR_GROUP").strip(),
            logout_url=_get(env, "LOGOUT_URL").strip(),
            public_url=_get(env, "PUBLIC_URL").strip().rstrip("/"),
            user_rate_limit=_int_env(env, "RATE_LIMIT_USER_PER_MINUTE", 5),
            ip_rate_limit=_int_env(env, "RATE_LIMIT_IP_PER_MINUTE", 30),
            upstream_timeout=_int_env(env, "UPSTREAM_TIMEOUT_SECONDS", 30),
            ui_lang=_get(env, "AIOPASS_UI_LANG").strip() or "auto",
            csrf_secret=csrf_secret,
        )
