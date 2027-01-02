"""The operator CLI: argument parsing and the export, import and clear commands."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from aiopass.config import ConfigError, read_secret_file

from .apply import apply_bundle
from .bundle import load_bundle
from .clear import _clear_profile
from .client import DEFAULT_DELAY, MigrateError, Upstream, log
from .export import _default_out_path, export_profile


def _load_credential(args: argparse.Namespace) -> str:
    if args.credential_file:
        try:
            return read_secret_file(args.credential_file, "credential file")
        except ConfigError as exc:
            raise MigrateError(str(exc)) from exc
    if args.credential:
        return args.credential
    raise MigrateError(
        "no credential: pass --credential, --credential-file, "
        "or set AIO_CREDENTIAL"
    )


def _common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--url",
        default=os.environ.get("AIO_URL", ""),
        help="AIOStreams base URL (default: AIO_URL)",
    )
    parser.add_argument(
        "--credential",
        default=os.environ.get("AIO_CREDENTIAL", ""),
        help="configuration credential 'uuid:password' (default: AIO_CREDENTIAL; "
        "argv is visible in ps and shell history — prefer --credential-file)",
    )
    parser.add_argument(
        "--credential-file",
        default=os.environ.get("AIO_CREDENTIAL_FILE", ""),
        help="file holding the credential, as a Docker secret",
    )
    parser.add_argument(
        "--profile",
        default="",
        help="target profile name (default: the configuration's owner)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help="seconds between upstream requests (default: %(default)s)",
    )


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="aiopass-migrate",
        description="Export/import a profile's Jellyfin-side data between AIOStreams profiles.",
    )
    commands = top.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="write a bundle for one profile")
    _common_options(export)
    export.add_argument("--out", help="bundle path (default: aiopass-migrate-<profile>-<time>.json)")
    export.add_argument(
        "--prefs-client",
        default="emby",
        help="display-preferences client key to export (default: %(default)s)",
    )
    imp = commands.add_parser("import", help="apply a bundle to one profile")
    _common_options(imp)
    imp.add_argument("bundle", help="bundle file written by 'export'")
    imp.add_argument(
        "--dry-run",
        action="store_true",
        help="resolve and report, but write nothing",
    )
    imp.add_argument(
        "--clear",
        action="store_true",
        help="wipe the target profile's data before applying (history, "
        "favourites, ratings, playlists, preferences)",
    )
    wipe = commands.add_parser("clear", help="wipe one profile's data without a bundle")
    _common_options(wipe)
    wipe.add_argument(
        "--dry-run",
        action="store_true",
        help="list what would be cleared, but write nothing",
    )
    return top


def _export_command(args: argparse.Namespace, credential: str) -> int:
    up = Upstream(args.url, credential, args.profile, args.delay)
    try:
        bundle = export_profile(up, args.prefs_client)
    finally:
        up.close()
    out = Path(args.out) if args.out else _default_out_path(up.user_name or up.profile)
    out.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")
    rows = bundle["items"]
    played = sum(1 for row in rows if row["userData"]["played"])
    positions = sum(
        1
        for row in rows
        if not row["userData"]["played"] and row["userData"]["positionMs"] > 0
    )
    favourites = sum(1 for row in rows if row["userData"]["favorite"])
    print(
        f"exported {len(rows)} rows ({played} played, {positions} in progress, "
        f"{favourites} favourites), {len(bundle['playlists'])} playlists -> {out}"
    )
    return 0


def _import_command(args: argparse.Namespace, credential: str) -> int:
    bundle = load_bundle(args.bundle)
    up = Upstream(args.url, credential, args.profile, args.delay)
    try:
        log(f"importing into {up.profile or 'the owner'} ({up.user_name or 'unknown name'})")
        return apply_bundle(up, bundle, dry_run=args.dry_run, clear=args.clear)
    finally:
        up.close()


def _clear_command(args: argparse.Namespace, credential: str) -> int:
    up = Upstream(args.url, credential, args.profile, args.delay)
    try:
        log(f"clearing {up.profile or 'the owner'} ({up.user_name or 'unknown name'})")
        return 1 if _clear_profile(up, dry_run=args.dry_run) else 0
    finally:
        up.close()


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if not args.url:
        log("error: no --url given and AIO_URL is unset")
        return 2
    try:
        credential = _load_credential(args)
        if args.command == "export":
            return _export_command(args, credential)
        if args.command == "clear":
            return _clear_command(args, credential)
        return _import_command(args, credential)
    except MigrateError as exc:
        log(f"error: {exc}")
        return 1

