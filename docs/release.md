# Release process

A release is three artifacts from one merge to `master`:

- the git tag `v<version>` on the merge commit,
- the image `ghcr.io/damndam/aiopass` with semver tags,
- the GitHub release (auto-generated notes).

Everything is driven by `pyproject.toml`'s `project.version` and the
`release` PR label — nothing is done by hand, and there are no push
triggers: a merge without the label builds and publishes nothing.

## Versioning

- `pyproject.toml`'s `[project] version` is the single source — the only
  thing a release bumps. The app derives `__version__` from the installed
  distribution's metadata (`aiopass/__init__.py` reads it; `uv sync` and
  the image install the package), so there is no second version string to
  keep in sync.
- Semver `X.Y.Z` only. While the project is 0.x the minor is the feature
  level; users pin accordingly (see image tags below).
- The release gate compares against the latest **published** GitHub
  release (`releases/latest` → tag with the `v` stripped); pre-releases
  and drafts are ignored by that endpoint.

## Workflow map

| Workflow | Trigger | What it does |
|---|---|---|
| `.github/workflows/pull-request.yml` | every PR (open, push, close) | ruff + zizmor audit → test & build the `:pr-N` image → `pr-check` (branch protection points here); on close the `:pr-N` versions are deleted from the package, and a merge into the default branch also builds and pushes the branch tag (`master`) |
| `.github/workflows/build.yml` | reusable (`workflow_call`), or manual `workflow_dispatch` | runs the test suite, then builds and pushes an image; called by the other two |
| `.github/workflows/release.yml` | PR events: `release` label changes, pushes to labeled PRs, merges to `master` | version gate → tag → semver image → publish |

Dependabot (`.github/dependabot.yml`) opens the dependency PRs these
workflows then take through a release: weekly, grouped (one Python PR,
one Actions PR), with a 7-day cooldown so fresh releases soak first.

## The flow, step by step

1. **Bump the version** in `pyproject.toml`. This can be the feature PR
   itself or a dedicated release PR.
2. **PR checks**: lint (ruff, zizmor over workflows and dependabot),
   tests (pytest; the `.mo` catalogs compile first — they are not
   committed), and the `:pr-N` image build.
3. **Add the `release` label.** The Release workflow's check job runs and
   posts the verdict to a sticky PR comment (header `release-check`):
   - ✅ the version is `X.Y.Z` and strictly greater than the latest
     published release — merging will tag and publish it;
   - ❌ not `X.Y.Z`, or not greater — fix before merging.
4. **Keep the label through review.** New commits re-run the check
   against the new head, so the verdict tracks the PR. Removing the label
   deletes the sticky comment and the merge becomes a plain one.
5. **Merge into `master`.** The tag job then:
   1. re-runs the version check on the merge result — a version edited
      back after labelling refuses the release;
   2. tags the merge commit `refs/tags/v<version>` via the API (no
      `git push`, no persisted credentials);
   3. calls Build, which re-runs the tests at that commit and pushes the
      image tagged `X.Y.Z`, `X.Y`, `X` and `latest`;
   4. creates the GitHub release with generated notes and posts the
      final sticky comment with the release link.

Only PRs that target `master` release; the label on a PR to another
branch does nothing at merge time.

### Checklist

- [ ] version bumped in `pyproject.toml`
- [ ] `pr-check` green (lint, tests, `:pr-N` image)
- [ ] `release` label added, sticky comment reads ✅
- [ ] merge to `master`
- [ ] Release run in Actions: tag → build → publish all green
- [ ] sticky comment shows the release link; `docker compose pull` picks it up

## Image tags

| Context | Tags on `ghcr.io/damndam/aiopass` |
|---|---|
| release merge | `0.5.0`, `0.5`, `0`, `latest` |
| merge into `master` without the label | `master` |
| PR build | `pr-N` |
| PR close | the `pr-N` versions are deleted |
| manual dispatch of Build | branch or semver-derived, depending on the ref; `sha-…` only when no other rule applies |

`latest` and the major tag move with every release; users pin `:0.2` for
the minor or `:0.2.0` exactly (`compose.yaml` ships with `:0`). A merge
without the release label still publishes the merge commit, just under
the `master` tag; closing a PR deletes its `:pr-N` versions. Release
images receive the `GIT_SHA` / `GIT_DATE` build args shown in the page
footer.

## Gates and constraints

- **Strictly advancing version**: equal to or below the latest release
  fails; an already-used number cannot be re-released (withdrawal below
  frees it again).
- **The merge-time verdict counts**: the gate runs on the PR head and
  again on the merge commit; only the second one releases.
- **Serialized releases**: the tag job holds a global `release`
  concurrency slot, so two labeled PRs merging close together are
  compared and released one at a time.
- **Same-repo PRs only**: fork runs get a read-only token and could not
  create the tag; a `release` label on a fork PR will not release.
- **No push triggers**: images come only from PR events — a merge into
  `master` publishes the `master` tag, the `release` label turns the same
  merge into the semver release, and tags created by hand trigger
  nothing.

## When something fails

- ❌ sticky comment names the problem — fix `pyproject.toml` and push;
  the check re-runs on the new head.
- **Tag exists, image build or publish failed**: re-run the failed job
  from the Actions run of that PR. Re-running `publish` just creates the
  missing release; re-running the image job rebuilds at the same commit.
- Release builds read but do not write the GHA build cache (their token
  has read-only cache access); PR and dispatch builds write it. Missing
  cache writes on release runs are expected, not a defect.
- **Never create tags or releases by hand**: the gate reads
  `releases/latest`, so a manually published release becomes the next
  comparison baseline and a stray tag only pollutes the tag list.
- **Withdrawing a release**: delete the GitHub release and its tag; the
  gate then compares against the remaining latest, so the number can be
  re-used once fixed.

## Rehearsing locally

The PR pipeline is the rehearsal:

```sh
uv sync                                                 # exact env from uv.lock
uv run pybabel compile -D messages -d aiopass/locales   # before pytest; .mo is not committed
uv run pytest -q
uv run ruff check aiopass
uv run zizmor --color never --no-progress .
```

## Actions pins and security

- Every `uses:` is pinned to a commit SHA with a `# vX.Y.Z` comment that
  Dependabot keeps current; `zizmor.yml` enforces the blanket hash-pin
  policy (exceptions must be conscious, inline `# zizmor: ignore[...]`).
- Workflows run with minimal permissions and `persist-credentials:
  false` throughout; tagging and publishing use the ephemeral token over
  the API, never `git push`.
- Dependency PRs soak 7 days before Dependabot opens them (the floor
  zizmor's `dependabot-cooldown` requires).

## Conventions in the Actions UI

- `Release: #<PR>` — release runs; named by PR because the version is
  only known after the tag job runs.
- `Build: v<version>` / `Build: <branch>` / `Build: <ref>` — the reusable
  build, named for its product.
- `Pull request: #<PR>` — PR runs.
