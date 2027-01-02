"""The profile-migration CLI against a stubbed Jellyfin surface."""

from __future__ import annotations

import copy
import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn

from aiopass import migrate
from aiopass.migrate import apply, clear, client, export
from aiopass.migrate.bundle import BUNDLE_SCHEMA
from tests import stub_jellyfin as stub

CREDENTIAL = f"{stub.UUID}:{stub.PASSWORD}"


@pytest.fixture()
def server() -> Iterator[str]:
    stub.reset()
    config = uvicorn.Config(
        stub.app, host="127.0.0.1", port=0, log_level="error", lifespan="off"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("stub server did not start")
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


def _bundle(server: str, tmp_path: Path, profile: str = "alice") -> dict:
    path = tmp_path / "bundle.json"
    assert (
        migrate.main(
            [
                "export",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                profile,
                "--out",
                str(path),
            ]
        )
        == 0
    )
    return json.loads(path.read_text())


def _rows(profile: str) -> dict:
    return {row["itemKey"]: row for row in stub.ROWS[profile]}


def test_export_captures_rows_ratings_preferences_and_playlist(
    server: str, tmp_path: Path
) -> None:
    bundle = _bundle(server, tmp_path)
    assert bundle["schema"] == BUNDLE_SCHEMA
    assert bundle["source"]["profile"] == "alice"
    # The history listing carries played and in-progress rows only; the
    # favorite-only series has no watch row, so its itemKey is None.
    entries = {row["itemKey"]: row for row in bundle["items"]}
    assert set(entries) == {"m|tt0000001", "m|tt0000004", "e|tt0000002:1:1", None}
    movie = entries["m|tt0000001"]
    assert movie["userData"]["playCount"] == 2
    assert movie["userData"]["played"] is True
    assert movie["userData"]["rating"] == 7.5
    delta = entries["m|tt0000004"]
    assert delta["userData"]["played"] is True
    assert delta["userData"]["likes"] is True
    assert delta["userData"]["rating"] is None
    episode = entries["e|tt0000002:1:1"]
    assert episode["userData"]["positionMs"] == 600_000
    assert episode["userData"]["lastPlayedAt"] == stub.NOW_MS - 3_600_000
    assert episode["item"]["SeriesName"] == "Beta"
    # The favorite-only series comes from the favorites sweep instead.
    favourites = [row for row in bundle["items"] if row["userData"]["favorite"]]
    assert len(favourites) == 1
    series = favourites[0]
    assert series["item"]["Id"] == stub.SERIES_ID
    assert series["kind"] == "series"
    assert series["item"]["Name"] == "Beta"
    assert series["userData"]["rating"] == 8.0
    # Aggregate rows (seasons) ride neither listing.
    assert not any(row["kind"] == "season" for row in bundle["items"])
    assert bundle["preferences"]["configuration"]["SubtitleMode"] == "OnlyForced"
    assert bundle["preferences"]["displayPreferences"]["emby:usersettings"][
        "CustomPrefs"
    ] == {"home": "library"}
    assert len(bundle["playlists"]) == 1
    playlist = bundle["playlists"][0]
    assert playlist["name"] == "Best of"
    assert [entry["Id"] for entry in playlist["entries"]] == [
        stub.MOVIE_ID,
        stub.EPISODE_ID,
    ]


def test_import_round_trip(server: str, tmp_path: Path) -> None:
    path = tmp_path / "bundle.json"
    _bundle(server, tmp_path)  # writes the file
    stub.CALLS.clear()
    assert (
        migrate.main(
            [
                "import",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "bob",
                str(path),
            ]
        )
        == 0
    )
    rows = _rows("bob")
    movie = rows["m|tt0000001"]
    assert movie["played"] is True
    assert movie["playCount"] == 1  # normalised from 2, as upstream does
    assert movie["rating"] == 7.5
    assert rows["m|tt0000004"]["likes"] is True
    episode = rows["e|tt0000002:1:1"]
    assert episode["positionMs"] == 600_000
    # In-progress positions keep their original watch date.
    assert episode["lastPlayedAt"] == stub.NOW_MS - 3_600_000
    series = rows["s|tt0000002"]
    assert series["favorite"] is True
    assert series["rating"] == 8.0
    assert stub.SERIES_ID in stub.FAVORITES["bob"]
    assert stub.CONFIGS["bob"] == stub.CONFIGS["alice"]
    # The import re-posts the exported (defaults-merged) body, so the
    # target's stored copy carries the defaults too.
    assert stub.DISPLAY["bob"]["emby"] == {
        **stub.DISPLAY_DEFAULTS,
        **stub.DISPLAY["alice"]["emby"],
    }
    playlists = stub.PLAYLISTS["bob"]
    assert len(playlists) == 1
    assert playlists[0]["name"] == "Best of"
    assert playlists[0]["items"] == [stub.MOVIE_ID, stub.EPISODE_ID]


def test_reimport_is_idempotent(server: str, tmp_path: Path) -> None:
    path = tmp_path / "bundle.json"
    _bundle(server, tmp_path)
    for _ in range(2):
        stub.CALLS.clear()
        assert (
            migrate.main(
                [
                    "import",
                    "--url",
                    server,
                    "--credential",
                    CREDENTIAL,
                    "--profile",
                    "bob",
                    str(path),
                ]
            )
            == 0
        )
    rows = _rows("bob")
    assert rows["m|tt0000001"]["playCount"] == 1
    assert stub.FAVORITES["bob"] == [stub.SERIES_ID]
    assert len(stub.PLAYLISTS["bob"]) == 1
    assert stub.PLAYLISTS["bob"][0]["items"] == [stub.MOVIE_ID, stub.EPISODE_ID]


def test_clear_wipes_everything_without_a_bundle(server: str, tmp_path: Path) -> None:
    path = tmp_path / "bundle.json"
    _bundle(server, tmp_path)
    assert (
        migrate.main(
            [
                "import",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "bob",
                str(path),
            ]
        )
        == 0
    )
    stub.CALLS.clear()
    assert (
        migrate.main(
            [
                "clear",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "bob",
            ]
        )
        == 0
    )
    # Only the unwatched series shell survives; the watched movie and
    # episode rows were deleted outright, as upstream deletes them.
    assert [row["item"]["Id"] for row in stub.ROWS["bob"]] == [stub.SERIES_ID]
    shell = stub.ROWS["bob"][0]
    assert (
        shell["played"] is False
        and shell["playCount"] == 0
        and shell["positionMs"] == 0
        and shell["lastPlayedAt"] is None
        and shell["favorite"] is False
        and shell["rating"] is None
        and shell["likes"] is None
        and shell["dropped"] is False
    )
    assert stub.FAVORITES["bob"] == []
    assert stub.RATINGS["bob"] == {}
    assert stub.PLAYLISTS["bob"] == []
    assert stub.CONFIGS["bob"] == clear._DEFAULT_CONFIGURATION
    assert stub.DISPLAY["bob"]["emby"] == {}
    assert stub.CALLS == []


def test_clear_dry_run_writes_nothing(server: str, tmp_path: Path) -> None:
    path = tmp_path / "bundle.json"
    _bundle(server, tmp_path)
    assert (
        migrate.main(
            [
                "import",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "bob",
                str(path),
            ]
        )
        == 0
    )
    stub.CALLS.clear()
    before = copy.deepcopy(stub.STATE)
    assert (
        migrate.main(
            [
                "clear",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "bob",
                "--dry-run",
            ]
        )
        == 0
    )
    assert copy.deepcopy(stub.STATE) == before


def test_import_clear_wipes_the_target_first(server: str, tmp_path: Path) -> None:
    path = tmp_path / "bundle.json"
    bundle = _bundle(server, tmp_path)
    assert (
        migrate.main(
            [
                "import",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "bob",
                str(path),
            ]
        )
        == 0
    )
    bundle["items"] = [
        entry for entry in bundle["items"] if entry["itemKey"] != "m|tt0000004"
    ]
    path.write_text(json.dumps(bundle))
    assert (
        migrate.main(
            [
                "import",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "bob",
                "--clear",
                str(path),
            ]
        )
        == 0
    )
    rows = _rows("bob")
    # The wipe ran before the apply: Delta is gone for good.
    assert "m|tt0000004" not in rows
    assert rows["m|tt0000001"]["played"] is True
    assert rows["e|tt0000002:1:1"]["positionMs"] == 600_000
    assert stub.FAVORITES["bob"] == [stub.SERIES_ID]
    assert stub.CONFIGS["bob"] == stub.CONFIGS["alice"]
    assert stub.PLAYLISTS["bob"][0]["items"] == [stub.MOVIE_ID, stub.EPISODE_ID]


def test_cross_instance_resolves_hashed_ids_by_search(
    server: str, tmp_path: Path
) -> None:
    path = tmp_path / "bundle.json"
    bundle = _bundle(server, tmp_path)
    bundle["source"]["uuid"] = "99999999-9999-9999-9999-999999999999"
    path.write_text(json.dumps(bundle))
    stub.CALLS.clear()
    assert (
        migrate.main(
            [
                "import",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "bob",
                str(path),
            ]
        )
        == 0
    )
    rows = _rows("bob")
    # The packed movie ids (a1…) travel; the hashed episode and series ids
    # are re-found by search (series by name, episodes by numbering).
    posted = {call["itemId"] for call in stub.CALLS}
    assert stub.MOVIE_ID in posted
    assert stub.DELTA_ID in posted
    assert stub.EPISODE_ID in posted
    assert stub.SERIES_ID in posted
    assert rows["e|tt0000002:1:1"]["positionMs"] == 600_000
    assert stub.FAVORITES["bob"] == [stub.SERIES_ID]


def test_dry_run_writes_nothing(server: str, tmp_path: Path) -> None:
    path = tmp_path / "bundle.json"
    _bundle(server, tmp_path)
    stub.CALLS.clear()
    assert (
        migrate.main(
            [
                "import",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "bob",
                "--dry-run",
                str(path),
            ]
        )
        == 0
    )
    assert stub.CALLS == []
    assert stub.ROWS["bob"] == []
    assert stub.PLAYLISTS["bob"] == []
    assert stub.CONFIGS["bob"] == {}


def test_pin_locked_profile_is_refused(server: str, tmp_path: Path) -> None:
    assert (
        migrate.main(
            [
                "export",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "carol",
                "--out",
                str(tmp_path / "x.json"),
            ]
        )
        == 1
    )


def test_owner_profile_exports_and_imports(server: str, tmp_path: Path) -> None:
    path = tmp_path / "owner.json"
    assert (
        migrate.main(
            [
                "export",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--out",
                str(path),
            ]
        )
        == 0
    )
    bundle = json.loads(path.read_text())
    assert bundle["source"]["profile"] == ""
    assert bundle["source"]["profileName"] == "My Config"
    assert bundle["items"] == []  # the stub gives the owner no history
    before = _rows("alice")
    stub.CALLS.clear()
    assert (
        migrate.main(
            [
                "import",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "alice",
                str(path),
            ]
        )
        == 0
    )
    assert _rows("alice") == before  # an empty bundle touches nothing
    assert stub.CALLS == []


def test_failed_row_write_is_counted_and_skipped(
    server: str, tmp_path: Path
) -> None:
    path = tmp_path / "bundle.json"
    _bundle(server, tmp_path)
    stub.FAIL_ON = {stub.MOVIE_ID}
    assert (
        migrate.main(
            [
                "import",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "bob",
                str(path),
            ]
        )
        == 1  # a failed write fails the run, after finishing the rest
    )
    rows = _rows("bob")
    assert stub.MOVIE_ID not in {row["item"]["Id"] for row in stub.ROWS["bob"]}
    # Everything else was still applied.
    assert rows["e|tt0000002:1:1"]["positionMs"] == 600_000
    assert stub.SERIES_ID in stub.FAVORITES["bob"]
    assert len(stub.PLAYLISTS["bob"]) == 1


def test_playlist_only_import_succeeds(server: str, tmp_path: Path) -> None:
    path = tmp_path / "bundle.json"
    bundle = _bundle(server, tmp_path)
    bundle["items"] = []
    path.write_text(json.dumps(bundle))
    assert (
        migrate.main(
            [
                "import",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "bob",
                str(path),
            ]
        )
        == 0
    )
    assert len(stub.PLAYLISTS["bob"]) == 1


def test_history_cursor_that_never_advances_stops() -> None:
    class FakeUp:
        user_id = "u"
        calls = 0

        def get_json(self, path: str, params: dict | None = None) -> dict:
            FakeUp.calls += 1
            return {
                "items": [
                    {
                        "itemKey": "m|tt0000001",
                        "kind": "movie",
                        "played": True,
                        "playCount": 1,
                        "positionMs": 0,
                        "durationMs": 0,
                        "favorite": False,
                        "lastPlayedAt": None,
                        "sortAt": 1,
                        "origin": "local",
                        "item": {"Id": stub.MOVIE_ID, "Type": "Movie"},
                    }
                ],
                "cursor": "same-cursor",
            }

    rows = export._read_history(FakeUp())  # type: ignore[arg-type]
    # Two pages, then the second identical cursor stops the loop.
    assert len(rows) == 2
    assert FakeUp.calls == 2


def test_backoff_honours_retry_after_or_the_limiter_window() -> None:
    import httpx

    up = client.Upstream.__new__(client.Upstream)  # no network needed
    retry = httpx.Response(429, headers={"Retry-After": "7"})
    assert up._backoff(retry) == 7.0
    assert up._backoff(httpx.Response(429)) == client.RATE_LIMIT_WINDOW + 0.5
    assert (
        up._backoff(httpx.Response(429, headers={"Retry-After": "soon"}))
        == client.RATE_LIMIT_WINDOW + 0.5
    )


def test_match_matches_provider_ids_case_insensitively() -> None:
    candidates = [
        {
            "Id": stub.MOVIE_ID,
            "Name": "Alpha",
            "ProviderIds": {"imdb": "TT0000001"},
        }
    ]
    assert (
        apply._match(candidates, "Wrong Name", {"Imdb": "tt0000001"})
        == stub.MOVIE_ID
    )


def test_same_instance_compares_uuid_case_insensitively() -> None:
    class FakeUp:
        uuid = "11111111-2222-3333-4444-555555555555"

    bundle = {"source": {"uuid": "11111111-2222-3333-4444-555555555555".upper()}}
    assert apply._same_instance(bundle, FakeUp()) is True


def test_bad_credential_fails(server: str, tmp_path: Path) -> None:
    assert (
        migrate.main(
            [
                "export",
                "--url",
                server,
                "--credential",
                f"{stub.UUID}:wrong",
                "--out",
                str(tmp_path / "x.json"),
            ]
        )
        == 1
    )


def test_unknown_profile_fails(server: str, tmp_path: Path) -> None:
    assert (
        migrate.main(
            [
                "export",
                "--url",
                server,
                "--credential",
                CREDENTIAL,
                "--profile",
                "nobody",
                "--out",
                str(tmp_path / "x.json"),
            ]
        )
        == 1
    )
