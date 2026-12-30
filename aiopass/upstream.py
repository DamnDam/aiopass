"""AIOStreams client: the upstream calls aiopass is allowed to make.

All of them are reads plus the approval write to the Quick Connect state;
the configuration itself is never modified. The owner credential is held
here and sent as a Basic header; it is never logged and never rendered.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass

import httpx

OWNER_ID = ""
USER_PATH = "/api/v1/user"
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


@dataclass(frozen=True)
class Device:
    name: str
    app: str
    version: str


@dataclass(frozen=True)
class SessionEntry:
    app: str
    device: str
    profile: str
    last_active: str  # ISO timestamp, as reported
    playing: str  # now-playing title, empty when idle


@dataclass(frozen=True)
class ClientAgent:
    user_agent: str
    first_seen: int  # epoch ms, as reported
    last_seen: int
    requests: int


def find_profile(profiles: list[Profile], wanted: str) -> Profile | None:
    """Match by name (case-insensitive), then by id; the owner (id '') never matches."""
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


class AIOStreamsClient:
    def __init__(
        self,
        base_url: str,
        credential: str,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._auth = "Basic " + base64.b64encode(credential.encode("utf-8")).decode("ascii")
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout),
            headers={"User-Agent": "aiopass/0.1"},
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
        return ConfigSnapshot(profiles=profiles, api_key_id=_api_key_id(user_data))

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
        """Recent device sessions of the whole configuration (needs an API key)."""
        for attempt in (1, 2):
            token = await self._mint_key_token(key_id)
            try:
                response = await self._client.get(
                    SESSIONS_PATH, headers={"X-MediaBrowser-Token": token}
                )
            except httpx.HTTPError as exc:
                raise UpstreamUnavailable(f"sessions call failed: {exc}") from exc
            if response.status_code == 200:
                return self._parse_sessions(response)
            if response.status_code == 401 and attempt == 1:
                self._cached_key_token = None  # key rotated; mint a fresh token once
                continue
            raise UpstreamUnavailable(f"sessions -> HTTP {response.status_code}")
        raise UpstreamUnavailable("sessions call did not answer")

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
                    last_active=str(session.get("LastActivityDate") or ""),
                    playing=str(playing_item.get("Name")) if isinstance(playing_item, dict) else "",
                )
            )
        return entries

    async def client_agents(self) -> list[ClientAgent]:
        """User agents seen on this configuration's stream/catalog requests."""
        try:
            response = await self._client.get(
                CLIENT_AGENTS_PATH, headers={"Authorization": self._auth}
            )
        except httpx.HTTPError as exc:
            raise UpstreamUnavailable(f"client-agents call failed: {exc}") from exc
        if response.status_code == 401:
            raise UpstreamRejectedCredential("AIOStreams rejected the owner credential")
        if response.status_code != 200:
            raise UpstreamUnavailable(
                f"client-agents -> HTTP {response.status_code}"
            )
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

    async def approve(self, code: str, profile_id: str) -> Device:
        """Bind a waiting Quick Connect code to a profile."""
        try:
            response = await self._client.post(
                "/api/v1/jellyfin/quickconnect/approve",
                headers={"Authorization": self._auth},
                json={"code": code, "profile": profile_id},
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
