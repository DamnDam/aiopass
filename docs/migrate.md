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

## Limitations

The tool works within what the Jellyfin surface's listings expose, and
upstream stamps watch state its own way:

- **Watch times**: a fully played title is stamped with the import time —
  only in-progress positions keep their original watch date. A play count
  above one normalises to one.
- **Drops**: on a series, a dislike is the drop; `import` models a dropped
  series as a dislike.
- **Listings**: favourites come from their own listing (the history listing
  carries played or in-progress rows only; the favourites listing caps at
  500), so a favourite with no watch activity exports fine. No listing
  exposes a rating or a drop on a title with no watch activity and no
  favourite row: such a title stays out of a bundle, and survives a `clear`.
- **PIN-locked profiles** are refused — the tool holds no PINs.
- **Display preferences**: `clear` resets the `emby` client key's display
  preferences (the one `--prefs-client` defaults to) and the stored user
  configuration as a whole; display preferences kept for another client
  key survive.

## Command reference

`aiopass-migrate {export,import,clear}` (`python -m aiopass.migrate` is the
same tool; `--help` on any command repeats this list). Every phase shows a
progress bar with a rate and estimate (silent when not on a terminal);
writes are idempotent, so an interrupted `import` can be re-run, and
playlists are matched by name and replaced rather than duplicated. The
three commands share these options:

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

## Running from Docker

With the provided compose setup, the image the service runs already holds
the tool; the image's default command only starts uvicorn, so override the
entrypoint. `docker compose run` carries the service's environment, secrets
and data volume, so the credential resolves itself and the bundle travels
through `/data` (a container that exits with the run loses everything
written straight to it):

```sh
# export: --url defaults to the service's AIO_URL
docker compose run --rm --entrypoint aiopass-migrate aiopass \
    export --credential-file /run/secrets/aio_credential \
    --profile Alice --out /data/aiopass-migrate-Alice.json

# fetch the bundle out of the data volume
docker compose run --rm --entrypoint cat aiopass \
    /data/aiopass-migrate-Alice.json > aiopass-migrate-Alice.json

# import (for another instance, add --url https://aio2.example)
docker compose run --rm --entrypoint aiopass-migrate aiopass \
    import --credential-file /run/secrets/aio_credential \
    --profile Bob /data/aiopass-migrate-Alice.json
```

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
