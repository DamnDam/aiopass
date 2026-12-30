"""A fake AIOStreams API for exercising aiopass locally, without Docker.

Run:  uv run python -m tests.stub_upstream            (127.0.0.1:9001)
Then point aiopass at it:  AIO_URL=http://127.0.0.1:9001

- Quick Connect code 111111 approves (Swiftfin on Living Room TV); anything
  else answers "Unknown, expired or already approved code" — the real
  endpoint's answer for a code that is not waiting.
- One API key ("aiopass") is saved, so the dashboard can mint a key token
  and list device sessions.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

PROFILES = [
    {"id": "", "name": None},
    {"id": "alice", "name": "Alice"},
    {"id": "bob", "name": "Bob", "lock": "$2b$12$abcdefghijklmnopqrstuv"},
    {"id": "sam", "name": "Samantha"},
]

API_KEYS = [{"id": "stubkey01", "name": "aiopass", "createdAt": "2026-01-01T00:00:00Z"}]
KEY_TOKEN = "stub-key-token"

NOW = datetime.now(UTC).isoformat()
SESSIONS = [
    {
        # Owner device: UserId is the hyphenless credential UUID ("u:p" -> "u"),
        # UserName is the configuration name.
        "Id": "s0",
        "UserId": "u",
        "UserName": "My Config",
        "Client": "Swiftfin",
        "DeviceName": "Office PC",
        "LastActivityDate": NOW,
        "NowPlayingItem": None,
    },
    {
        "Id": "s1",
        "UserId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1",
        "UserName": "Alice",
        "Client": "Swiftfin",
        "DeviceName": "Living Room TV",
        "LastActivityDate": NOW,
        "NowPlayingItem": {"Name": "Some Movie"},
    },
    {
        "Id": "s2",
        "UserId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa2",
        "UserName": "Samantha",
        "Client": "Infuse",
        "DeviceName": "iPad",
        "LastActivityDate": NOW,
        "NowPlayingItem": None,
    },
]

CODES = {
    "111111": (
        200,
        {
            "success": True,
            "data": {
                "approved": True,
                "device": {
                    "name": "Living Room TV",
                    "app": "Swiftfin",
                    "version": "2.1.0",
                },
            },
        },
    )
}


@app.get("/api/v1/status")
async def status() -> JSONResponse:
    return JSONResponse(
        {
            "success": True,
            "data": {
                "version": "2.42.0",
                "settings": {"baseUrl": "http://localhost:9001"},
            },
        }
    )


@app.get("/api/v1/user")
async def user() -> JSONResponse:
    return JSONResponse(
        {
            "success": True,
            "data": {
                "userData": {
                    "profiles": PROFILES,
                    "jellyfin": {"apiKeys": API_KEYS},
                }
            },
        }
    )


@app.get("/api/v1/user/client-agents")
async def client_agents() -> JSONResponse:
    return JSONResponse(
        {
            "success": True,
            "data": [
                {
                    "userAgent": "Swiftfin/1.0 (Apple TV)",
                    "firstSeen": 1,
                    "lastSeen": 2,
                    "requests": 12,
                }
            ],
        }
    )


@app.post("/api/v1/jellyfin/api-keys/token")
async def api_key_token(request: Request) -> JSONResponse:
    body = await request.json()
    if any(k["id"] == body.get("id") for k in API_KEYS):
        return JSONResponse({"success": True, "data": {"token": KEY_TOKEN}})
    return JSONResponse(
        {"success": False, "detail": "Save your configuration to activate this key"},
        status_code=404,
    )


@app.get("/jellyfin/Sessions")
async def sessions(request: Request) -> JSONResponse:
    if request.headers.get("x-mediabrowser-token") != KEY_TOKEN:
        return JSONResponse({"Message": "Unauthorized"}, status_code=401)
    return JSONResponse(SESSIONS)


@app.post("/api/v1/jellyfin/quickconnect/approve")
async def approve(request: Request) -> JSONResponse:
    body = await request.json()
    status, payload = CODES.get(
        body.get("code"),
        (
            404,
            {"success": False, "detail": "Unknown, expired or already approved code"},
        ),
    )
    return JSONResponse(payload, status_code=status)


if __name__ == "__main__":
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(os.environ.get("PORT", "9001")),
        log_level="warning",
    )
