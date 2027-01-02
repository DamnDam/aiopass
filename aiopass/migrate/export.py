"""The export phase: read one profile into a bundle document."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

from .bundle import (
    _ITEM_FIELDS,
    BUNDLE_SCHEMA,
    _favorite_entry,
    _likes,
    _now_iso,
    _number,
    _pick,
    _row_entry,
)
from .client import (
    HISTORY_PAGE,
    IDS_BATCH,
    JELLYFIN,
    Upstream,
    _bar,
    _paged_list,
    _paged_progress,
    log,
)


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

