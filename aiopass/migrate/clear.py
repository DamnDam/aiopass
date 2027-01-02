"""The clear phase: wipe a profile's Jellyfin-side data outright.

History, favourites, ratings and drops, playlists, and the stored
preferences all go; the history clear runs last so the tags it keeps
are gone first and its rows delete outright.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from .client import (
    JELLYFIN,
    Upstream,
    _bar,
    _paged_list,
    _try_delete,
    _try_post,
)
from .export import _read_favorites, _read_history, _read_ratings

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


def _name(item: dict) -> str:
    return str(item.get("Name") or item.get("SeriesName") or item.get("Id") or "?")


def _rated(userdata: Any) -> bool:
    ud = userdata if isinstance(userdata, dict) else {}
    return isinstance(ud.get("Rating"), (int, float)) or isinstance(
        ud.get("Likes"), bool
    )


def _clear_profile(up: Upstream, *, dry_run: bool) -> int:
    """Wipes the profile's Jellyfin-side data; returns the failed-write count.

    History, favourites, ratings and drops, playlists, and the stored
    preferences all go. Display preferences reset under the `emby` client
    key, the one `export` defaults to; another client key's survive.
    The surface has no listing of ratings, so rated titles are found
    among the watched rows and the favourites — a rating on a title that
    is neither survives, as it does for exports. The history clear runs
    last, so the tags it keeps are gone first and its rows delete
    outright instead of lingering as unwatched shells.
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
    return stats["failed"]

