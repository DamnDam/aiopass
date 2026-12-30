# AIOPass

A web page where a family member types the **Quick Connect code** shown on their device (Swiftfin, Findroid, Infuse, Kodi, …), and that device signs in to **their own AIOStreams profile** — without the operator sharing the configuration password or approving codes by hand.

Access is gated by **forward auth** on your reverse proxy: AIOPass only serves users whose proxy asserts an identity header and whose groups include the allowed one.

**Design:** every family profile is **pre-created once** in the AIOStreams configure page. AIOPass only ever issues two upstream calls — list profiles and approve a code — so it **never writes your configuration**. There is no auto-create; an unmapped user gets a page telling them to ask the operator.

```
device (TV) ── Quick Connect code ──▶ person's browser
      ▲                                │ code + CSRF
      │ polls                          ▼  (forward auth first)
   /jellyfin ◀── approve as profile ── AIOPass ──▶ AIOStreams /api/v1
```

A concrete reverse-proxy setup (Traefik + Authelia) lives in
[`docs/example-traefik-authelia.md`](docs/example-traefik-authelia.md); everything else here is proxy-agnostic.

Prebuilt images are published to `ghcr.io/damndam/aiopass` on every push to
`master` (`:master`, `:sha-<short>`) and on releases (`:1.0.0`, `:latest`);
pull one instead of building if you prefer. The current release is **1.0.0**:

```yaml
    image: ghcr.io/damndam/aiopass:master   # replaces the build: section
```

## Setup

1. **Create the profiles.** AIOStreams app → **Profiles**: one per family member, each with its own history (`own`) and **no PIN** (forward auth is the gate; AIOPass refuses PIN-protected profiles). Note each profile's **name** — it must match the mapping below. The configuration's own profile is reachable only by an explicit `@default` mapping; think twice, that profile sees everything.
2. **Credential.** `AIO_CREDENTIAL` is the configuration's `uuid:password` (Basic auth; an alias is accepted in place of the uuid). Copy the UUID from the configure page's Configuration section. Everything the configure page can do, this credential can do — keep it in a Docker secret (`AIO_CREDENTIAL_FILE`, one line `uuid:password`, chmod 600), never in compose plaintext. Rotating the AIOStreams password means rotating this secret too.
3. **Deploy.** Merge `compose.yaml` into the stack that runs your reverse proxy (or run it standalone, as long as the proxy reaches it), fill in the `<placeholders>`, then `docker compose up -d --build aiopass`.
4. **Wire the proxy.** Whatever terminates TLS must:
   - run forward auth in front of AIOPass and **forward the two identity headers** AIOPass reads (configurable, see table) — names depend on your auth server;
   - place AIOPass on a network whose addresses you put in `TRUSTED_PROXY_CIDR` (that is what makes the identity headers trustworthy);
   - optionally route `/healthz` without forward auth for uptime checks.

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
- **Devices** — that user's active device sessions (app, device, last active, now playing), filtered to their profile. This needs an AIOStreams **API key saved in your configuration** — create one named `aiopass` under Connect → API keys; AIOPass mints its token itself (cached in memory, re-minted if rotated). Without a key the card shows only a helper message saying to create one — no configuration-wide data is shown. A visitor without a mapped profile sees no Devices card at all. A user mapped to `@default` sees every device plus a profile dropdown to filter by; the configuration's own devices are labelled `default` (their session name is the config name, which AIOPass hides).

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

## Operator acceptance checklist

1. Allowed user + valid code → device signed in as their profile, own history. *(live)*
2. User outside `ALLOWED_GROUP` → 403; request without identity headers → 403. *(covered by tests)*
3. Invalid/expired code → clear error page, no side effects. *(covered by tests)*
4. Six attempts in a minute → 429. *(covered by tests)*
5. Saving your AIOStreams configuration keeps existing devices signed in (AIOStreams doesn't invalidate device tokens on save — verify once live).
6. First-time user without a profile → error page naming the existing profiles; create their profile in AIOStreams, they retry.

*(live)* items need your instance; the rest are verified by the test suite.
