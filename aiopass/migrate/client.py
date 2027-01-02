"""The paced Jellyfin-surface client every migrate phase shares.

One profile session at a time: sign-in, serialised requests, 429
backoff, the surface's paging constants, and the counted-write helpers.
"""

from __future__ import annotations

import sys
import time
from collections import Counter
from typing import Any

import httpx
from tqdm import tqdm

from aiopass.config import ConfigError, parse_credential

JELLYFIN = "/jellyfin"
HISTORY_PAGE = 200
IDS_BATCH = 200
LIST_PAGE = 100  # the server never returns fewer than requested up to 100
# The Jellyfin surface's own limiter is 250 requests per 30 s per IP
# (upstream's rateLimits.jellyfinApi); 2 req/s sits well under it.
DEFAULT_DELAY = 0.5
RATE_LIMIT_WINDOW = 30.0
AUTH_HEADER = (
    'MediaBrowser Client="AIOPass Migrate", Device="cli", '
    'DeviceId="aiopass-migrate", Version="1.0"'
)


class MigrateError(RuntimeError):
    """An operator-facing failure: bad credential, PIN-locked profile, …."""


def log(message: str) -> None:
    print(message, file=sys.stderr)


def _bar(total: int | None, desc: str) -> tqdm:
    """A progress bar on stderr; silent when not attached to a terminal."""
    return tqdm(total=total, desc=desc, leave=True, disable=None)


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    if isinstance(body, dict):
        for key in ("Message", "detail"):
            value = body.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


def _json_body(response: httpx.Response, what: str) -> Any:
    if response.status_code == 401:
        raise MigrateError(f"{what}: unauthorized (expired or foreign session)")
    if response.status_code != 200:
        raise MigrateError(
            f"{what}: HTTP {response.status_code}: {_detail(response)}"
        )
    try:
        return response.json()
    except ValueError as exc:
        raise MigrateError(f"{what}: unreadable response: {exc!r}") from exc


class Upstream:
    """Serialised, paced Jellyfin-surface calls for one profile session."""

    def __init__(self, url: str, credential: str, profile: str, delay: float):
        self.base_url = url.rstrip("/")
        try:
            self.uuid, password = parse_credential(credential)
        except ConfigError as exc:
            raise MigrateError(str(exc)) from exc
        self.profile = profile
        self._delay = max(0.0, delay)
        self._last = 0.0
        self._http = httpx.Client(base_url=self.base_url, timeout=30.0)
        self._headers = {"Authorization": AUTH_HEADER}
        self.token = ""
        self.user_id = ""
        self.user_name = ""
        try:
            self._sign_in(password)
        except BaseException:
            self._http.close()
            raise

    def close(self) -> None:
        self._http.close()

    def _backoff(self, response: httpx.Response) -> float:
        """Wait out a 429: Retry-After when given, else the limiter window."""
        raw = response.headers.get("Retry-After")
        try:
            seconds = float(raw) if raw else 0.0
        except ValueError:
            seconds = 0.0
        if seconds > 0:
            return seconds
        return RATE_LIMIT_WINDOW + 0.5

    def _pace(self) -> None:
        if self._last:
            remaining = self._delay - (time.monotonic() - self._last)
            if remaining > 0:
                time.sleep(remaining)

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        for attempt in range(3):
            self._pace()
            try:
                response = self._http.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                raise MigrateError(f"{method} {path} failed: {exc}") from exc
            self._last = time.monotonic()
            if response.status_code != 429:
                return response
            if attempt < 2:
                time.sleep(self._backoff(response))
        raise MigrateError(
            f"{method} {path}: rate limited repeatedly; raise --delay"
        )

    def _sign_in(self, password: str) -> None:
        username = self.uuid if not self.profile else f"{self.uuid}/{self.profile}"
        response = self._request(
            "POST",
            f"{JELLYFIN}/Users/AuthenticateByName",
            json={"Username": username, "Pw": password},
            headers=self._headers,
        )
        if response.status_code == 401:
            message = _detail(response)
            if "pin" in message.lower():
                raise MigrateError(
                    f"profile {self.profile!r} is PIN-locked; "
                    "unlock it first (this tool holds no PINs)"
                )
            raise MigrateError(
                f"sign-in as {self.profile or 'the owner'} failed: "
                "unknown configuration, wrong password or unknown profile"
            )
        if response.status_code != 200:
            raise MigrateError(f"sign-in failed: HTTP {response.status_code}")
        try:
            body = response.json()
            self.token = str(body["AccessToken"])
            user = body["User"]
            self.user_id = str(user["Id"])
            self.user_name = str(user.get("Name") or "")
        except (KeyError, TypeError, ValueError) as exc:
            raise MigrateError(f"unexpected sign-in response: {exc!r}") from exc

    def _headers_for(self) -> dict[str, str]:
        return {**self._headers, "X-MediaBrowser-Token": self.token}

    def get_json(
        self, path: str, params: dict | None = None, *, not_found_ok: bool = False
    ) -> Any:
        response = self._request(
            "GET", path, params=params, headers=self._headers_for()
        )
        if not_found_ok and response.status_code == 404:
            return None
        return _json_body(response, f"GET {path}")

    def post_json(
        self, path: str, body: Any = None, params: dict | None = None
    ) -> Any:
        response = self._request(
            "POST", path, json=body, params=params, headers=self._headers_for()
        )
        if response.status_code == 204:
            return {}
        return _json_body(response, f"POST {path}")

    def post(self, path: str, body: Any = None, params: dict | None = None) -> None:
        response = self._request(
            "POST", path, json=body, params=params, headers=self._headers_for()
        )
        if response.status_code not in (200, 201, 204):
            raise MigrateError(
                f"POST {path}: HTTP {response.status_code}: {_detail(response)}"
            )

    def delete(self, path: str, params: dict | None = None) -> None:
        response = self._request(
            "DELETE", path, params=params, headers=self._headers_for()
        )
        if response.status_code not in (200, 204):
            raise MigrateError(
                f"DELETE {path}: HTTP {response.status_code}: {_detail(response)}"
            )


def _paged_progress(desc: str) -> tqdm:
    """A bar for an unknown-size paged listing; closed by _paged_list."""
    return _bar(None, desc)


def _paged_list(
    up: Upstream, path: str, params: dict, *, bar: tqdm | None = None
) -> list[dict]:
    out: list[dict] = []
    start = 0
    try:
        while True:
            data = up.get_json(
                path, params={**params, "StartIndex": start, "Limit": LIST_PAGE}
            )
            fresh = [
                entry for entry in data.get("Items") or [] if isinstance(entry, dict)
            ]
            out.extend(fresh)
            if bar is not None:
                bar.update(len(fresh))
            if len(fresh) < LIST_PAGE:
                break
            start += LIST_PAGE
    finally:
        if bar is not None:
            bar.close()
    return out


def _try_post(
    up: Upstream,
    stats: Counter,
    what: str,
    path: str,
    body: Any,
    params: dict | None = None,
) -> bool:
    """One write; a failure is counted and reported, never fatal."""
    try:
        up.post(path, body=body, params=params)
        return True
    except MigrateError as exc:
        stats["failed"] += 1
        log(f"{what}: write failed: {exc}")
        return False


def _try_delete(up: Upstream, stats: Counter, what: str, path: str) -> bool:
    """One delete; a failure is counted and reported, never fatal."""
    try:
        up.delete(path)
        return True
    except MigrateError as exc:
        stats["failed"] += 1
        log(f"{what}: delete failed: {exc}")
        return False
