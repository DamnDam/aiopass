"""A fake AIOStreams Jellyfin surface for the migration CLI's tests.

Real request/response shapes only, matching what the upstream routes
answer: session sign-in, the /AIOStreams/History row listing, the batched
Items reads, per-item UserData writes, preferences, and playlists.
tests/stub_upstream.py covers the web app's /api/v1 needs instead.
"""

from __future__ import annotations

import base64
import copy
from datetime import datetime

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

UUID = "11111111-2222-3333-4444-555555555555"
PASSWORD = "p"
NOW_MS = 1_700_000_000_000

MOVIE_ID = "a100ff00ff00ff00ff00ff00ff00ff00"  # a1 = packed: travels anywhere
EPISODE_ID = "b211ee11ee11ee11ee11ee11ee11ee11"  # b2 = hashed: this instance only
SERIES_ID = "b222dd22dd22dd22dd22dd22dd22dd22"
DELTA_ID = "a144ee44ee44ee44ee44ee44ee44ee44"

USERS = {
    "": ("o" * 32, "My Config"),
    "alice": ("a" * 32, "Alice"),
    "bob": ("b" * 32, "Bob"),
    "carol": ("c" * 32, "Carol"),
}
LOCKED = {"carol"}
# Item ids whose UserData write answers 404, to exercise failure handling.
FAIL_ON: set[str] = set()

MOVIE = {
    "Id": MOVIE_ID,
    "Type": "Movie",
    "Name": "Alpha",
    "ProviderIds": {"Imdb": "tt0000001"},
    "itemKey": "m|tt0000001",
}
SERIES = {
    "Id": SERIES_ID,
    "Type": "Series",
    "Name": "Beta",
    "ProviderIds": {"Imdb": "tt0000002"},
    "itemKey": "s|tt0000002",
}
EPISODE_1 = {
    "Id": EPISODE_ID,
    "Type": "Episode",
    "Name": "Pilot",
    "SeriesName": "Beta",
    "SeriesId": SERIES_ID,
    "ParentIndexNumber": 1,
    "IndexNumber": 1,
    "ProviderIds": {"Imdb": "tt0000002"},
    "itemKey": "e|tt0000002:1:1",
}
EPISODE_2 = {
    "Id": "b244bb44bb44bb44bb44bb44bb44bb44",
    "Type": "Episode",
    "Name": "Second",
    "SeriesName": "Beta",
    "SeriesId": SERIES_ID,
    "ParentIndexNumber": 1,
    "IndexNumber": 2,
    "ProviderIds": {"Imdb": "tt0000002"},
    "itemKey": "e|tt0000002:1:2",
}
DELTA = {
    "Id": DELTA_ID,
    "Type": "Movie",
    "Name": "Delta",
    "ProviderIds": {"Imdb": "tt0000004"},
    "itemKey": "m|tt0000004",
}
LIBRARY = [MOVIE, SERIES, EPISODE_1, EPISODE_2, DELTA]

ALICE_ROWS = [
    {
        "itemKey": "m|tt0000001",
        "kind": "movie",
        "played": True,
        "playCount": 2,
        "positionMs": 0,
        "durationMs": 5_400_000,
        "favorite": False,
        "lastPlayedAt": NOW_MS,
        "sortAt": NOW_MS,
        "origin": "local",
        "item": dict(MOVIE, itemKey=None),
    },
    {
        "itemKey": "m|tt0000004",
        "kind": "movie",
        "played": True,
        "playCount": 1,
        "positionMs": 0,
        "durationMs": 4_000_000,
        "favorite": False,
        "lastPlayedAt": NOW_MS - 10_000_000,
        "sortAt": NOW_MS - 10_000_000,
        "origin": "local",
        "item": dict(DELTA, itemKey=None),
    },
    {
        "itemKey": "e|tt0000002:1:1",
        "kind": "episode",
        "played": False,
        "playCount": 1,
        "positionMs": 600_000,
        "durationMs": 1_800_000,
        "favorite": False,
        "lastPlayedAt": NOW_MS - 3_600_000,
        "sortAt": NOW_MS - 3_600_000,
        "origin": "local",
        "item": dict(EPISODE_1, itemKey=None),
    },
    {
        "itemKey": "se|tt0000002:1",
        "kind": "season",
        "played": False,
        "playCount": 0,
        "positionMs": 0,
        "durationMs": 0,
        "favorite": False,
        "lastPlayedAt": None,
        "sortAt": NOW_MS - 9_000_000,
        "origin": "local",
        "item": {"Id": "b255aa55bbcc55aa55bbcc55aa55bbcc", "Type": "Season", "Name": "Season 1", "SeriesName": "Beta", "itemKey": None},
    },
]

# A favorite with no watch activity lives only here: the history listing
# carries played or in-progress rows, as upstream's listHistory does.
FAVORITE_ONLY = [SERIES_ID]

ALICE_RATINGS = {
    MOVIE_ID: {"Rating": 7.5},
    SERIES_ID: {"Rating": 8.0},
    DELTA_ID: {"Likes": True},
}

PRISTINE = {
    "rows": {
        "alice": ALICE_ROWS,
        "bob": [],
        "carol": [],
        "": [],
    },
    "ratings": {"alice": ALICE_RATINGS, "bob": {}, "carol": {}, "": {}},
    "favorites": {
        "alice": FAVORITE_ONLY,
        "bob": [],
        "carol": [],
        "": [],
    },
    "playlists": {
        "alice": [{"id": "pl" + "0" * 30, "name": "Best of", "items": [MOVIE_ID, EPISODE_ID]}],
        "bob": [],
        "carol": [],
        "": [],
    },
    "configs": {
        "alice": {"SubtitleLanguagePreference": "en", "SubtitleMode": "OnlyForced"},
        "bob": {},
        "carol": {},
        "": {},
    },
    "display": {
        "alice": {"emby": {"CustomPrefs": {"home": "library"}}},
        "bob": {},
        "carol": {},
        "": {},
    },
    "calls": [],
}
STATE = {}


def reset() -> None:
    """Restores every table in place: the module-level aliases stay valid."""
    global _PLAYLIST_SEQ
    FAIL_ON.clear()
    fresh = copy.deepcopy(PRISTINE)
    for key, value in fresh.items():
        held = STATE.setdefault(key, copy.deepcopy(value))
        if isinstance(value, dict):
            held.clear()
            held.update(value)
        else:
            held.clear()
            held.extend(value)
    _PLAYLIST_SEQ = 0


reset()

ROWS: dict = STATE["rows"]
RATINGS: dict = STATE["ratings"]
FAVORITES: dict = STATE["favorites"]
PLAYLISTS: dict = STATE["playlists"]
CONFIGS: dict = STATE["configs"]
DISPLAY: dict = STATE["display"]
CALLS: list = STATE["calls"]

TOKENS: dict[str, str] = {}
DISPLAY_DEFAULTS = {"SubtitleMode": "Default"}
_PLAYLIST_SEQ = 0


def _caller(request: Request) -> str | None:
    return TOKENS.get(request.headers.get("x-mediabrowser-token", ""))


def _guard(request: Request) -> str:
    profile = _caller(request)
    if profile is None:
        raise _Unauthorized()
    return profile


def _own_uid(profile: str) -> str:
    return USERS[profile][0]


class _Unauthorized(Exception):
    pass


@app.exception_handler(_Unauthorized)
async def _unauthorized(request: Request, exc: _Unauthorized) -> JSONResponse:
    return JSONResponse({"Message": "Unauthorized"}, status_code=401)


@app.post("/jellyfin/Users/AuthenticateByName")
async def authenticate(request: Request) -> JSONResponse:
    body = await request.json()
    username = str(body.get("Username", ""))
    if str(body.get("Pw", "")) != PASSWORD:
        return JSONResponse(
            {"Message": "Invalid username or password"}, status_code=401
        )
    uuid, _, wanted = username.partition("/")
    if uuid.strip().lower() != UUID.lower():
        return JSONResponse(
            {"Message": "Invalid username or password"}, status_code=401
        )
    wanted = wanted.strip().lower()
    profile = ""
    if wanted:
        profile = next(
            (p for p in ("alice", "bob", "carol") if p == wanted or USERS[p][1].lower() == wanted),
            None,
        )
        if profile is None:
            return JSONResponse(
                {"Message": "Invalid username or password"}, status_code=401
            )
    if profile in LOCKED:
        return JSONResponse({"Message": "PIN required"}, status_code=401)
    token = f"tok-{profile or 'owner'}"
    TOKENS[token] = profile
    return JSONResponse(
        {
            "User": {"Id": _own_uid(profile), "Name": USERS[profile][1]},
            "AccessToken": token,
        }
    )


@app.get("/jellyfin/Users/Me")
async def me(request: Request) -> JSONResponse:
    profile = _guard(request)
    return JSONResponse({"User": {"Id": _own_uid(profile), "Name": USERS[profile][1]}})


@app.get("/jellyfin/AIOStreams/History")
async def history(request: Request) -> JSONResponse:
    profile = _guard(request)
    wanted = request.query_params.get("userId")
    if wanted != _own_uid(profile):
        return JSONResponse({"Message": "User not found"}, status_code=404)
    # As upstream's listHistory: only played or in-progress rows are listed.
    rows = sorted(
        (r for r in ROWS[profile] if r["played"] or r["positionMs"] > 0),
        key=lambda row: -row["sortAt"],
    )
    limit = max(1, int(request.query_params.get("limit", "50")))
    cursor = request.query_params.get("cursor")
    start = int(base64.urlsafe_b64decode(cursor).decode()) if cursor else 0
    page = rows[start : start + limit]
    nxt = start + limit if start + limit < len(rows) else None
    encoded = (
        base64.urlsafe_b64encode(str(nxt).encode()).decode() if nxt is not None else None
    )
    return JSONResponse({"items": page, "cursor": encoded})


@app.post("/jellyfin/AIOStreams/History/Clear")
async def clear_history(request: Request) -> JSONResponse:
    profile = _guard(request)
    if (await request.json()).get("userId") != _own_uid(profile):
        return JSONResponse({"Message": "User not found"}, status_code=404)
    # As upstream's clearPlayback: rows that carry nothing but watch
    # state are deleted, the rest survive as unwatched shells.
    survivors: list[dict] = []
    cleared = 0
    for row in ROWS[profile]:
        watched = row["played"] or row["positionMs"] > 0 or row["playCount"] > 0
        if not watched:
            survivors.append(row)
            continue
        cleared += 1
        if (
            row.get("favorite")
            or row.get("dropped")
            or row.get("rating") is not None
            or row.get("likes") is not None
        ):
            row["played"] = False
            row["playCount"] = 0
            row["positionMs"] = 0
            row["lastPlayedAt"] = None
            survivors.append(row)
    ROWS[profile] = survivors
    return JSONResponse({"cleared": cleared})


def _page(params, items: list[dict]) -> dict:
    start = int(params.get("StartIndex") or 0)
    limit = int(params.get("Limit") or 100)
    return {
        "Items": items[start : start + limit],
        "TotalRecordCount": len(items),
        "StartIndex": start,
    }


@app.get("/jellyfin/Users/{uid}/Items")
async def items(uid: str, request: Request) -> JSONResponse:
    profile = _guard(request)
    if uid != _own_uid(profile):
        return JSONResponse({"Message": "User not found"}, status_code=404)
    filters = [
        f.casefold() for f in request.query_params.get("Filters", "").split(",")
    ]
    if "isfavorite" in filters:
        found = [
            {
                **{key: value for key, value in lib.items() if key != "itemKey"},
                "UserData": dict(RATINGS[profile].get(lib["Id"], {})),
            }
            for lib in LIBRARY
            if lib["Id"] in FAVORITES[profile]
        ]
        return JSONResponse(_page(request.query_params, found))
    ids = request.query_params.get("Ids")
    if ids:
        found = []
        for item_id in ids.split(","):
            lib = next((i for i in LIBRARY if i["Id"] == item_id), None)
            if lib:
                item = dict(lib)
                item.pop("itemKey", None)
                item["UserData"] = dict(RATINGS[profile].get(item_id, {}))
                found.append(item)
        return JSONResponse({"Items": found, "TotalRecordCount": len(found), "StartIndex": 0})
    if request.query_params.get("IncludeItemTypes") == "Playlist":
        return JSONResponse(
            {
                "Items": [
                    {
                        "Id": pl["id"],
                        "Name": pl["name"],
                        "ChildCount": len(pl["items"]),
                    }
                    for pl in PLAYLISTS[profile]
                ],
                "TotalRecordCount": len(PLAYLISTS[profile]),
                "StartIndex": 0,
            }
        )
    parent = request.query_params.get("ParentId")
    if parent:
        found = [
            {key: value for key, value in lib.items() if key != "itemKey"}
            for lib in LIBRARY
            if lib.get("SeriesId") == parent and lib.get("Type") == "Episode"
        ]
        return JSONResponse(_page(request.query_params, found))
    term = request.query_params.get("SearchTerm")
    if term:
        types = (request.query_params.get("IncludeItemTypes") or "").split(",")
        hits = []
        for lib in LIBRARY:
            if term.casefold() not in str(lib.get("Name", "")).casefold():
                continue
            if types[0] and types[0] != lib.get("Type"):
                continue
            item = dict(lib)
            item.pop("itemKey", None)
            hits.append(item)
        return JSONResponse({"Items": hits, "TotalRecordCount": len(hits), "StartIndex": 0})
    return JSONResponse({"Items": [], "TotalRecordCount": 0, "StartIndex": 0})


@app.get("/jellyfin/Playlists/{pid}/Items")
async def playlist_items(pid: str, request: Request) -> JSONResponse:
    profile = _guard(request)
    playlist = next((pl for pl in PLAYLISTS[profile] if pl["id"] == pid), None)
    if playlist is None:
        return JSONResponse({"Message": "Playlist not found"}, status_code=404)
    by_id = {lib["Id"]: lib for lib in LIBRARY}
    entries = []
    for item_id in playlist["items"]:
        lib = by_id.get(item_id)
        if lib:
            entries.append({key: value for key, value in lib.items() if key != "itemKey"})
    return JSONResponse({"Items": entries, "TotalRecordCount": len(entries), "StartIndex": 0})


@app.post("/jellyfin/Playlists")
async def create_playlist(request: Request) -> JSONResponse:
    profile = _guard(request)
    body = await request.json()
    name = str(body.get("Name") or "").strip()
    if not name:
        return JSONResponse({"Message": "A playlist needs a name"}, status_code=400)
    ids = [i for i in body.get("Ids") or [] if isinstance(i, str)]
    global _PLAYLIST_SEQ
    playlist_id = f"pl{_PLAYLIST_SEQ:030d}"
    _PLAYLIST_SEQ += 1
    PLAYLISTS[profile].append({"id": playlist_id, "name": name, "items": ids})
    return JSONResponse({"Id": playlist_id})


@app.post("/jellyfin/Playlists/{pid}")
async def update_playlist(pid: str, request: Request) -> Response:
    profile = _guard(request)
    playlist = next((pl for pl in PLAYLISTS[profile] if pl["id"] == pid), None)
    if playlist is None:
        return JSONResponse({"Message": "Playlist not found"}, status_code=404)
    body = await request.json()
    if "Ids" in body:
        playlist["items"] = [i for i in body.get("Ids") or [] if isinstance(i, str)]
    if body.get("Name"):
        playlist["name"] = str(body["Name"])
    return Response(status_code=204)


@app.get("/jellyfin/Users/{uid}/Configuration")
async def get_configuration(uid: str, request: Request) -> JSONResponse:
    profile = _guard(request)
    if uid != _own_uid(profile):
        return JSONResponse({"Message": "User not found"}, status_code=404)
    return JSONResponse(dict(CONFIGS[profile]))


@app.post("/jellyfin/Users/{uid}/Configuration")
async def set_configuration(uid: str, request: Request) -> Response:
    profile = _guard(request)
    if uid != _own_uid(profile):
        return JSONResponse({"Message": "User not found"}, status_code=404)
    CONFIGS[profile] = dict(await request.json())
    return Response(status_code=204)


@app.get("/jellyfin/DisplayPreferences/usersettings")
async def get_display(request: Request) -> JSONResponse:
    profile = _guard(request)
    if request.query_params.get("userId") != _own_uid(profile):
        return JSONResponse({"Message": "User not found"}, status_code=404)
    client = request.query_params.get("client", "emby")
    stored = DISPLAY[profile].get(client) or {}
    return JSONResponse({**DISPLAY_DEFAULTS, **stored})


@app.post("/jellyfin/DisplayPreferences/usersettings")
async def set_display(request: Request) -> Response:
    profile = _guard(request)
    if request.query_params.get("userId") != _own_uid(profile):
        return JSONResponse({"Message": "User not found"}, status_code=404)
    client = request.query_params.get("client", "emby")
    DISPLAY[profile][client] = dict(await request.json())
    return Response(status_code=204)


@app.post("/jellyfin/Users/{uid}/Items/{item_id}/UserData")
async def set_userdata(uid: str, item_id: str, request: Request) -> JSONResponse:
    profile = _guard(request)
    if uid != _own_uid(profile):
        return JSONResponse({"Message": "User not found"}, status_code=404)
    body = await request.json()
    if item_id in FAIL_ON:
        return JSONResponse({"Message": "Item not found"}, status_code=404)
    CALLS.append({"profile": profile, "itemId": item_id, "body": body})
    row: dict | None = next(
        (r for r in ROWS[profile] if (r.get("item") or {}).get("Id") == item_id), None
    )
    lib = next((i for i in LIBRARY if i["Id"] == item_id), None)
    if row is None and lib is not None:
        row = {
            "itemKey": lib.get("itemKey"),
            "kind": {"Movie": "movie", "Series": "series"}.get(
                lib["Type"], "episode"
            ),
            "played": False,
            "playCount": 0,
            "positionMs": 0,
            "durationMs": 0,
            "favorite": False,
            "lastPlayedAt": None,
            "sortAt": NOW_MS,
            "origin": "local",
            "item": {k: v for k, v in lib.items() if k != "itemKey"},
        }
        ROWS[profile].append(row)
    if row is None:
        return JSONResponse({"Message": "Item not found"}, status_code=404)
    lib_type = (row.get("item") or {}).get("Type")
    if body.get("Played") is True:
        if not row["played"]:
            row["playCount"] += 1  # 'if-unplayed', as upstream does
        row["played"] = True
        row["positionMs"] = 0
        row["lastPlayedAt"] = NOW_MS
    if body.get("IsFavorite") is True:
        row["favorite"] = True
        if item_id not in FAVORITES[profile]:
            FAVORITES[profile].append(item_id)
    # The stored view the Ids fetches serve, as upstream's listings do:
    # a numeric rating replaces a like, and a series drop reads as false.
    if isinstance(body.get("Rating"), (int, float)):
        row["rating"] = body["Rating"]
        row["likes"] = None
        view = RATINGS[profile].setdefault(item_id, {})
        view["Rating"] = body["Rating"]
        view.pop("Likes", None)
    elif isinstance(body.get("Likes"), bool):
        row["likes"] = body["Likes"]
        view = RATINGS[profile].setdefault(item_id, {})
        view["Likes"] = body["Likes"]
        # A series dislike is the drop, as upstream models it.
        if lib_type == "Series" and body["Likes"] is False:
            row["dropped"] = True
            row["likes"] = None
    ticks = body.get("PlaybackPositionTicks")
    if isinstance(ticks, (int, float)):
        row["positionMs"] = int(ticks) // 10_000
        played_at = body.get("LastPlayedDate")
        try:
            row["lastPlayedAt"] = int(
                datetime.fromisoformat(played_at).timestamp() * 1000
            )
        except (TypeError, ValueError):
            row["lastPlayedAt"] = NOW_MS
    return JSONResponse({})


@app.delete("/jellyfin/Users/{uid}/FavoriteItems/{item_id}")
async def unfavorite(uid: str, item_id: str, request: Request) -> JSONResponse:
    profile = _guard(request)
    if uid != _own_uid(profile):
        return JSONResponse({"Message": "User not found"}, status_code=404)
    if item_id in FAVORITES[profile]:
        FAVORITES[profile].remove(item_id)
    row = next(
        (r for r in ROWS[profile] if (r.get("item") or {}).get("Id") == item_id),
        None,
    )
    if row is not None:
        row["favorite"] = False
    return JSONResponse({"IsFavorite": False})


@app.delete("/jellyfin/Users/{uid}/Items/{item_id}/Rating")
async def clear_rating(uid: str, item_id: str, request: Request) -> JSONResponse:
    profile = _guard(request)
    if uid != _own_uid(profile):
        return JSONResponse({"Message": "User not found"}, status_code=404)
    RATINGS[profile].pop(item_id, None)
    row = next(
        (r for r in ROWS[profile] if (r.get("item") or {}).get("Id") == item_id),
        None,
    )
    if row is not None:
        row["rating"] = None
        row["likes"] = None
        # Clearing the rating un-drops a series, as upstream does.
        row["dropped"] = False
    return JSONResponse({})


@app.delete("/jellyfin/Items/{item_id}")
async def delete_item(item_id: str, request: Request) -> Response:
    profile = _guard(request)
    playlist = next(
        (pl for pl in PLAYLISTS[profile] if pl["id"] == item_id), None
    )
    if playlist is None:
        return JSONResponse({"Message": "Item not found"}, status_code=404)
    PLAYLISTS[profile].remove(playlist)
    return Response(status_code=204)
