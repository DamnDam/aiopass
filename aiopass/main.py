"""App assembly: settings, stores, the upstream pool, rendering, routers.

The routes live in aiopass/routes/ (home, profiles, operator); this module
builds the shared pieces they run on and wires them into one FastAPI app.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import __version__
from .audit import AuditLog
from .authz import Forbidden
from .config import Settings
from .config_store import ConfigStore
from .dashboard import Dashboard
from .i18n import I18n
from .mapping import MappingStore
from .overview import Overview
from .pool import UpstreamPool
from .rendering import Pages
from .routes import (
    ERROR_INTERNAL,
    ERROR_INTERNAL_MESSAGE,
    Context,
    home,
    operator,
    profiles,
)
from .upstream import AIOStreamsClient

logger = logging.getLogger("aiopass")

AUDIT_PATH = "/data/audit.jsonl"  # forced: the audit always persists to the volume
MAPPING_DB_PATH = "/data/mapping.db"  # forced: mappings live on the volume too
CONFIG_DB_PATH = "/data/configs.db"  # forced: named configurations live there too


def _require_data_mount() -> None:
    """Refuse to start unless /data is a mountpoint: the audit trail and
    the mapping database always persist there, and without a volume they
    would silently live in RAM."""
    if not os.path.ismount("/data"):
        raise RuntimeError(
            "/data is not a mountpoint — the audit trail and the mapping "
            "database must be persisted. Mount a volume there (compose.yaml "
            "does) or a tmpfs for RAM-only"
        )


def create_app(
    settings: Settings | None = None,
    upstream: AIOStreamsClient | None = None,
    audit: AuditLog | None = None,
    mapping: MappingStore | None = None,
    configs: ConfigStore | None = None,
    client_factory: Callable[[str, str], AIOStreamsClient] | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    if audit is None:
        _require_data_mount()
        audit = AuditLog(AUDIT_PATH)
    if mapping is None:
        _require_data_mount()
        mapping = MappingStore(MAPPING_DB_PATH, seed=settings.profile_map)
    if configs is None:
        _require_data_mount()
        configs = ConfigStore(CONFIG_DB_PATH)
    owns_upstream = upstream is None
    upstream = upstream or AIOStreamsClient(
        settings.aio_url, settings.aio_credential, settings.upstream_timeout
    )
    factory = client_factory or (
        lambda url, credential: AIOStreamsClient(url, credential, settings.upstream_timeout)
    )
    pool = UpstreamPool(
        upstream,
        factory,
        configs,
        default_url=settings.aio_url,
        default_uuid=settings.aio_credential.partition(":")[0],
    )
    # Starlette defaults the environment to autoescape on.
    templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
    build_sha = os.environ.get("AIOPASS_BUILD_SHA", "dev")[:7]
    build_date = os.environ.get("AIOPASS_BUILD_DATE", "")
    pages = Pages(
        templates, settings, __version__, build_sha, build_date, I18n()
    )
    # Serialise upstream work: AIOStreams' per-IP limiter allows only 5 requests
    # per 5 s on /api/v1, so concurrent page loads would spend that budget.
    gate = asyncio.Semaphore(1)

    ctx = Context(
        settings=settings,
        pages=pages,
        dashboard=Dashboard(settings, pool, mapping, audit, gate),
        overview=Overview(settings, pool, configs, gate),
        pool=pool,
        mapping=mapping,
        audit=audit,
        configs=configs,
        gate=gate,
        factory=factory,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        logger.info(
            "aiopass %s up; AIOStreams at %s; credential withheld",
            __version__,
            settings.aio_url,
        )
        yield
        await pool.aclose_owned()
        if owns_upstream:
            await upstream.aclose()

    app = FastAPI(
        title="aiopass",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    app.mount(
        "/static",
        StaticFiles(directory=str(Path(__file__).parent / "static")),
        name="static",
    )

    @app.exception_handler(Forbidden)
    async def on_forbidden(request: Request, exc: Forbidden):
        peer = request.client.host if request.client else "?"
        logger.warning("403: %s (peer %s)", exc.reason, peer)
        return pages.render(request, "forbidden.html", status=403)

    @app.exception_handler(Exception)
    async def on_unexpected(request: Request, _: Exception):
        logger.exception("unhandled error")
        return pages.error(
            request,
            status=500,
            title=ERROR_INTERNAL,
            message=ERROR_INTERNAL_MESSAGE,
        )

    app.include_router(home.build(ctx))
    app.include_router(profiles.build(ctx))
    app.include_router(operator.build(ctx))
    return app
