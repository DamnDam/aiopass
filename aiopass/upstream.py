"""AIOStreams client: the upstream calls aiopass is allowed to make.

All of them are reads plus the approval write to the Quick Connect state;
the configuration itself is never modified. The owner credential is held
here and sent as a Basic header; it is never logged and never rendered.
"""

from __future__ import annotations

import base64
import logging
import time
from dataclasses import dataclass

import httpx

logger = logging.getLogger("aiopass")

OWNER_ID = ""
# PROFILE_MAP value that targets the configuration's own (default) profile.
OWNER_SENTINEL = "@default"
USER_PATH = "/api/v1/user"
STATUS_PATH = "/api/v1/status"  # public, no auth
CLIENT_AGENTS_PATH = "/api/v1/user/client-agents"
API_KEY_TOKEN_PATH = "/api/v1/jellyfin/api-keys/token"
SESSIONS_PATH = "/jellyfin/Sessions"
PREFERRED_KEY_NAME = "aiopass"


class UpstreamError(Exception):
    """Mapped to a page and a log line in main; details stay out of the page."""


class InvalidCode(UpstreamError):
    """Unknown, expired or already approved code."""


class PinProtected(UpstreamError):
    """The profile has a PIN; aiopass does not hold PINs."""


class NoApiKey(UpstreamError):
    """No API key is saved in the configuration, so per-device sessions are unavailable."""


class UpstreamRejectedCredential(UpstreamError):
    """AIOStreams refused the configured owner credential."""


class UpstreamRateLimited(UpstreamError):
    """AIOStreams' own per-IP limiter answered 429."""


class UpstreamUnavailable(UpstreamError):
    """Network failure, 5xx, or a response shape we do not recognise."""


@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    locked: bool


@dataclass(frozen=True)
class ConfigSnapshot:
    profiles: list[Profile]
    api_key_id: str | None
    api_key_name: str = ""  # display name of the aiopass key, when found
    base_url: str = ""  # the operator's public BASE_URL, from the status endpoint
    version: str = ""  # AIOStreams version, for the operator page
    uuid: str = ""  # the configuration's uuid, as stored (empty on older data)
    encrypted_password: str = ""  # URL-safe token for install/configure links


@dataclass(frozen=True)
class Device:
    name: str
    app: str
    version: str


@dataclass(frozen=True)
class ClientAgent:
    user_agent: str
    first_seen: int  # epoch ms, as reported
    last_seen: int
    requests: int


@dataclass(frozen=True)
class SessionEntry:
    app: str
    device: str
    profile: str  # UserName as reported; for the owner this is the config name
    user_id: str  # UserId; the owner's is the hyphenless configuration UUID
    last_active: str  # ISO timestamp, as reported
    playing: str  # now-playing title, empty when idle


def find_profile(profiles: list[Profile], wanted: str) -> Profile | None:
    """Match by name (case-insensitive), then by id.

    The owner (id '') is the configuration's default profile: mappings
    may target it explicitly with the OWNER_SENTINEL ("@default"), but a
    name lookup never lands on it by accident.
    """
    if wanted == OWNER_SENTINEL:
        return next((p for p in profiles if p.id == OWNER_ID), None)
    needle = wanted.casefold()
    for profile in profiles:
        if profile.id != OWNER_ID and profile.name.casefold() == needle:
            return profile
    for profile in profiles:
        if profile.id != OWNER_ID and profile.id == wanted:
            return profile
    return None


def _error_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, str):
            return detail
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"]
    return ""


def _api_key_id(user_data: dict) -> str | None:
    """The key named "aiopass", or the only saved key; ambiguous lists need a name."""
    keys = (user_data.get("jellyfin") or {}).get("apiKeys") or []
    named = [k for k in keys if isinstance(k, dict) and k.get("id")]
    for key in named:
        if key.get("name") == PREFERRED_KEY_NAME:
            return str(key["id"])
    return str(named[0]["id"]) if len(named) == 1 else None


def _api_key_name(user_data: dict) -> str:
    """Display name of the key _api_key_id picked, '' when there is none."""
    keys = (user_data.get("jellyfin") or {}).get("apiKeys") or []
    named = [k for k in keys if isinstance(k, dict) and k.get("id")]
    for key in named:
        if key.get("name") == PREFERRED_KEY_NAME:
            return str(key.get("name") or PREFERRED_KEY_NAME)
    return str(named[0].get("name") or "") if len(named) == 1 else ""


class AIOStreamsClient:
    def __init__(
        self,
        base_url: str,
        credential: str,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._auth = "Basic " + base64.b64encode(credential.encode("utf-8")).decode("ascii")
        self._status_cached: tuple[str, str] | None = None
        self._status_at = 0.0
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout),
            headers={"User-Agent": "AIOPass/0.1"},
            transport=transport,
        )
        self._cached_key_token: str | None = None  # minted lazily, cached until it 401s

    async def aclose(self) -> None:
        await self._client.aclose()

    async def config_snapshot(self) -> ConfigSnapshot:
        """The stored configuration: its profiles and, if one exists, an API key id."""
        try:
            response = await self._client.get(
                USER_PATH,
                params={"raw": "true"},
                headers={"Authorization": self._auth},
            )
        except httpx.HTTPError as exc:
            raise UpstreamUnavailable(f"GET /api/v1/user failed: {exc}") from exc

        if response.status_code == 401:
            raise UpstreamRejectedCredential("AIOStreams rejected the owner credential")
        if response.status_code != 200:
            raise UpstreamUnavailable(f"GET /api/v1/user -> HTTP {response.status_code}")

        try:
            body = response.json()
            user_data = body["data"]["userData"]
            if not isinstance(user_data, dict):
                raise TypeError("userData is not an object")
            raw_profiles = user_data.get("profiles") or []
            if not isinstance(raw_profiles, list):
                raise TypeError("profiles is not a list")
        except (KeyError, TypeError, ValueError) as exc:
            raise UpstreamUnavailable(f"unexpected GET /user body: {exc!r}") from exc
        encrypted_password = str(body["data"].get("encryptedPassword") or "")

        profiles: list[Profile] = []
        for entry in raw_profiles:
            if not isinstance(entry, dict):
                continue
            profiles.append(
                Profile(
                    id=str(entry.get("id", "")),
                    name=str(entry.get("name") or ""),
                    locked=bool(entry.get("lock")),
                )
            )
        base_url, version = await self._status_info()
        return ConfigSnapshot(
            profiles=profiles,
            api_key_id=_api_key_id(user_data),
            api_key_name=_api_key_name(user_data),
            base_url=base_url,
            version=version,
            uuid=str(user_data.get("uuid") or ""),
            encrypted_password=encrypted_password,
        )

    async def _status_info(self) -> tuple[str, str]:
        """The public base URL and version from GET /api/v1/status — a public
        endpoint (no auth), cached so page loads don't double upstream calls."""
        if self._status_cached and time.monotonic() - self._status_at < 300:
            return self._status_cached
        base_url = version = ""
        try:
            response = await self._client.get(STATUS_PATH)
            if response.status_code == 200:
                data = response.json().get("data") or {}
                version = str(data.get("version") or "")
                base_url = str((data.get("settings") or {}).get("baseUrl") or "")
        except (httpx.HTTPError, ValueError):
            pass  # cosmetic info only: fall back to the configured AIO_URL
        self._status_cached = (base_url, version)
        self._status_at = time.monotonic()
        return self._status_cached

    async def _mint_key_token(self, key_id: str) -> str:
        if self._cached_key_token:
            return self._cached_key_token
        try:
            response = await self._client.post(
                API_KEY_TOKEN_PATH,
                headers={"Authorization": self._auth},
                json={"id": key_id},
            )
        except httpx.HTTPError as exc:
            raise UpstreamUnavailable(f"api-keys/token call failed: {exc}") from exc
        if response.status_code == 200:
            try:
                self._cached_key_token = str(response.json()["data"]["token"])
                return self._cached_key_token
            except (KeyError, TypeError, ValueError) as exc:
                raise UpstreamUnavailable(f"unexpected api-keys/token body: {exc!r}") from exc
        if response.status_code == 401:
            raise UpstreamRejectedCredential("AIOStreams rejected the owner credential")
        raise UpstreamUnavailable(
            f"api-keys/token -> HTTP {response.status_code}: {_error_detail(response)}"
        )

    async def sessions(self, key_id: str) -> list[SessionEntry]:
        """Recent device sessions of the whole configuration (needs an API key).

        Mirrors what the AIOStreams configure page shows: the plain Sessions
        list only covers devices with watch rows (they streamed something),
        while the ControllableByUserId variant also returns devices that merely
        registered themselves via /Sessions/Capabilities. Merging both gives
        every signed-in device, keeping real activity times where they exist.
        """
        for attempt in (1, 2):
            token = await self._mint_key_token(key_id)
            headers = {"X-MediaBrowser-Token": token}
            try:
                streamed = await self._client.get(SESSIONS_PATH, headers=headers)
                registered = await self._client.get(
                    SESSIONS_PATH, params={"ControllableByUserId": "1"}, headers=headers
                )
            except httpx.HTTPError as exc:
                raise UpstreamUnavailable(f"sessions call failed: {exc}") from exc
            if streamed.status_code == 401 and attempt == 1:
                self._cached_key_token = None  # key rotated; mint a fresh token once
                continue
            if streamed.status_code != 200 or registered.status_code != 200:
                raise UpstreamUnavailable(
                    f"sessions -> HTTP {streamed.status_code}/{registered.status_code}"
                )
            streamed_rows = self._parse_sessions(streamed)
            registered_rows = self._parse_sessions(registered)
            merged = self._merge_sessions(streamed_rows, registered_rows)
            logger.info(
                "sessions merged: streamed=%d registered=%d total=%d",
                len(streamed_rows),
                len(registered_rows),
                len(merged),
            )
            return merged
        raise UpstreamUnavailable("sessions call did not answer")

    async def client_agents(self) -> list[ClientAgent]:
        """User agents ever seen on this configuration's stream/catalog requests.

        The durable device record: watch sessions are pruned after hours, and
        device tokens are stateless, so this is all AIOStreams retains.
        """
        try:
            response = await self._client.get(
                CLIENT_AGENTS_PATH, headers={"Authorization": self._auth}
            )
        except httpx.HTTPError as exc:
            raise UpstreamUnavailable(f"client-agents call failed: {exc}") from exc
        if response.status_code == 401:
            raise UpstreamRejectedCredential("AIOStreams rejected the owner credential")
        if response.status_code != 200:
            raise UpstreamUnavailable(f"client-agents -> HTTP {response.status_code}")
        try:
            body = response.json()
            raw = body["data"]
            if not isinstance(raw, list):
                raise TypeError("client agents is not a list")
        except (KeyError, TypeError, ValueError) as exc:
            raise UpstreamUnavailable(f"unexpected client-agents body: {exc!r}") from exc
        agents: list[ClientAgent] = []
        for agent in raw:
            if not isinstance(agent, dict):
                continue
            agents.append(
                ClientAgent(
                    user_agent=str(agent.get("userAgent") or "?"),
                    first_seen=int(agent.get("firstSeen") or 0),
                    last_seen=int(agent.get("lastSeen") or 0),
                    requests=int(agent.get("requests") or 0),
                )
            )
        return agents

    @staticmethod
    def _merge_sessions(
        streamed: list[SessionEntry], registered: list[SessionEntry]
    ) -> list[SessionEntry]:
        """Watch rows win (accurate times and now-playing); registry fills the rest."""

        def key(entry: SessionEntry) -> tuple[str, str, str]:
            return (entry.app, entry.device, entry.user_id)

        merged = {key(entry): entry for entry in registered}
        merged.update({key(entry): entry for entry in streamed})
        return list(merged.values())

    @staticmethod
    def _parse_sessions(response: httpx.Response) -> list[SessionEntry]:
        try:
            body = response.json()
            if not isinstance(body, list):
                raise TypeError("sessions is not a list")
        except (TypeError, ValueError) as exc:
            raise UpstreamUnavailable(f"unexpected sessions body: {exc!r}") from exc
        entries: list[SessionEntry] = []
        for session in body:
            if not isinstance(session, dict):
                continue
            playing_item = session.get("NowPlayingItem")
            entries.append(
                SessionEntry(
                    app=str(session.get("Client") or "unknown app"),
                    device=str(session.get("DeviceName") or "unknown device"),
                    profile=str(session.get("UserName") or "?"),
                    user_id=str(session.get("UserId") or ""),
                    last_active=str(session.get("LastActivityDate") or ""),
                    playing=str(playing_item.get("Name")) if isinstance(playing_item, dict) else "",
                )
            )
        return entries

    async def approve(self, code: str, profile_id: str) -> Device:
        """Bind a waiting Quick Connect code to a profile.

        The owner profile (id '') must send no profile field at all: upstream
        treats "absent" as the owner and its schema rejects the empty string.
        """
        body: dict[str, str] = {"code": code}
        if profile_id:
            body["profile"] = profile_id
        try:
            response = await self._client.post(
                "/api/v1/jellyfin/quickconnect/approve",
                headers={"Authorization": self._auth},
                json=body,
            )
        except httpx.HTTPError as exc:
            raise UpstreamUnavailable(f"approve call failed: {exc}") from exc

        if response.status_code == 200:
            try:
                device = response.json()["data"]["device"]
                return Device(
                    name=str(device.get("name") or "unknown device"),
                    app=str(device.get("app") or "unknown app"),
                    version=str(device.get("version") or ""),
                )
            except (KeyError, TypeError, ValueError):
                return Device(name="unknown device", app="", version="")

        detail = _error_detail(response)
        lowered = detail.casefold()
        if response.status_code == 404:
            raise InvalidCode(detail or "unknown, expired or already approved code")
        if response.status_code == 429:
            raise UpstreamRateLimited(detail or "rate limited")
        if response.status_code == 401:
            if "pin" in lowered:
                raise PinProtected(detail or "profile is PIN-protected")
            raise UpstreamRejectedCredential(detail or "credential rejected")
        if response.status_code == 400 and "unknown profile" in lowered:
            raise UpstreamUnavailable(detail or "unknown profile")
        raise UpstreamUnavailable(f"approve -> HTTP {response.status_code}: {detail}")
