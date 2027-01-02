# Profile migration CLI

`aiopass/migrate/` is a small operator CLI that moves one AIOStreams
profile's Jellyfin-side data — watch history (played titles and in-progress
positions), favourites, ratings, playback and display preferences, and
playlists — to another profile, optionally on another AIOStreams instance.
It holds the same configuration credential as the container and signs in
through the Jellyfin surface itself; no API key is needed.

```sh
uv run aiopass-migrate export --url https://aio.example \
    --credential-file secrets/aio_credential --profile Alice
uv run aiopass-migrate import --url https://aio2.example \
    --credential-file secrets/aio2_credential --profile Bob \
    aiopass-migrate-Alice-20270102-120000.json
```

`aiopass-migrate` is the console script pyproject installs (`python -m
aiopass.migrate` is the same tool). From a built Docker image, override the
web-server command — the image's default CMD only runs uvicorn. The image
runs as uid 65532, so matching the host's uid keeps the bind mounts
writable; the bundle must go through one, because anything left in the
container dies with it:

```sh
# export: secrets/ mounted read-only, bundle written next to the compose file
docker run --rm --user "$(id -u):$(id -g)" \
    -v "$PWD/secrets:/secrets:ro" -v "$PWD:/w" \
    ghcr.io/damndam/aiopass:0 \
    aiopass-migrate export --url https://aio.example \
    --credential-file /secrets/aio_credential --profile Alice \
    --out /w/aiopass-migrate-Alice.json

# import: the exported bundle read from the same mount
docker run --rm --user "$(id -u):$(id -g)" \
    -v "$PWD/secrets:/secrets:ro" -v "$PWD:/w" \
    ghcr.io/damndam/aiopass:0 \
    aiopass-migrate import --url https://aio2.example \
    --credential-file /secrets/aio2_credential --profile Bob \
    /w/aiopass-migrate-Alice.json
```

`import` takes `--dry-run` (resolve and report, write nothing) and `--clear`
(wipe the target profile's data before applying — destructive). A `clear`
command does that wipe on its own, no bundle needed: watch history,
favourites, ratings, playlists, and the stored preferences go, and
`--dry-run` lists what would go. What no listing exposes — a title rated or
dropped with no watch activity and no favourite row — survives a clear, as
it stays out of a bundle. Every phase shows a
progress bar with a rate and estimate (silent when not on a terminal).
Requests are paced (`--delay`, default 0.5 s) to stay under AIOStreams'
per-IP rate limit, and writes are idempotent, so an interrupted import can
be re-run; playlists are matched by name and replaced rather than duplicated.

Fidelity follows the upstream's routes: a fully played title is stamped with
the import time (only in-progress positions keep their original watch date),
a play count above one normalises to one, and on a series a dislike is the
drop. Favourites are read from their own listing (the history listing only
carries played or in-progress rows; the favourites listing caps at 500), so
favourites with no watch activity export too. A series dropped without any
watch activity is the one shape no listing exposes, so it stays out of the
bundle. Profiles with a PIN are refused — this tool holds no PINs.
