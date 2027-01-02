"""The import phase: resolve bundle entries on the target and write them."""

from __future__ import annotations

from collections import Counter
from typing import Any

from tqdm import tqdm

from .bundle import _hex32, _label, _playlist_entry, user_data_body
from .clear import _clear_profile
from .client import JELLYFIN, Upstream, _bar, _paged_list, _try_post, log

PLAYLIST_ITEM_LIMIT = 1000


def _same_instance(bundle: dict, up: Upstream) -> bool:
    """The export came from this very instance (credential uuid, case-folded)."""
    return (
        str(bundle.get("source", {}).get("uuid", "")).casefold()
        == up.uuid.casefold()
    )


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

