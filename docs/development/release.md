# Release procedure

Every patch release is routine: land changes on `main`, wait for CI, bump the
version, tag. This page records the steps so a release is the same mechanical
procedure every time and nothing depends on memory.

## 0. Preconditions

- [ ] The changes are merged to `main` and **every required CI job is green**
      on the merge commit.
- [ ] Local sanity on the release commit: `make check` (ruff, ruff format,
      mypy, pytest) and `uv run mkdocs build --strict`.
- [ ] `main` is clean; no open Dependabot PR is required for the release.

## 1. Finalize the changelog

- [ ] Move the `## [Unreleased]` block in `CHANGELOG.md` to
      `## [<version>] - <YYYY-MM-DD>` (today's date), leaving a fresh empty
      `## [Unreleased]` above it.
- [ ] Commit: `chore(release): v<version>`. Push to `main`.
- [ ] Wait for CI green on that commit.

## 2. Bump versions and tag

- [ ] `pyproject.toml` `version` and `uv.lock` (`uv lock` refreshes it) — the
      OpenAPI schema picks the version up from `pyproject.toml` on the next
      regeneration, so commit the regenerated `docs/api/openapi.yaml` if the
      schema job has not run yet.
- [ ] `sdk/pyproject.toml` and `sdk/flowforge_client/__init__.py` `__version__`
      move together when the client changed (they are one distribution).
- [ ] Annotated tag on the release commit:
      `git tag -a v<version> -m "FlowForge v<version>"`.
- [ ] `git push origin v<version>`.

## 3. Publish the GitHub Release

- [ ] Create the release from the tag with the release notes from the matching
      `CHANGELOG.md` section as the body.
- [ ] **`release.yml` runs on publish** and attaches `flowforge-sbom.cdx.json`.
      Confirm the asset is present on the release; if the workflow did not run
      or the asset is missing, run it by hand (Actions → Release → Run
      workflow → tag `v<version>`).
- [ ] Confirm the image built from the tagged commit exists and is signed:
      `IMAGE="ghcr.io/abolfazlrwm/flowforge:main-$(git rev-list -n1 v<version>)"`,
      then `cosign verify $IMAGE --certificate-identity-regexp "^https://github.com/Abolfazlrwm/flowforge/" --certificate-oidc-issuer https://token.actions.githubusercontent.com`.
      CI publishes `main` and `main-<sha>` only — **there is no `:v<version>`
      registry tag**, so do not promise one.

## 4. Documentation

- [ ] Confirm `pages.yml` deployed the docs site from `main`
      (<https://abolfazlrwm.github.io/flowforge/>) and any new pages render.

## Rollback

A published release is not retracted lightly. If a defect is found:

- Ship a patch release (`v<next patch>`) with the fix.
- Only yank the release/tag for a security or correctness emergency, and say
  why in the changelog.
