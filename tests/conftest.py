"""Shared fixtures: a stubbed AIOStreams upstream and an ASGI test client."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from aiopass.config import Settings
from aiopass.config_store import ConfigStore
from aiopass.main import create_app
from aiopass.upstream import AIOStreamsClient

BASE_ENV = {
    "AIO_URL": "http://upstream.test",
    "AIO_CREDENTIAL": "018f1a2b-3c4d-5e6f-7a8b-9c0d1e2f3a4b:master-s3cret",
    "ALLOWED_GROUP": "family",
    "OPERATOR_GROUP": "admins",
    "TRUSTED_PROXY_CIDR": "127.0.0.1/32,10.0.0.0/8",
    "PROFILE_MAP": "alice=Alice,ada=Samantha",
}

BRIDGE_HEADERS = {"Remote-User": "alice", "Remote-Groups": "family admins"}
NON_OPERATOR_HEADERS = {"Remote-User": "alice", "Remote-Groups": "family"}

APPROVED = (
    200,
    {
        "success": True,
        "data": {
            "approved": True,
            "device": {"name": "Living Room TV", "app": "Swiftfin", "version": "2.1.0"},
        },
    },
)
UNKNOWN_CODE = (
    404,
    {"success": False, "detail": "Unknown, expired or already approved code"},
)
UNKNOWN_PROFILE = (
    400,
    {"success": False, "error": {"code": "BAD_REQUEST", "message": "Unknown profile"}},
)
WRONG_PIN = (
    401,
    {
        "success": False,
        "error": {"code": "UNAUTHORIZED", "message": "Wrong PIN for this profile"},
    },
)
UPSTREAM_LIMIT = (
    429,
    {
        "success": False,
        "error": {"code": "RATE_LIMIT_EXCEEDED", "message": "Rate limit exceeded"},
    },
)

PROFILES: list[dict[str, Any]] = [
    {"id": "", "name": None},  # the owner: no name, never matchable
    {"id": "alice", "name": "Alice"},
    {"id": "bob", "name": "Bob", "lock": "$2b$12$abcdefghijklmnopqrstuv"},
    {"id": "sam", "name": "Samantha"},
]

KEY = {"id": "keyid123", "name": "aiopass", "createdAt": "2026-01-01T00:00:00Z"}

NOW_ISO = datetime.now(UTC).isoformat()
NOW_MS = int(datetime.now(UTC).timestamp() * 1000)

# The owner's UserId is the hyphenless configuration UUID (profileUserId with
# an empty profile id); its UserName is the configuration name, not a profile.
OWNER_USER_ID = "018f1a2b3c4d5e6f7a8b9c0d1e2f3a4b"

SESSIONS: list[dict[str, Any]] = [
    {
        "Id": "s0",
        "UserId": OWNER_USER_ID,
        "UserName": "Damien's Config",
        "Client": "Swiftfin",
        "DeviceName": "Office PC",
        "LastActivityDate": NOW_ISO,
        "NowPlayingItem": None,
    },
    {
        "Id": "s1",
        "UserId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1",
        "UserName": "Alice",
        "Client": "Swiftfin",
        "DeviceName": "Living Room TV",
        "LastActivityDate": NOW_ISO,
        "NowPlayingItem": {"Name": "Some Movie"},
    },
    {
        "Id": "s2",
        "UserId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa2",
        "UserName": "Samantha",
        "Client": "Infuse",
        "DeviceName": "iPad",
        "LastActivityDate": NOW_ISO,
        "NowPlayingItem": None,
    },
]

AGENTS: list[dict[str, Any]] = [
    {
        "userAgent": "Swiftfin/1.0 (Apple TV)",
        "firstSeen": NOW_MS - 60_000,
        "lastSeen": NOW_MS,
        "requests": 12,
    }
]


class UpstreamStub:
    """Records calls and answers like the AIOStreams API does."""

    def __init__(
        self,
        user_status: int = 200,
        api_keys: list[dict[str, Any]] | None = None,
        down: bool = False,
        status_base_url: str | None = "https://aio.example.com",
        status_version: str = "2.42.0",
        profiles: list[dict[str, Any]] | None = None,
        uuid: str = "018f1a2b-3c4d-5e6f-7a8b-9c0d1e2f3a4b",
    ):
        self.calls: list[dict[str, Any]] = []
        self.user_status = user_status
        self.down = down
        self.status_base_url = status_base_url
        self.status_version = status_version
        self.api_keys = [dict(KEY)] if api_keys is None else api_keys
        self.profiles = profiles if profiles is not None else PROFILES
        self.uuid = uuid
        self.approve_by_code: dict[str, tuple[int, dict[str, Any]]] = {
            "111111": APPROVED,
            "222222": UNKNOWN_CODE,
            "333333": UNKNOWN_PROFILE,
            "444444": WRONG_PIN,
            "555555": UPSTREAM_LIMIT,
        }

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(503, text="down")
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except ValueError:
                body = None
        call = {
            "method": request.method,
            "path": request.url.path,
            "url": str(request.url),
            "auth": request.headers.get("authorization"),
            "token": request.headers.get("x-mediabrowser-token"),
            "raw": request.url.params.get("raw"),
            "body": body,
        }
        self.calls.append(call)

        if request.url.path == "/api/v1/status":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "version": self.status_version,
                        "settings": {"baseUrl": self.status_base_url},
                    },
                },
            )
        if request.url.path == "/api/v1/user":
            if self.user_status != 200:
                return httpx.Response(
                    self.user_status,
                    json={"success": False, "error": {"code": "X", "message": "boom"}},
                )
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "encryptedPassword": "enc-t0ken",
                        "userData": {
                            "uuid": self.uuid,
                            "profiles": [dict(p) for p in self.profiles],
                            "jellyfin": {"apiKeys": [dict(k) for k in self.api_keys]},
                        },
                    },
                },
            )
        if request.url.path == "/api/v1/user/client-agents":
            return httpx.Response(200, json={"success": True, "data": [dict(AGENTS[0])]})
        if request.url.path == "/api/v1/jellyfin/api-keys/token":
            if not self.api_keys:
                return httpx.Response(
                    404,
                    json={"success": False, "detail": "Save your configuration to activate this key"},
                )
            return httpx.Response(
                200, json={"success": True, "data": {"token": "key-token-1"}}
            )
        if request.url.path == "/jellyfin/Sessions":
            if call["token"] != "key-token-1":
                return httpx.Response(401, json={"Message": "Unauthorized"})
            if request.url.params.get("ControllableByUserId") is not None:
                # Devices that registered via Capabilities but never streamed.
                return httpx.Response(
                    200, json=[*(dict(s) for s in SESSIONS), dict(IDLE_DEVICES[0])]
                )
            return httpx.Response(200, json=[dict(s) for s in SESSIONS])
        if request.url.path == "/api/v1/jellyfin/quickconnect/approve":
            code = (call["body"] or {}).get("code")
            status, payload = self.approve_by_code.get(code, UNKNOWN_CODE)
            return httpx.Response(status, json=payload)
        return httpx.Response(404, json={"success": False})

    def calls_to(self, path: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["path"] == path]

    def approve_calls(self) -> list[dict[str, Any]]:
        return self.calls_to("/api/v1/jellyfin/quickconnect/approve")

    def mint_calls(self) -> list[dict[str, Any]]:
        return self.calls_to("/api/v1/jellyfin/api-keys/token")


class Peer:
    """ASGI wrapper forcing a fixed peer address (the TCP client as aiopass sees it)."""

    def __init__(self, app: Any, host: str):
        self.app = app
        self.host = host

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            scope = dict(scope, client=(self.host, 51000))
        await self.app(scope, receive, send)


@pytest.fixture
def make_app():
    """Build (app, stub) with a mocked upstream and injectable env.

    audit_path: file for the audit log. Default: memory-only audit, so tests
    never touch the real /data (create_app only demands the mountpoint when
    it builds its own AuditLog).
    """

    def _make(
        env_overrides: dict[str, str] | None = None,
        *,
        audit_path: str | None = None,
        mapping_path: str | None = None,
        configs_path: str | None = None,
        named_configs: dict[str, tuple[str, str, UpstreamStub]] | None = None,
        **stub_kwargs,
    ) -> tuple[Any, UpstreamStub]:
        """named_configs: {name: (url, credential, stub)} — pre-stored named
        configurations; the factory routes clients by credential so a stub
        can serve a second configuration."""
        from aiopass.audit import AuditLog
        from aiopass.mapping import MappingStore

        env = {**BASE_ENV, **(env_overrides or {})}
        stub = UpstreamStub(**stub_kwargs)
        settings = Settings.from_env(env)
        transport = httpx.MockTransport(stub.handler)
        upstream = AIOStreamsClient(
            settings.aio_url,
            settings.aio_credential,
            settings.upstream_timeout,
            transport=transport,
        )
        audit = AuditLog(audit_path) if audit_path else AuditLog(None)
        mapping = MappingStore(mapping_path or ":memory:", seed=settings.profile_map)
        configs = ConfigStore(configs_path or ":memory:")
        named = named_configs or {}
        for name, (url, credential, config_stub) in named.items():
            configs.add(name, url, credential)

        def factory(url: str, credential: str) -> AIOStreamsClient:
            for _url, named_credential, config_stub in named.values():
                if credential == named_credential:
                    return AIOStreamsClient(
                        url, credential, settings.upstream_timeout,
                        transport=httpx.MockTransport(config_stub.handler),
                    )
            return AIOStreamsClient(
                url, credential, settings.upstream_timeout, transport=transport
            )

        app = create_app(
            settings, upstream=upstream, audit=audit, mapping=mapping,
            configs=configs, client_factory=factory,
        )
        return app, stub

    return _make


def client_for(app: Any, peer: str = "127.0.0.1") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=Peer(app, peer)), base_url="http://test"
    )


async def get_csrf(client: httpx.AsyncClient) -> str:
    response = await client.get("/", headers=BRIDGE_HEADERS)
    assert response.status_code == 200
    token = client.cookies.get("aiopass.csrf")
    assert token
    return token

IDLE_DEVICES: list[dict[str, Any]] = [
    {
        # Registered via Capabilities, never streamed: only in the
        # ControllableByUserId listing. Belongs to the Samantha profile.
        "Id": "s3",
        "UserId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa3",
        "UserName": "Samantha",
        "Client": "AIOStreams Android TV",
        "DeviceName": "Family Tablet",
        "LastActivityDate": NOW_ISO,
        "NowPlayingItem": None,
    }
]
