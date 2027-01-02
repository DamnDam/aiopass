"""The profile-migration CLI against a stubbed Jellyfin surface."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn

from aiopass import migrate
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
    assert bundle["schema"] == migrate.BUNDLE_SCHEMA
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
