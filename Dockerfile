# Translations: the committed .po files compile to .mo in a throwaway
# stage. The .mo is a build artifact — never committed, and the runtime
# image needs no Babel.
FROM python:3.14-slim AS catalog
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/
WORKDIR /build
COPY aiopass/locales ./locales
# Pinned to the version the lock file resolves, so every build ships the
# same compiled catalogs.
RUN uvx --from "babel==2.19.0" pybabel compile -D messages -d locales

FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

# Unpinned uv: `--frozen` against the committed lock file is the
# reproducibility contract, not the uv build.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Locked, exact install of the dependencies; lock file changes are the only
# cache-busting input. The project itself is not installable yet — uv needs
# its source on disk to build the editable install, so it comes below.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Build identity, shown in the page footer (docker build --build-arg).
ARG GIT_SHA=dev
ARG GIT_DATE=
ENV AIOPASS_BUILD_SHA=${GIT_SHA} \
    AIOPASS_BUILD_DATE=${GIT_DATE}

COPY aiopass/ ./aiopass/
# Compiled catalogs enter the image here (fresh from the catalog stage).
COPY --from=catalog /build/locales ./aiopass/locales/
# Install the project itself, editable: the image keeps reading the copied
# source (and its freshly compiled catalogs), and the venv gains the
# aiopass-migrate console script next to uvicorn.
RUN uv sync --frozen --no-dev

# /data holds the audit trail when a volume or tmpfs is mounted on it.
RUN mkdir /data && chown 65532:65532 /data

# Numeric user: no passwd entry needed to run.
USER 65532:65532

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"]

# Access logs are off so a malformed request URL can never leak into them.
CMD ["/app/.venv/bin/python", "-m", "uvicorn", "aiopass.app:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
