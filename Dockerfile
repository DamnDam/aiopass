FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Pinned uv, matching the lock file's resolver era.
COPY --from=ghcr.io/astral-sh/uv:0.11.21 /uv /usr/local/bin/uv

# Locked, exact install; lock file changes are the only cache-busting input.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

# Build identity, shown in the page footer (docker build --build-arg).
ARG GIT_SHA=dev
ARG GIT_DATE=
ENV AIOPASS_BUILD_SHA=${GIT_SHA} \
    AIOPASS_BUILD_DATE=${GIT_DATE}

COPY aiopass/ ./aiopass/

# /data holds the audit trail when a volume or tmpfs is mounted on it.
RUN mkdir /data && chown 65532:65532 /data

# Numeric user: no passwd entry needed to run.
USER 65532:65532

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"]

# Access logs are off so a malformed request URL can never leak into them.
CMD ["/app/.venv/bin/python", "-m", "uvicorn", "aiopass.app:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
