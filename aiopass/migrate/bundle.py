"""The bundle document: schema, entries, and the state one write carries.

Everything the JSON bundle holds and how it reads back — row, favourite
and playlist entry builders, the per-item user-data body, labels, and
the loader the CLI hands over.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .client import MigrateError

BUNDLE_SCHEMA = "aiopass.migrate/1"
_KIND_BY_TYPE = {"Movie": "movie", "Series": "series", "Episode": "episode"}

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


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _likes(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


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


def load_bundle(path: str) -> dict:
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
