# AIOPass

A small, self-hosted approval bridge for [AIOStreams](https://github.com/Viren070/AIOStreams).

The operator self-hosts AIOStreams and shares profiles with their users — each with its own watch history — but doesn't want to hand out the configuration password, and approving every Quick Connect code by hand doesn't scale. AIOPass is the missing piece: a web page where a user types the **Quick Connect code** shown on their device (Swiftfin, Findroid, Infuse, Kodi, …), and the device signs in to **their own AIOStreams profile**.

Access is gated by **forward auth** on your reverse proxy: AIOPass only serves users whose proxy asserts an identity header and whose groups include the allowed one.

![AIOPass home page](docs/screenshot.png)

- **Home** — the profile the visitor's devices will get (unmapped users get a warning), the Quick Connect form (the operator may pick a target profile), links to the AIOStreams apps, the **server address to enter in the app**, and the Jellyfin-compatible alternatives.
- **Devices** — that user's active device sessions (app, device, last active, now playing), filtered to their profile.
- **Activity** — the audit trail of approval attempts (approved, invalid code, PIN-protected, rate-limited, …). Users see only their own attempts; the operator sees everyone's, with IP addresses. The code is never recorded.
- **Profiles** (operator) — the persisted user ↔ profile mapping: edit it there (add, remove, map an unmatched user from a dropdown, pick each user's configuration). `PROFILE_MAP` only seeds it; a first login matching a profile name (any letter case) is mapped automatically.
- **Operator** (operator) — displays configuration issues (rejected credential, unreachable instance, missing API key — each with its resolution note, per configuration), the **Configurations** card (named AIOStreams instances users can be mapped to), status, and logs.

## Multiple AIOStreams configurations

The env-defined instance (`AIO_URL` + `AIO_CREDENTIAL`) is always the
**default** configuration. On the Operator tab's **Configurations** card the
operator can add more, each with a name, its own URL (blank: the default
instance's) and its own `uuid:password` — the credential is validated
against the instance before it is stored and never shown again. On the
Profiles tab every user mapping also names a configuration, so a user's
landing page, device sessions and Quick Connect approvals all happen
against *their* instance/profile. Configurations still in use by a mapping
can't be removed until their users are remapped. Named configurations live
in `/data/configs.db` on the same volume.

Operators get a "Viewing configuration" dropdown in the sidebar
(Home/Devices/Activity/Operator; the choice persists in a cookie): view-only —
the cards follow it, each user's stored mapping and pages stay on their own
configuration. An approval submitted while another configuration is viewed
targets that configuration (its profiles fill the target dropdown); otherwise
the operator's own mapping decides. In the sidebar the operator pages are
grouped under their own **Admin** section.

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

## Profile migration CLI

`aiopass/migrate/` is a small operator CLI that moves one AIOStreams
profile's Jellyfin-side data — watch history (played titles and in-progress
positions), favourites, ratings, playback and display preferences, and
playlists — to another profile, optionally on another AIOStreams instance.
It holds the same configuration credential as the container and signs in
through the Jellyfin surface itself; no API key is needed.

```sh
uv run aiopass-migrate export --url https://aio.example \
    --credential-file secrets/aio_credential --profile Alice
uv run aiopass-migrate import --url https://aio2.example \
    --credential-file secrets/aio2_credential --profile Bob \
    aiopass-migrate-Alice-20270102-120000.json
```

`aiopass-migrate` is the console script pyproject installs (`python -m
aiopass.migrate` is the same tool). From a built Docker image, override the
web-server command — the image's default CMD only runs uvicorn. The image
runs as uid 65532, so matching the host's uid keeps the bind mounts
writable; the bundle must go through one, because anything left in the
container dies with it:

```sh
# export: secrets/ mounted read-only, bundle written next to the compose file
docker run --rm --user "$(id -u):$(id -g)" \
    -v "$PWD/secrets:/secrets:ro" -v "$PWD:/w" \
    ghcr.io/damndam/aiopass:0 \
    aiopass-migrate export --url https://aio.example \
    --credential-file /secrets/aio_credential --profile Alice \
    --out /w/aiopass-migrate-Alice.json

# import: the exported bundle read from the same mount
docker run --rm --user "$(id -u):$(id -g)" \
    -v "$PWD/secrets:/secrets:ro" -v "$PWD:/w" \
    ghcr.io/damndam/aiopass:0 \
    aiopass-migrate import --url https://aio2.example \
    --credential-file /secrets/aio2_credential --profile Bob \
    /w/aiopass-migrate-Alice.json
```

`import` takes `--dry-run` (resolve and report, write nothing) and `--clear`
(wipe the target profile's data before applying — destructive). A `clear`
command does that wipe on its own, no bundle needed: watch history,
favourites, ratings, playlists, and the stored preferences go, and
`--dry-run` lists what would go. What no listing exposes — a title rated or
dropped with no watch activity and no favourite row — survives a clear, as
it stays out of a bundle. Every phase shows a
progress bar with a rate and estimate (silent when not on a terminal).
Requests are paced (`--delay`, default 0.5 s) to stay under AIOStreams'
per-IP rate limit, and writes are idempotent, so an interrupted import can
be re-run; playlists are matched by name and replaced rather than duplicated.

Fidelity follows the upstream's routes: a fully played title is stamped with
the import time (only in-progress positions keep their original watch date),
a play count above one normalises to one, and on a series a dislike is the
drop. Favourites are read from their own listing (the history listing only
carries played or in-progress rows; the favourites listing caps at 500), so
favourites with no watch activity export too. A series dropped without any
watch activity is the one shape no listing exposes, so it stays out of the
bundle. Profiles with a PIN are refused — this tool holds no PINs.

## Local development and tests

```sh
uv sync                                          # .venv from uv.lock, project installed editable, dev tools included
uv run pytest -q                                 # behavioural tests, stubbed upstream
uv run python -m tests.stub_upstream             # fake AIOStreams on :9001 (code 111111 approves)
AIO_URL=http://127.0.0.1:9001 AIO_CREDENTIAL=u:p \
ALLOWED_GROUP=family TRUSTED_PROXY_CIDR=127.0.0.0/8 \
uv run uvicorn aiopass.app:app --port 8080
```

`compose.dev.yaml` builds the image from source for container-level testing.

## UI languages

The interface is translated with gettext. English is the source language;
French ships in `aiopass/locales/fr`. Pick a fixed language with
`AIOPASS_UI_LANG=fr`, or keep `auto` so every browser gets its own
language (falling back to English).

To add a language: extract the strings and start a new catalog from the
template (Babel is in the dev dependencies):

```sh
uv run pybabel extract -F babel.cfg --project=aiopass -o aiopass/locales/messages.pot .
uv run pybabel init -D messages -i aiopass/locales/messages.pot -d aiopass/locales -l de
# fill aiopass/locales/de/LC_MESSAGES/messages.po
uv run pybabel compile -D messages -d aiopass/locales
```

After UI changes, re-extract (`pybabel extract` + `pybabel update -D
messages -i aiopass/locales/messages.pot -d aiopass/locales`). The compiled
`.mo` files are not committed — they are build artifacts: the Docker build
compiles them from the committed `.po` files in a build stage, and running
the tests needs one
`uv run pybabel compile -D messages -d aiopass/locales` first.

## Maintainers

The release process and CI workflows (label-gated releases, the reusable
build, PR checks, Dependabot) are documented in
[`docs/release.md`](docs/release.md).

## License

The project is licensed under the GNU Affero General Public License
v3.0 or later; the full text is in [`LICENSE`](LICENSE).
