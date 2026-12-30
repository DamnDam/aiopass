# Example setup: Traefik + Authelia

One concrete way to satisfy AIOPass's proxy contract (TLS, forward auth, identity headers forwarded). Names in `<angle brackets>` need your values; entrypoint and cert-resolver names must match your Traefik configuration.

## 1. Traefik forward-auth middleware

`traefik/dynamic/authelia.yml` — skip if you already have one; the `authResponseHeaders` are what AIOPass reads (and what `REMOTE_USER_HEADER` / `REMOTE_GROUPS_HEADER` must name if you change them):

```yaml
http:
  middlewares:
    authelia:
      forwardAuth:
        address: "http://authelia:9091/api/verify?rd=https%3A%2F%2Fsso.example.com"
        trustForwardHeader: true
        authResponseHeaders:
          - Remote-User
          - Remote-Groups
          - Remote-Email
          - Remote-Name
```

## 2. Router labels

Merge into AIOPass's `compose.yaml` service:

```yaml
    labels:
      - traefik.enable=true
      - traefik.http.routers.aiopass.rule=Host(`quickconnect.example.com`)
      - traefik.http.routers.aiopass.entrypoints=websecure
      - traefik.http.routers.aiopass.tls.certresolver=le
      - traefik.http.routers.aiopass.middlewares=authelia@file
      - traefik.http.services.aiopass.loadbalancer.server.port=8080
      # Optional: /healthz without forward auth, for uptime checks
      # (a longer rule wins automatically over the one above)
      - traefik.http.routers.aiopass-health.rule=Host(`quickconnect.example.com`) && Path(`/healthz`)
      - traefik.http.routers.aiopass-health.entrypoints=websecure
      - traefik.http.routers.aiopass-health.tls.certresolver=le
```

## 3. Authelia access control

```yaml
access_control:
  default_policy: deny
  rules:
    - domain: quickconnect.example.com
      policy: one_factor
      subject:
        - ["group:family"]
```

`one_factor` is right here: the visitor is a family member on their phone or laptop entering a code shown on a TV; the TV itself never talks to AIOPass — it talks to AIOStreams' `/jellyfin` directly. Use `two_factor` if you want the page stricter, and keep `ALLOWED_GROUP` in step with the subject rule.

To give the page a working **Sign out** button, set AIOPass's `LOGOUT_URL` to Authelia's
logout endpoint with a redirect back:

```
LOGOUT_URL=https://sso.example.com/logout?rd=https%3A%2F%2Fquickconnect.example.com
```

Signing out clears the Authelia session, so it ends every forward-auth-protected app, not just AIOPass.

## 4. Network placement

AIOPass must join the Docker network Traefik is attached to (`proxy` in `compose.yaml`), and `TRUSTED_PROXY_CIDR` must be that network's subnet. Anything reaching AIOPass from outside those CIDRs is rejected with 403 — that is the check that makes the forwarded identity headers trustworthy. If your Traefik chains more than one hop (e.g. Cloudflare → Traefik), keep the CIDRs covering the last hop and verify AIOPass sees the real client IP in `X-Forwarded-For`.

## 5. Verify

1. `curl -H 'Remote-User: t' https://quickconnect.example.com/healthz` → `{"status":"ok"}` (no auth).
2. `curl https://quickconnect.example.com/` in a browser → Authelia login, then the form; log shows `result=...` lines with your user.
3. Delete the `authResponseHeaders` entries for `Remote-User`/`Remote-Groups` from the middleware → AIOPass must 403 (fails closed).
