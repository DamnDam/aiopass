# AIOPass

A small, self-hosted approval bridge for [AIOStreams](https://github.com/Viren070/AIOStreams).

The operator self-hosts AIOStreams and shares profiles with their users — each with its own watch history — but doesn't want to hand out the configuration password, and approving every Quick Connect code by hand doesn't scale. AIOPass is the missing piece: a web page where a user types the **Quick Connect code** shown on their device (Swiftfin, Findroid, Infuse, Kodi, …), and the device signs in to **their own AIOStreams profile**.

Access is gated by **forward auth** on your reverse proxy: AIOPass only serves users whose proxy asserts an identity header and whose groups include the allowed one.

![AIOPass home page](docs/screenshot.png)

## Features

- 🔐 **Forward-auth gating** — AIOPass answers only users your reverse proxy's forward auth asserts (identity header naming a user in `ALLOWED_GROUP`), else 403; no separate login, and nothing to leak.
- 🏠 **Home** — the profile the visitor's devices will get (unmapped users get a warning), the Quick Connect form (the operator may pick a target profile), links to the AIOStreams apps, the **server address to enter in the app**, and the Jellyfin-compatible alternatives.
- 📺 **Devices** — that user's active device sessions (app, device, last active, now playing), filtered to their profile.
- 📋 **Activity** — the audit trail of approval attempts (approved, invalid code, PIN-protected, rate-limited, …). Users see only their own attempts; the operator sees everyone's, with IP addresses. The code is never recorded.
- 🗂️ **Profiles** (operator) — the persisted user ↔ profile mapping: edit it there (add, remove, map an unmatched user from a dropdown, pick each user's configuration). `PROFILE_MAP` only seeds it; a first login matching a profile name (any letter case) is mapped automatically.
- 🛠️ **Operator** (operator) — displays configuration issues (rejected credential, unreachable instance, missing API key — each with its resolution note, per configuration), the **Configurations** card, status, and logs.
- 🧩 **Several AIOStreams instances** — map users to any of a number of named configurations, each with its own URL and credential: [docs/configurations.md](docs/configurations.md).
- 🚚 **Profile migration** — move a profile's watch history, favourites, ratings, playlists and preferences to another profile or another instance: [docs/migrate.md](docs/migrate.md).

## How it works

1. The user opens AIOPass through your reverse proxy. The proxy's forward auth
   authenticates them; AIOPass reads the identity headers the proxy injects.
2. The dashboard shows which AIOStreams profile their devices will use and
   their device list.
3. The user enters the six-digit Quick Connect code from their device.
   AIOPass looks the profile up and asks AIOStreams to approve the code for
   it — the device is signed in with that profile's watch history.

The profile is resolved server-side from the persisted mapping (see the
Profiles tab) — `PROFILE_MAP` seeds it, and a first login matching a profile
name is mapped automatically — or the username if
unmapped, so a user can only approve a code on their own profile. The one
exception is the operator (a member of `OPERATOR_GROUP`), who can pick any
profile from a dropdown in the form to approve someone else's device.

```mermaid
sequenceDiagram
    actor U as user
    participant D as device (TV)
    participant P as reverse proxy (forward auth)
    participant A as AIOPass
    participant S as AIOStreams

    U->>P: open page
    P->>A: authenticated request + identity headers
    U->>A: Quick Connect code (from the device)
    A->>S: GET /api/v1/user (resolve profile)
    A->>S: POST /jellyfin/quickconnect/approve
    S-->>D: approved — device signs in as the profile
    D->>S: polls /jellyfin and picks up the session
```


A concrete reverse-proxy setup (Traefik + Authelia) lives in
[`docs/example-traefik-authelia.md`](docs/example-traefik-authelia.md).

## Installation

### 1. Prepare the AIOStreams side

- **Create one profile per user** (AIOStreams app → **Profiles**), each with
  its own history (`own`) and **no PIN** — forward auth is the gate, and
  AIOPass refuses PIN-protected profiles. Note each profile's **name**; it
  must match the mapping below.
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
(`ghcr.io/damndam/aiopass:0` — follows releases; `:0.2` pins the minor,
`:0.2.0` pins exactly). For building from source instead, use
[`compose.dev.yaml`](compose.dev.yaml). Fill in the placeholders:

- `AIO_URL` — your AIOStreams base URL (public or internal)
- `ALLOWED_GROUP` — the group a user must have
- `OPERATOR_GROUP` — the group whose members get operator powers (Profiles,
  Operator tabs, approve-for-any-profile)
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

The compose file mounts the `aiopass-data` volume at `/data` AIOPass refuses to
start without it.

| Variable | Required | Meaning |
|---|---|---|
| `AIO_URL` | yes | AIOStreams base URL (public or internal; the two endpoints don't care about the Host header) |
| `AIO_CREDENTIAL` / `AIO_CREDENTIAL_FILE` | yes | `uuid:password`; the FILE form takes a secret file |
| `ALLOWED_GROUP` | yes | Group a visitor must have to use the page |
| `OPERATOR_GROUP` | no | Group whose members get operator powers. Unset: no operators |
| `TRUSTED_PROXY_CIDR` | yes | Comma-separated CIDRs of the reverse proxy network; requests from anywhere else are 403 |
| `REMOTE_USER_HEADER` | no | Forward-auth user header(s) to read, comma-separated, first present wins. Default `Remote-User` |
| `REMOTE_GROUPS_HEADER` | no | Forward-auth groups header(s). Default `Remote-Groups` (space- or comma-separated values both parse) |
| `PROFILE_MAP` | no | Seeds the persisted `user=profile-name` mapping in `/data/mapping.db` (edit it in the Profiles tab afterwards; a first login matching a profile name maps itself) |
| `PROFILE_AUTO_MATCH` | no | Default `on`: a first login whose username matches a profile name (any letter case) maps itself automatically. `off` disables that — the operator maps every user from the Profiles tab |
| `LOGOUT_URL` | no | Renders a "Sign out" link in the sidebar pointing at your auth server's logout endpoint, e.g. `https://sso.example.com/logout?rd=https%3A%2F%2Fquickconnect.example.com`. Note the logout ends the auth session everywhere, not just on this page |
| `PUBLIC_URL` | no | Overrides the server address shown on the Home page. By default it's resolved from AIOStreams' own `BASE_URL` (public status endpoint); the last resort is the configured `AIO_URL` |
| `RATE_LIMIT_USER_PER_MINUTE` | no | Per user, default 5 |
| `RATE_LIMIT_IP_PER_MINUTE` | no | Per client IP, default 30 |
| `UPSTREAM_TIMEOUT_SECONDS` | no | Default 30 |
| `SECRET_KEY` | no | Stabilises CSRF tokens across restarts; random per boot otherwise |
| `AIOPASS_UI_LANG` | no | UI language: `auto` (default, follows each browser's Accept-Language) or a locale code, e.g. `fr` |

## Security posture

- Config: AIOPass never writes your configuration — it only reads the profile list and approves codes, and there is no auto-create; profiles are pre-created once by the operator.
- Edge: requests must come from `TRUSTED_PROXY_CIDR` **and** carry an identity header naming a user in `ALLOWED_GROUP`, else 403 (fails closed if the proxy or auth server is misconfigured).
- CSRF: double-submit token (HttpOnly cookie + hidden form field, constant-time compare) on top of the auth session's cookies; one-shot result banners travel in an HMAC-signed flash cookie.
- Rate limits: 5/min per user, 30/min per IP (client IP = `X-Forwarded-For`'s first hop, honoured only from trusted peers), plus a serialised upstream path so bursts can't trip AIOStreams' own 5-req/5-s limiter.
- Logs: `user`, `profile`, `result`, client IP — never the code, never the credential; uvicorn access logs are off so a crafted URL can't leak into them either.
- Container: non-root (`65532`), read-only rootfs, dropped capabilities; dependencies are pinned by the committed `uv.lock` and installed `--frozen`.

## License

The project is licensed under the GNU Affero General Public License
v3.0 or later; the full text is in [`LICENSE`](LICENSE).
