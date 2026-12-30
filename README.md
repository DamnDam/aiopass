# AIOPass

A small, self-hosted approval bridge for [AIOStreams](https://github.com/Viren070/AIOStreams).

The operator self-hosts AIOStreams and shares profiles with their users — each with its own watch history — but doesn't want to hand out the configuration password, and approving every Quick Connect code by hand doesn't scale. AIOPass is the missing piece: a web page where a user types the **Quick Connect code** shown on their device (Swiftfin, Findroid, Infuse, Kodi, …), and the device signs in to **their own AIOStreams profile**.

Access is gated by **forward auth** on your reverse proxy: AIOPass only serves users whose proxy asserts an identity header and whose groups include the allowed one.

**Design:** every user profile is **pre-created once** in the AIOStreams configure page. AIOPass only ever issues two upstream calls — list profiles and approve a code — so it **never writes your configuration**. There is no auto-create; an unmapped user gets a page telling them to ask the operator.

```
device (TV) ── Quick Connect code ──▶ user's browser
      ▲                                │ code + CSRF
      │ polls                          ▼  (forward auth first)
   /jellyfin ◀── approve as profile ── AIOPass ──▶ AIOStreams /api/v1
```

## How it works

1. The user opens AIOPass through your reverse proxy. The proxy's forward auth
   authenticates them; AIOPass reads the identity headers the proxy injects.
2. The dashboard shows which AIOStreams profile their devices will use
   (resolved from `PROFILE_MAP` or their username) and their device list.
3. The user enters the six-digit Quick Connect code from their device.
   AIOPass looks the profile up and asks AIOStreams to approve the code for
   it — the device is signed in with that profile's watch history.

A concrete reverse-proxy setup (Traefik + Authelia) lives in
[`docs/example-traefik-authelia.md`](docs/example-traefik-authelia.md); everything else here is proxy-agnostic.

## Installation

### 1. Prepare the AIOStreams side

- **Create one profile per user** (AIOStreams app → **Profiles**), each with
  its own history (`own`) and **no PIN** — forward auth is the gate, and
  AIOPass refuses PIN-protected profiles. Note each profile's **name**; it
  must match the mapping below. The configuration's own profile is reachable
  only via an explicit `@default` mapping; think twice, it sees everything.
- **Create an API key** (Connect → **API keys**) named exactly `aiopass`.
  Without it the dashboard can't list devices; it's optional otherwise.
- **Copy the configuration UUID** (configure page → Configuration) and note
  the configuration password.

### 2. Store the credential

Create the secret file next to your compose file:

```sh
mkdir -p secrets
echo -n '<uuid>:<password>' > secrets/aio_credential   # one line, no trailing newline
chmod 600 secrets/aio_credential
```

Everything the AIOStreams configure page can do, this credential can do —
treat it accordingly. Rotating the AIOStreams password means rotating this
file too (and restarting the container).

### 3. Deploy

```sh
docker compose up -d
```

The default [`compose.yaml`](compose.yaml) **pulls the published image**
(`ghcr.io/damndam/aiopass:1` — follows releases; `:1.0` pins the minor,
`:1.0.0` pins exactly). For building from source instead, use
[`compose.dev.yaml`](compose.dev.yaml). Fill in the placeholders:

- `AIO_URL` — your AIOStreams base URL (public or internal)
- `ALLOWED_GROUP` — the group a user must have
- `TRUSTED_PROXY_CIDR` — the subnet of the reverse-proxy network

To receive a new version later: `docker compose pull aiopass && docker
compose up -d aiopass`.

### 4. Wire the proxy

Whatever terminates TLS must:

- run forward auth in front of AIOPass and **forward the two identity
  headers** AIOPass reads (configurable — `REMOTE_USER_HEADER`,
  `REMOTE_GROUPS_HEADER`; names depend on your auth server);
- place AIOPass on a network whose addresses you put in
  `TRUSTED_PROXY_CIDR` — that is what makes the identity headers trustworthy;
- optionally route `/healthz` without forward auth for uptime checks.

Verify: open the page while logged in to your auth server → you should see
the dashboard; log out (or use a group-less user) → 403.

## Configuration

| Variable | Required | Meaning |
|---|---|---|
| `AIO_URL` | yes | AIOStreams base URL (public or internal; the two endpoints don't care about the Host header) |
| `AIO_CREDENTIAL` / `AIO_CREDENTIAL_FILE` | yes | `uuid:password`; the FILE form takes a secret file |
| `ALLOWED_GROUP` | yes | Group a visitor must have to use the page |
| `TRUSTED_PROXY_CIDR` | yes | Comma-separated CIDRs of the reverse proxy network; requests from anywhere else are 403 |
| `REMOTE_USER_HEADER` | no | Forward-auth user header(s) to read, comma-separated, first present wins. Default `Remote-User` |
| `REMOTE_GROUPS_HEADER` | no | Forward-auth groups header(s). Default `Remote-Groups` (space- or comma-separated values both parse) |
| `PROFILE_MAP` | no | Comma-separated `user=profile-name` overrides; default is username = profile name (case-insensitive). The special value `@default` targets the configuration's own profile — that user sees everything and acts with the config's rights, so use it deliberately |
| `LOGOUT_URL` | no | Renders a "Sign out" button in the navbar pointing at your auth server's logout endpoint, e.g. `https://sso.example.com/logout?rd=https%3A%2F%2Fquickconnect.example.com`. Note the logout ends the auth session everywhere, not just on this page |
| `RATE_LIMIT_USER_PER_MINUTE` | no | Per user, default 5 |
| `RATE_LIMIT_IP_PER_MINUTE` | no | Per client IP, default 30 |
| `UPSTREAM_TIMEOUT_SECONDS` | no | Default 30 |
| `SECRET_KEY` | no | Stabilises CSRF tokens across restarts; random per boot otherwise |

## The page

`GET /` renders a dashboard (Jinja2 templates + Bootstrap from the jsDelivr CDN — the visitor's browser needs internet access; self-host the stylesheet and edit `aiopass/templates/base.html` if yours shouldn't):

- **Your profile** — checks the visitor's identity against `PROFILE_MAP`/their username on every load. Mapped: shows the profile a new device will get. Unmapped: a warning naming the account to map — other profiles' names are never shown.
- **Add a device** — the Quick Connect form.
- **Devices** — that user's active device sessions (app, device, last active, now playing), filtered to their profile. Requires the `aiopass` API key from installation step 1; without it the card shows a helper message only — no configuration-wide data is shown. A visitor without a mapped profile sees no Devices card at all. A user mapped to `@default` sees every device plus a profile dropdown to filter by, plus the durable recent-clients list (AIOStreams keeps device sessions only while they're recent).

There is deliberately **no "sign out all devices" button**: device tokens are stateless, and the only per-profile revocation lever is a lasting PIN change, which would break PIN-less profiles. Signing devices out means changing the configuration password (signs out everything, AIOPass included).

## How approval works

`POST /approve` → code validated as six digits → profile resolved from `PROFILE_MAP`/the identity header **by name or id, never from the form** → `GET /api/v1/user` matches the profile → `POST /api/v1/jellyfin/quickconnect/approve` binds the code to that profile's id. A 404 from AIOStreams ("Unknown, expired or already approved code") renders as a clear error page; nothing is created, and the code is never echoed or logged.

## Security posture

- Edge: requests must come from `TRUSTED_PROXY_CIDR` **and** carry an identity header naming a user in `ALLOWED_GROUP`, else 403 (fails closed if the proxy or auth server is misconfigured).
- CSRF: double-submit token (HttpOnly cookie + hidden form field, constant-time compare) on top of the auth session's cookies; one-shot result banners travel in an HMAC-signed flash cookie.
- Rate limits: 5/min per user, 30/min per IP (client IP = `X-Forwarded-For`'s first hop, honoured only from trusted peers), plus a serialised upstream path so bursts can't trip AIOStreams' own 5-req/5-s limiter.
- Logs: `user`, `profile`, `result`, client IP — never the code, never the credential; uvicorn access logs are off so a crafted URL can't leak into them either.
- Container: non-root (`65532`), read-only rootfs, dropped capabilities; dependencies are pinned by the committed `uv.lock` and installed `--frozen`.

## Local development and tests

```sh
uv sync                                          # .venv from uv.lock, dev tools included
uv run pytest -q                                 # behavioural tests, stubbed upstream
uv run python -m tests.stub_upstream             # fake AIOStreams on :9001 (code 111111 approves)
AIO_URL=http://127.0.0.1:9001 AIO_CREDENTIAL=u:p \
ALLOWED_GROUP=family TRUSTED_PROXY_CIDR=127.0.0.0/8 \
uv run uvicorn aiopass.app:app --port 8080
```

`compose.dev.yaml` builds the image from source for container-level testing.

## Operator acceptance checklist

1. Allowed user + valid code → device signed in as their profile, own history. *(live)*
2. User outside `ALLOWED_GROUP` → 403; request without identity headers → 403. *(covered by tests)*
3. Invalid/expired code → clear error page, no side effects. *(covered by tests)*
4. Six attempts in a minute → 429. *(covered by tests)*
5. Saving your AIOStreams configuration keeps existing devices signed in (AIOStreams doesn't invalidate device tokens on save — verify once live).
6. First-time user without a profile → error page; create their profile in AIOStreams, they retry.

*(live)* items need your instance; the rest are verified by the test suite.
