"""Move one AIOStreams profile's Jellyfin-side data to another profile.

Exports what the Jellyfin surface keeps per profile — watch history rows
(played titles and in-progress positions), favourites, ratings, playback
and display preferences, and playlists — into a portable JSON bundle, and
imports a bundle into another profile, optionally on another AIOStreams
instance. `clear` wipes one profile's Jellyfin-side data — watch history,
favourites, ratings, playlists, and the stored preferences — with no
bundle.

    uv run python -m aiopass.migrate export --url https://aio.example \
        --credential-file secrets/aio_credential --profile Alice
    uv run python -m aiopass.migrate import --url https://aio2.example \
        --credential-file secrets/aio2_credential --profile Bob bundle.json
    uv run python -m aiopass.migrate clear --url https://aio2.example \
        --credential-file secrets/aio2_credential --profile Bob

Requests are serialised and paced because AIOStreams rate-limits per
client IP. Writes are idempotent: an interrupted import can simply be
re-run, and playlists are matched by name and replaced rather than
duplicated.

Fidelity, set by the upstream's own routes: a fully played title is
stamped with the import time — only in-progress positions keep their
original watch date — and a play count above one normalises to one. On a
series a dislike is the drop, as upstream models it; a dropped series
therefore imports as one. A clear reaches what the listings show, so a
title rated or dropped with no watch activity and no favourite row
survives it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from tqdm import tqdm

BUNDLE_SCHEMA = "aiopass.migrate/1"
JELLYFIN = "/jellyfin"
HISTORY_PAGE = 200
IDS_BATCH = 200
LIST_PAGE = 100  # the server never returns fewer than requested up to 100
PLAYLIST_ITEM_LIMIT = 1000
_KIND_BY_TYPE = {"Movie": "movie", "Series": "series", "Episode": "episode"}
# The Jellyfin surface's own limiter is 250 requests per 30 s per IP
# (upstream's rateLimits.jellyfinApi); 2 req/s sits well under it.
DEFAULT_DELAY = 0.5
RATE_LIMIT_WINDOW = 30.0
AUTH_HEADER = (
    'MediaBrowser Client="AIOPass Migrate", Device="cli", '
    'DeviceId="aiopass-migrate", Version="1.0"'
)

_ITEM_FIELDS = (
    "Id",
    "Type",
    "Name",
    "SeriesName",
    "IndexNumber",
    "ParentIndexNumber",
    "ProviderIds",
    "ProductionYear",
)
_HEX32 = re.compile(r"^[0-9a-f]{32}$")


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


def _pick(item: dict, fields: tuple[str, ...]) -> dict:
    out = {}
    for field in fields:
        value = item.get(field)
        if value is not None and value != {}:
            out[field] = value
    return out


def _hex32(raw: str) -> str | None:
    lowered = raw.strip().lower()
    return lowered if _HEX32.match(lowered) else None


def _ms_iso(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def split_credential(credential: str) -> tuple[str, str]:
    """The basic-auth credential AIOStreams' configure page uses."""
    uuid, sep, password = credential.partition(":")
    if not sep or not uuid.strip() or not password.strip():
        raise MigrateError(
            "credential must be 'uuid:password' "
            "(the configuration UUID and password, as in AIO_CREDENTIAL)"
        )
    return uuid.strip(), password


class Upstream:
    """Serialised, paced Jellyfin-surface calls for one profile session."""

    def __init__(self, url: str, credential: str, profile: str, delay: float):
        self.base_url = url.rstrip("/")
        self.uuid, password = split_credential(credential)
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


# ---------------------------------------------------------------- export


def _read_history(up: Upstream) -> list[dict]:
    """The profile's raw watch rows; one page at a time, cursor-paged."""
    rows: list[dict] = []
    cursor: str | None = None
    used: str | None = None
    bar = _bar(None, "history rows")
    try:
        while True:
            params: dict[str, str | int] = {
                "userId": up.user_id,
                "limit": HISTORY_PAGE,
            }
            if cursor:
                params["cursor"] = cursor
            data = up.get_json(f"{JELLYFIN}/AIOStreams/History", params=params)
            fresh = [
                row for row in data.get("items") or [] if isinstance(row, dict)
            ]
            rows.extend(fresh)
            bar.update(len(fresh))
            cursor = data.get("cursor")
            if not cursor or not fresh:
                break
            if cursor == used:
                log("history: cursor did not advance; stopping")
                break
            used = cursor
    finally:
        bar.close()
    return rows


def _read_ratings(up: Upstream, ids: list[str]) -> dict[str, dict]:
    """Rating and Likes per item id; the watch rows do not carry them."""
    out: dict[str, dict] = {}
    bar = _bar(len(ids), "user data")
    for start in range(0, len(ids), IDS_BATCH):
        chunk = ids[start : start + IDS_BATCH]
        data = up.get_json(
            f"{JELLYFIN}/Users/{up.user_id}/Items", params={"Ids": ",".join(chunk)}
        )
        bar.update(len(chunk))
        for item in data.get("Items") or []:
            if isinstance(item, dict) and isinstance(item.get("Id"), str):
                userdata = item.get("UserData")
                out[item["Id"]] = userdata if isinstance(userdata, dict) else {}
    bar.close()
    return out


def _read_preferences(up: Upstream, client_name: str) -> dict:
    configuration = up.get_json(f"{JELLYFIN}/Users/{up.user_id}/Configuration")
    display = up.get_json(
        f"{JELLYFIN}/DisplayPreferences/usersettings",
        params={"userId": up.user_id, "client": client_name},
    )
    return {
        "configuration": configuration if isinstance(configuration, dict) else {},
        "displayPreferences": {
            f"{client_name}:usersettings": display if isinstance(display, dict) else {}
        },
    }


def _read_favorites(up: Upstream) -> list[dict]:
    """Built items for every favorite row, favorite-only ones included.

    The history listing skips rows with no play state, so a favorite the
    profile never watched would be lost without this sweep. The upstream
    caps its favorites listing at 500 rows.
    """
    bar = _paged_progress("favourites")
    return _paged_list(
        up,
        f"{JELLYFIN}/Users/{up.user_id}/Items",
        {
            "Filters": "IsFavorite",
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Series,Episode",
        },
        bar=bar,
    )


def _read_playlists(up: Upstream) -> list[dict]:
    listings = _paged_list(
        up,
        f"{JELLYFIN}/Users/{up.user_id}/Items",
        {"IncludeItemTypes": "Playlist"},
        bar=_paged_progress("playlists"),
    )
    out: list[dict] = []
    for listing in listings:
        playlist_id = listing.get("Id")
        if not isinstance(playlist_id, str) or not playlist_id:
            continue
        page = up.get_json(
            f"{JELLYFIN}/Playlists/{playlist_id}/Items", not_found_ok=True
        )
        if page is None:
            log(f"playlist {listing.get('Name')!r}: vanished while reading; skipped")
            continue
        entries = [
            _pick(entry, _ITEM_FIELDS)
            for entry in page.get("Items") or []
            if isinstance(entry, dict)
        ]
        out.append({"name": str(listing.get("Name") or ""), "entries": entries})
    return out


def _row_entry(row: dict) -> dict:
    item = row.get("item") if isinstance(row.get("item"), dict) else {}
    return {
        "itemKey": row.get("itemKey"),
        "kind": row.get("kind"),
        "item": _pick(item, _ITEM_FIELDS),
        "userData": {
            "played": bool(row.get("played")),
            "playCount": int(row.get("playCount") or 0),
            "positionMs": int(row.get("positionMs") or 0),
            "durationMs": int(row.get("durationMs") or 0),
            "favorite": bool(row.get("favorite")),
            "rating": None,
            "likes": None,
            "lastPlayedAt": _number(row.get("lastPlayedAt")),
            "origin": row.get("origin"),
        },
    }


def _favorite_entry(item: dict) -> dict:
    """A favorite with no watch activity: it rides the favorites listing,
    never the history (which only carries played or in-progress rows)."""
    return {
        "itemKey": None,
        "kind": _KIND_BY_TYPE.get(str(item.get("Type") or ""), "movie"),
        "item": _pick(item, _ITEM_FIELDS),
        "userData": {
            "played": False,
            "playCount": 0,
            "positionMs": 0,
            "durationMs": 0,
            "favorite": True,
            "rating": None,
            "likes": None,
            "lastPlayedAt": None,
            "origin": None,
        },
    }


def _same_instance(bundle: dict, up: Upstream) -> bool:
    """The export came from this very instance (credential uuid, case-folded)."""
    return (
        str(bundle.get("source", {}).get("uuid", "")).casefold()
        == up.uuid.casefold()
    )


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _likes(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def export_profile(up: Upstream, client_name: str) -> dict:
    log(f"exporting {up.profile or 'the owner'} ({up.user_name or 'unknown name'})")
    entries: list[dict] = []
    by_id: dict[str, dict] = {}
    for row in _read_history(up):
        entry = _row_entry(row)
        entries.append(entry)
        raw_id = entry["item"].get("Id")
        if isinstance(raw_id, str) and raw_id:
            by_id[raw_id] = entry
    favorites = _read_favorites(up)
    for item in favorites:
        fid = item.get("Id")
        if not isinstance(fid, str) or not fid:
            continue
        entry = by_id.get(fid)
        if entry is None:
            entry = _favorite_entry(item)
            entries.append(entry)
            by_id[fid] = entry
        else:
            entry["userData"]["favorite"] = True
    ratings = _read_ratings(up, list(by_id))
    for entry in entries:
        raw_id = entry["item"].get("Id")
        userdata = (
            ratings.get(raw_id, {}) if isinstance(raw_id, str) and raw_id else {}
        )
        entry["userData"]["rating"] = _number(userdata.get("Rating"))
        entry["userData"]["likes"] = _likes(userdata.get("Likes"))
    return {
        "schema": BUNDLE_SCHEMA,
        "exportedAt": _now_iso(),
        "source": {
            "url": up.base_url,
            "uuid": up.uuid,
            "profile": up.profile,
            "profileName": up.user_name,
            "userId": up.user_id,
        },
        "preferences": _read_preferences(up, client_name),
        "items": entries,
        "playlists": _read_playlists(up),
    }


def _default_out_path(profile_name: str) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", profile_name) or "profile"
    return Path(f"aiopass-migrate-{slug}-{stamp}.json")


# ---------------------------------------------------------------- import


class Resolver:
    """Finds a bundle item's id on the target profile.

    On the same instance the exported id decodes as-is (the hashed-id
    table belongs to that instance). On another instance a packed id —
    mark `a1`, a pure codec of the content descriptor — travels as is;
    anything else is looked up by title search, best effort.
    """

    def __init__(self, up: Upstream, same_instance: bool):
        self.up = up
        self.same_instance = same_instance
        self._titles: dict[tuple, str | None] = {}
        self._episodes: dict[str, list[dict]] = {}

    def resolve(self, entry: dict) -> str | None:
        item = entry.get("item") or {}
        raw = _hex32(str(item.get("Id") or ""))
        if raw and (self.same_instance or raw.startswith("a1")):
            return raw
        return self._by_search(entry)

    def _by_search(self, entry: dict) -> str | None:
        item = entry.get("item") or {}
        kind = entry.get("kind")
        if kind == "series":
            return self._title(item.get("Name"), item.get("ProviderIds"), "Series")
        if kind == "movie":
            return self._title(item.get("Name"), item.get("ProviderIds"), "Movie")
        if kind == "episode":
            series = self._title(
                item.get("SeriesName"), item.get("ProviderIds"), "Series"
            )
            if not series:
                return None
            return self._episode(series, item)
        return None

    def _title(
        self, name: Any, provider_ids: Any, types: str
    ) -> str | None:
        if not isinstance(name, str) or not name.strip():
            return None
        ids = provider_ids if isinstance(provider_ids, dict) else {}
        key = (types, name.casefold(), tuple(sorted(map(str, ids.items()))))
        if key in self._titles:
            return self._titles[key]
        data = self.up.get_json(
            f"{JELLYFIN}/Users/{self.up.user_id}/Items",
            params={"SearchTerm": name, "IncludeItemTypes": types, "Limit": 25},
        )
        candidates = [
            entry
            for entry in data.get("Items") or []
            if isinstance(entry, dict) and isinstance(entry.get("Id"), str)
        ]
        found = _match(candidates, name, ids)
        self._titles[key] = found
        return found

    def _episode(self, series_id: str, item: dict) -> str | None:
        episodes = self._episodes.get(series_id)
        if episodes is None:
            episodes = _paged_list(
                self.up,
                f"{JELLYFIN}/Users/{self.up.user_id}/Items",
                {"ParentId": series_id, "IncludeItemTypes": "Episode"},
            )
            self._episodes[series_id] = episodes
        wanted_parent = item.get("ParentIndexNumber")
        wanted_index = item.get("IndexNumber")
        if isinstance(wanted_parent, int) and isinstance(wanted_index, int):
            for episode in episodes:
                if (
                    episode.get("ParentIndexNumber") == wanted_parent
                    and episode.get("IndexNumber") == wanted_index
                ):
                    return str(episode["Id"])
        wanted_name = item.get("Name")
        if isinstance(wanted_name, str) and wanted_name:
            for episode in episodes:  # numbering may differ between instances
                if episode.get("Name") == wanted_name:
                    return str(episode["Id"])
        return None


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


def _match(
    candidates: list[dict], name: str, provider_ids: dict | None
) -> str | None:
    wanted = {
        str(key).casefold(): str(value).casefold()
        for key, value in (provider_ids or {}).items()
        if isinstance(value, (str, int)) and str(value)
    }
    if wanted:
        for candidate in candidates:
            held = candidate.get("ProviderIds")
            if not isinstance(held, dict):
                continue
            held = {
                str(key).casefold(): str(value).casefold()
                for key, value in held.items()
                if isinstance(value, (str, int)) and str(value)
            }
            if any(held.get(key) == value for key, value in wanted.items()):
                return str(candidate["Id"])
    lowered = name.casefold()
    for candidate in candidates:
        if str(candidate.get("Name") or "").casefold() == lowered:
            return str(candidate["Id"])
    return None


def user_data_body(entry: dict) -> dict:
    """One upstream call's worth of state.

    `Played` and `PlaybackPositionTicks` never share a body: the mark
    stamps the watch date "now", and a later position report older than
    that is ignored upstream, so the position would be lost.
    """
    userdata = entry.get("userData") or {}
    kind = entry.get("kind")
    body: dict = {}
    if kind in ("movie", "episode"):
        if userdata.get("played"):
            body["Played"] = True
        elif int(userdata.get("positionMs") or 0) > 0:
            body["PlaybackPositionTicks"] = int(userdata["positionMs"]) * 10_000
            last = userdata.get("lastPlayedAt")
            if isinstance(last, (int, float)) and last > 0:
                body["LastPlayedDate"] = _ms_iso(last)
    if userdata.get("favorite"):
        body["IsFavorite"] = True
    rating = userdata.get("rating")
    if isinstance(rating, (int, float)):
        body["Rating"] = rating
    elif isinstance(userdata.get("likes"), bool):
        # On a series false is the drop; on a film it is a plain dislike.
        body["Likes"] = userdata["likes"]
    return body


def _playlist_entry(item: dict) -> dict:
    """A playlist entry into the row shape the resolver reads."""
    return {
        "kind": _KIND_BY_TYPE.get(str(item.get("Type") or ""), "movie"),
        "item": item,
        "userData": {},
    }


def _label(entry: dict) -> str:
    item = entry.get("item") or {}
    name = item.get("Name") or item.get("SeriesName") or entry.get("itemKey") or "?"
    if entry.get("kind") == "episode" and item.get("SeriesName"):
        name = (
            f"{item['SeriesName']} "
            f"S{item.get('ParentIndexNumber')}E{item.get('IndexNumber')} "
            f"{item.get('Name') or ''}"
        ).strip()
    return str(name)


def _apply_preferences(
    up: Upstream, bundle: dict, stats: Counter, dry_run: bool
) -> None:
    prefs = bundle.get("preferences")
    if not isinstance(prefs, dict):
        return
    writes: list[tuple[str, dict, dict | None]] = []
    configuration = prefs.get("configuration")
    if isinstance(configuration, dict) and configuration:
        writes.append((f"{JELLYFIN}/Users/{up.user_id}/Configuration", configuration, None))
    for key, body in (prefs.get("displayPreferences") or {}).items():
        if isinstance(body, dict) and body and isinstance(key, str):
            client_name = key.split(":", 1)[0] or "emby"
            writes.append(
                (
                    f"{JELLYFIN}/DisplayPreferences/usersettings",
                    body,
                    {"userId": up.user_id, "client": client_name},
                )
            )
    if not writes:
        return
    if dry_run:
        log(f"(dry run) would write {len(writes)} preference stores")
        stats["preference_stores"] = len(writes)
        return
    for path, body, params in writes:
        if _try_post(up, stats, f"preference store {path}", path, body, params):
            stats["preference_stores"] += 1


def _userdata_path(up: Upstream, item_id: str) -> str:
    return f"{JELLYFIN}/Users/{up.user_id}/Items/{item_id}/UserData"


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


def _apply_rows(
    up: Upstream,
    bundle: dict,
    resolver: Resolver,
    stats: Counter,
    unmatched: list[str],
    dry_run: bool,
    bar: tqdm,
) -> None:
    for entry in bundle.get("items") or []:
        if not isinstance(entry, dict):
            continue
        bar.update(1)
        kind = entry.get("kind")
        if kind not in ("movie", "series", "episode"):
            stats["skipped_kind"] += 1
            continue
        body = user_data_body(entry)
        if not body:
            stats["skipped_no_state"] += 1
            continue
        item_id = resolver.resolve(entry)
        if not item_id:
            stats["unmatched"] += 1
            unmatched.append(_label(entry))
            continue
        if dry_run:
            stats["planned"] += 1
            bar.write(f"(dry run) would mark {item_id}: {body}")
            continue
        if _try_post(
            up, stats, _label(entry), _userdata_path(up, item_id), body
        ):
            stats["applied"] += 1


def _apply_playlists(
    up: Upstream,
    bundle: dict,
    resolver: Resolver,
    stats: Counter,
    unmatched: list[str],
    dry_run: bool,
    bar: tqdm,
) -> None:
    playlists = bundle.get("playlists")
    if not isinstance(playlists, list) or not playlists:
        return
    existing: dict[str, str] = {}
    if not dry_run:
        for listing in _paged_list(
            up,
            f"{JELLYFIN}/Users/{up.user_id}/Items",
            {"IncludeItemTypes": "Playlist"},
        ):
            if (
                isinstance(listing, dict)
                and isinstance(listing.get("Id"), str)
                and isinstance(listing.get("Name"), str)
            ):
                existing[listing["Name"]] = listing["Id"]
    for playlist in playlists:
        if not isinstance(playlist, dict):
            continue
        bar.update(1)
        name = str(playlist.get("name") or "").strip()
        entries = playlist.get("entries")
        if not name or not isinstance(entries, list):
            stats["playlists_skipped"] += 1
            continue
        ids: list[str] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            found = resolver.resolve(_playlist_entry(entry))
            if found:
                if found not in ids and len(ids) < PLAYLIST_ITEM_LIMIT:
                    ids.append(found)
            else:
                stats["unmatched"] += 1
                unmatched.append(f"playlist {name!r}: {_label(entry)}")
        if not ids:
            log(f"playlist {name!r}: no entries resolved; skipped")
            stats["playlists_skipped"] += 1
            continue
        if dry_run:
            stats["playlists_planned"] += 1
            bar.write(f"(dry run) would fill playlist {name!r} with {len(ids)} titles")
            continue
        target = existing.get(name)
        if target:
            ok = _try_post(
                up, stats, f"playlist {name!r}",
                f"{JELLYFIN}/Playlists/{target}", {"Ids": ids},
            )
            if ok:
                stats["playlists_replaced"] += 1
        else:
            ok = _try_post(
                up, stats, f"playlist {name!r} (create)",
                f"{JELLYFIN}/Playlists", {"Name": name, "Ids": ids},
            )
            if ok:
                stats["playlists_created"] += 1


def apply_bundle(
    up: Upstream, bundle: dict, *, dry_run: bool, clear: bool
) -> int:
    """Returns the process exit code: 0, or 1 on a failed or empty run."""
    stats: Counter = Counter()
    unmatched: list[str] = []
    if clear:
        stats["failed"] += _clear_profile(up, dry_run=dry_run)
    resolver = Resolver(up, _same_instance(bundle, up))
    _apply_preferences(up, bundle, stats, dry_run)
    rows_bar = _bar(len(bundle.get("items") or []), "import rows")
    try:
        _apply_rows(up, bundle, resolver, stats, unmatched, dry_run, rows_bar)
    finally:
        rows_bar.close()
    playlist_bar = _bar(len(bundle.get("playlists") or []), "playlists")
    try:
        _apply_playlists(up, bundle, resolver, stats, unmatched, dry_run, playlist_bar)
    finally:
        playlist_bar.close()

    applied = stats["applied"]
    print(
        f"{applied} rows written, "
        f"{stats['unmatched']} unmatched, "
        f"{stats['failed']} failed writes, "
        f"{stats['skipped_kind']} skipped (season/live), "
        f"{stats['skipped_no_state']} skipped (no state), "
        f"{stats['preference_stores']} preference stores, "
        f"{stats['playlists_created']} playlists created, "
        f"{stats['playlists_replaced']} replaced, "
        f"{stats['playlists_skipped']} playlists skipped"
    )
    if unmatched:
        print("unmatched titles (no equivalent found on the target):")
        for title in unmatched[:20]:
            print(f"  - {title}")
        if len(unmatched) > 20:
            print(f"  … {len(unmatched) - 20} more")
    wrote = (
        stats["applied"]
        + stats["playlists_created"]
        + stats["playlists_replaced"]
        + stats["preference_stores"]
    )
    planned = stats["planned"] + stats["playlists_planned"]
    expected = (
        wrote
        + planned
        + stats["unmatched"]
        + stats["skipped_kind"]
        + stats["skipped_no_state"]
        + stats["playlists_skipped"]
        + stats["failed"]
    )
    if expected and not wrote and not planned:
        log("nothing was applied; see the report above")
        return 1
    if stats["failed"]:
        log("some writes failed; re-run the import (idempotent) to converge")
        return 1
    return 0


# ---------------------------------------------------------------- clear


# The playback preferences upstream's Jellyfin surface keeps (its
# userConfiguration defaults). Posting them resets the stored profile
# configuration, because upstream keeps only what differs from these.
_DEFAULT_CONFIGURATION = {
    "AudioLanguagePreference": "",
    "AudioLanguages": [],
    "PlayDefaultAudioTrack": True,
    "AudioTypes": ["main", "description", "commentary"],
    "SubtitleLanguagePreference": "",
    "SubtitleLanguages": [],
    "SubtitleTypes": ["normal", "sdh", "forced", "signs"],
    "ListPreferredSubtitlesOnly": True,
    "DisplayMissingEpisodes": True,
    "GroupedFolders": [],
    "SubtitleMode": "Default",
    "DisplayCollectionsView": False,
    "EnableLocalPassword": False,
    "OrderedViews": [],
    "LatestItemsExcludes": [],
    "MyMediaExcludes": [],
    "HidePlayedInLatest": True,
    "RememberAudioSelections": True,
    "RememberSubtitleSelections": True,
    "EnableNextEpisodeAutoPlay": True,
    "CastReceiverId": "",
}


def _clear_history(up: Upstream) -> int:
    """Wipes the profile's watch history; favourites and ratings survive it.

    Upstream deletes rows that carry nothing but watch state and resets
    the rest to unwatched; returns how many rows it touched.
    """
    body = up.post_json(
        f"{JELLYFIN}/AIOStreams/History/Clear", body={"userId": up.user_id}
    )
    cleared = body.get("cleared") if isinstance(body, dict) else None
    return cleared if isinstance(cleared, int) else 0


def _try_delete(up: Upstream, stats: Counter, what: str, path: str) -> bool:
    """One delete; a failure is counted and reported, never fatal."""
    try:
        up.delete(path)
        return True
    except MigrateError as exc:
        stats["failed"] += 1
        log(f"{what}: delete failed: {exc}")
        return False


def _name(item: dict) -> str:
    return str(item.get("Name") or item.get("SeriesName") or item.get("Id") or "?")


def _rated(userdata: Any) -> bool:
    ud = userdata if isinstance(userdata, dict) else {}
    return isinstance(ud.get("Rating"), (int, float)) or isinstance(
        ud.get("Likes"), bool
    )


def _clear_profile(up: Upstream, *, dry_run: bool) -> int:
    """Wipes the profile's Jellyfin-side data; returns 1 on failed writes.

    History, favourites, ratings and drops, playlists, and the stored
    preferences all go. The surface has no listing of ratings, so rated
    titles are found among the watched rows and the favourites — a rating
    on a title that is neither survives, as it does for exports. The
    history clear runs last, so the tags it keeps are gone first and its
    rows delete outright instead of lingering as unwatched shells.
    """
    stats: Counter = Counter()
    rows = _read_history(up)
    fav_items = [
        item for item in _read_favorites(up) if isinstance(item.get("Id"), str)
    ]
    items_by_id: dict[str, dict] = {item["Id"]: item for item in fav_items}
    for row in rows:
        item = row.get("item") if isinstance(row.get("item"), dict) else {}
        if isinstance(item.get("Id"), str):
            items_by_id.setdefault(item["Id"], item)
    ratings = _read_ratings(up, list(items_by_id))
    rated = [item_id for item_id in items_by_id if _rated(ratings.get(item_id))]
    playlists = [
        listing
        for listing in _paged_list(
            up,
            f"{JELLYFIN}/Users/{up.user_id}/Items",
            {"IncludeItemTypes": "Playlist"},
        )
        if isinstance(listing.get("Id"), str)
    ]
    if dry_run:
        print(
            f"(dry run) would clear {len(rows)} watch rows, "
            f"{len(fav_items)} favourites, {len(rated)} ratings, "
            f"{len(playlists)} playlists, and the stored preferences"
        )
        return 0
    fav_bar = _bar(len(fav_items), "favourites")
    try:
        for item in fav_items:
            fav_bar.update(1)
            if _try_delete(
                up,
                stats,
                f"favourite {_name(item)}",
                f"{JELLYFIN}/Users/{up.user_id}/FavoriteItems/{item['Id']}",
            ):
                stats["favourites"] += 1
    finally:
        fav_bar.close()
    rated_bar = _bar(len(rated), "ratings")
    try:
        for item_id in rated:
            rated_bar.update(1)
            if _try_delete(
                up,
                stats,
                f"rating {_name(items_by_id[item_id])}",
                f"{JELLYFIN}/Users/{up.user_id}/Items/{item_id}/Rating",
            ):
                stats["ratings"] += 1
    finally:
        rated_bar.close()
    playlist_bar = _bar(len(playlists), "playlists")
    try:
        for listing in playlists:
            playlist_bar.update(1)
            if _try_delete(
                up,
                stats,
                f"playlist {_name(listing)}",
                f"{JELLYFIN}/Items/{listing['Id']}",
            ):
                stats["playlists"] += 1
    finally:
        playlist_bar.close()
    _try_post(
        up,
        stats,
        "configuration",
        f"{JELLYFIN}/Users/{up.user_id}/Configuration",
        _DEFAULT_CONFIGURATION,
    )
    _try_post(
        up,
        stats,
        "display preferences",
        f"{JELLYFIN}/DisplayPreferences/usersettings",
        {},
        params={"userId": up.user_id, "client": "emby"},
    )
    stats["cleared"] = _clear_history(up)
    print(
        f"cleared {stats['cleared']} watch rows, {stats['favourites']} "
        f"favourites, {stats['ratings']} ratings, {stats['playlists']} "
        f"playlists, and the stored preferences; {stats['failed']} failed"
    )
    return 1 if stats["failed"] else 0


# ---------------------------------------------------------------- CLI


def _load_credential(args: argparse.Namespace) -> str:
    if args.credential_file:
        try:
            return Path(args.credential_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise MigrateError(f"credential file unreadable: {exc}") from exc
    if args.credential:
        return args.credential
    raise MigrateError(
        "no credential: pass --credential, --credential-file, "
        "or set AIO_CREDENTIAL"
    )


def _load_bundle(path: str) -> dict:
    try:
        bundle = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MigrateError(f"cannot read bundle {path!r}: {exc}") from exc
    if not isinstance(bundle, dict) or bundle.get("schema") != BUNDLE_SCHEMA:
        raise MigrateError(f"{path!r} is not an {BUNDLE_SCHEMA} bundle")
    for key, kind in (("items", list), ("playlists", list), ("preferences", dict), ("source", dict)):
        if not isinstance(bundle.get(key), kind):
            raise MigrateError(f"bundle {path!r}: {key!r} missing or malformed")
    return bundle


def _common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--url",
        default=os.environ.get("AIO_URL", ""),
        help="AIOStreams base URL (default: AIO_URL)",
    )
    parser.add_argument(
        "--credential",
        default=os.environ.get("AIO_CREDENTIAL", ""),
        help="configuration credential 'uuid:password' (default: AIO_CREDENTIAL; "
        "argv is visible in ps and shell history — prefer --credential-file)",
    )
    parser.add_argument(
        "--credential-file",
        default=os.environ.get("AIO_CREDENTIAL_FILE", ""),
        help="file holding the credential, as a Docker secret",
    )
    parser.add_argument(
        "--profile",
        default="",
        help="target profile name (default: the configuration's owner)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help="seconds between upstream requests (default: %(default)s)",
    )


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="aiopass-migrate",
        description="Export/import a profile's Jellyfin-side data between AIOStreams profiles.",
    )
    commands = top.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="write a bundle for one profile")
    _common_options(export)
    export.add_argument("--out", help="bundle path (default: aiopass-migrate-<profile>-<time>.json)")
    export.add_argument(
        "--prefs-client",
        default="emby",
        help="display-preferences client key to export (default: %(default)s)",
    )
    imp = commands.add_parser("import", help="apply a bundle to one profile")
    _common_options(imp)
    imp.add_argument("bundle", help="bundle file written by 'export'")
    imp.add_argument(
        "--dry-run",
        action="store_true",
        help="resolve and report, but write nothing",
    )
    imp.add_argument(
        "--clear",
        action="store_true",
        help="wipe the target profile's data before applying (history, "
        "favourites, ratings, playlists, preferences)",
    )
    wipe = commands.add_parser("clear", help="wipe one profile's data without a bundle")
    _common_options(wipe)
    wipe.add_argument(
        "--dry-run",
        action="store_true",
        help="list what would be cleared, but write nothing",
    )
    return top


def _export_command(args: argparse.Namespace, credential: str) -> int:
    up = Upstream(args.url, credential, args.profile, args.delay)
    try:
        bundle = export_profile(up, args.prefs_client)
    finally:
        up.close()
    out = Path(args.out) if args.out else _default_out_path(up.user_name or up.profile)
    out.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")
    rows = bundle["items"]
    played = sum(1 for row in rows if row["userData"]["played"])
    positions = sum(
        1
        for row in rows
        if not row["userData"]["played"] and row["userData"]["positionMs"] > 0
    )
    favourites = sum(1 for row in rows if row["userData"]["favorite"])
    print(
        f"exported {len(rows)} rows ({played} played, {positions} in progress, "
        f"{favourites} favourites), {len(bundle['playlists'])} playlists -> {out}"
    )
    return 0


def _import_command(args: argparse.Namespace, credential: str) -> int:
    bundle = _load_bundle(args.bundle)
    up = Upstream(args.url, credential, args.profile, args.delay)
    try:
        log(f"importing into {up.profile or 'the owner'} ({up.user_name or 'unknown name'})")
        return apply_bundle(up, bundle, dry_run=args.dry_run, clear=args.clear)
    finally:
        up.close()


def _clear_command(args: argparse.Namespace, credential: str) -> int:
    up = Upstream(args.url, credential, args.profile, args.delay)
    try:
        log(f"clearing {up.profile or 'the owner'} ({up.user_name or 'unknown name'})")
        return _clear_profile(up, dry_run=args.dry_run)
    finally:
        up.close()


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if not args.url:
        log("error: no --url given and AIO_URL is unset")
        return 2
    try:
        credential = _load_credential(args)
        if args.command == "export":
            return _export_command(args, credential)
        if args.command == "clear":
            return _clear_command(args, credential)
        return _import_command(args, credential)
    except MigrateError as exc:
        log(f"error: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
