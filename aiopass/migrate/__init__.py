"""Move one AIOStreams profile's Jellyfin-side data to another profile.

Exports what the Jellyfin surface keeps per profile — watch history rows
(played titles and in-progress positions), favourites, ratings, playback
and display preferences, and playlists — into a portable JSON bundle, and
imports a bundle into another profile, optionally on another AIOStreams
instance. `clear` wipes one profile's Jellyfin-side data — watch history,
favourites, ratings, playlists, and the stored preferences — with no
bundle.

    uv run python -m aiopass.migrate export --url https://aio.example \
        --credential-file secrets/aio_credential --profile Alice
    uv run python -m aiopass.migrate import --url https://aio2.example \
        --credential-file secrets/aio2_credential --profile Bob bundle.json
    uv run python -m aiopass.migrate clear --url https://aio2.example \
        --credential-file secrets/aio2_credential --profile Bob

Requests are serialised and paced because AIOStreams rate-limits per
client IP. Writes are idempotent: an interrupted import can simply be
re-run, and playlists are matched by name and replaced rather than
duplicated.

Fidelity, set by the upstream's own routes: a fully played title is
stamped with the import time — only in-progress positions keep their
original watch date — and a play count above one normalises to one. On a
series a dislike is the drop, as upstream models it; a dropped series
therefore imports as one. A clear reaches what the listings show, so a
title rated or dropped with no watch activity and no favourite row
survives it.
"""

from __future__ import annotations

from .cli import main
from .client import MigrateError

__all__ = ["MigrateError", "main"]
