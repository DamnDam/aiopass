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

## Command reference

`aiopass-migrate {export,import,clear}` (`python -m aiopass.migrate` is the
same tool; `--help` on any command repeats this list). The three commands
share these options:

| Option | Default | Meaning |
|---|---|---|
| `--url` | `AIO_URL` | AIOStreams base URL (public or internal) |
| `--credential` | `AIO_CREDENTIAL` | configuration credential `uuid:password`; argv is visible in `ps` and shell history — prefer `--credential-file` |
| `--credential-file` | `AIO_CREDENTIAL_FILE` | file holding the credential, as a Docker secret |
| `--profile` | the configuration's owner | target profile name |
| `--delay` | `0.5` | seconds between upstream requests (raise it when the limiter answers 429 twice) |

### export — write a bundle for one profile

| Option | Default | Meaning |
|---|---|---|
| `--out` | `aiopass-migrate-<profile>-<time>.json` | bundle path |
| `--prefs-client` | `emby` | display-preferences client key to export |

### import — apply a bundle to one profile

| Option | Meaning |
|---|---|
| `bundle` (positional) | bundle file written by `export` |
| `--dry-run` | resolve and report, but write nothing |
| `--clear` | wipe the target profile's data before applying (history, favourites, ratings, playlists, preferences) |

The run reports per-phase counts (rows written, unmatched titles, failed
writes, playlists) and names the first twenty unmatched titles.

### clear — wipe one profile's data without a bundle

| Option | Meaning |
|---|---|
| `--dry-run` | list what would be cleared, but write nothing |

## Exit codes

| Code | Meaning |
|---|---|
| `0` | success |
| `1` | operator error: unknown configuration, wrong password or unknown profile, a PIN-locked profile, an unreadable bundle, failed writes (re-run; writes are idempotent), or an import that applied nothing |
| `2` | no `--url` given and `AIO_URL` is unset (argparse usage errors exit 2 as well) |

Progress bars and log lines go to stderr; the per-run summaries (exported
rows, cleared counts, the import report) go to stdout.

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

## Bundle format

A bundle is a JSON document with `schema` set to `aiopass.migrate/1`; the
loader refuses any other schema and any missing or malformed key:

| Key | Shape | Contents |
|---|---|---|
| `schema` | string | always `aiopass.migrate/1` |
| `exportedAt` | string | ISO timestamp of the export |
| `source` | object | the exporting instance and profile: `url`, `uuid`, `profile`, `profileName`, `userId` |
| `preferences` | object | `configuration` (the user-configuration body) and `displayPreferences` keyed `"<client>:usersettings"` |
| `items` | list | one entry per watch row or favourite: `itemKey`, `kind` (`movie`, `series` or `episode`), `item` (id, type, name, series name, episode numbering, provider ids, year) and `userData` (played, playCount, positionMs, durationMs, favourite, rating, likes, lastPlayedAt, origin) |
| `playlists` | list | `name` plus `entries` in the same item shape |

`source.uuid` decides how `import` resolves entries on the target: on the
same instance the exported ids decode as-is (the hashed-id table belongs to
that instance); on another instance packed ids — marked `a1`, a pure codec
of the content descriptor — travel as-is, and everything else is re-found
by title search, best effort.
