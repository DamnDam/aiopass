# Development

## Local development and tests

```sh
uv sync                                          # .venv from uv.lock, project installed editable, dev tools included
uv run pytest -q                                 # behavioural tests, stubbed upstream
uv run python -m tests.stub_upstream             # fake AIOStreams on :9001 (code 111111 approves)
AIO_URL=http://127.0.0.1:9001 AIO_CREDENTIAL=u:p \
ALLOWED_GROUP=family TRUSTED_PROXY_CIDR=127.0.0.0/8 \
uv run uvicorn aiopass.app:app --port 8080
```

`compose.dev.yaml` builds the image from source for container-level testing.

## UI languages

The interface is translated with gettext. English is the source language;
French ships in `aiopass/locales/fr`. Pick a fixed language with
`AIOPASS_UI_LANG=fr`, or keep `auto` so every browser gets its own
language (falling back to English).

To add a language: extract the strings and start a new catalog from the
template (Babel is in the dev dependencies):

```sh
uv run pybabel extract -F babel.cfg --project=aiopass -o aiopass/locales/messages.pot .
uv run pybabel init -D messages -i aiopass/locales/messages.pot -d aiopass/locales -l de
# fill aiopass/locales/de/LC_MESSAGES/messages.po
uv run pybabel compile -D messages -d aiopass/locales
```

After UI changes, re-extract (`pybabel extract` + `pybabel update -D
messages -i aiopass/locales/messages.pot -d aiopass/locales`). The compiled
`.mo` files are not committed — they are build artifacts: the Docker build
compiles them from the committed `.po` files in a build stage, and running
the tests needs one
`uv run pybabel compile -D messages -d aiopass/locales` first.

## Maintainers

The release process and CI workflows (label-gated releases, the reusable
build, PR checks, Dependabot) are documented in
[`docs/release.md`](docs/release.md).
