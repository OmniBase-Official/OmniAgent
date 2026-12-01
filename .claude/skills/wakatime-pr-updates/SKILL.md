---
name: wakatime-pr-updates
description: Use when changing the scheduled WakaTime README workflow that must propose updates through a pull request.
---

# WakaTime README Pull Requests

## When to use

Use for maintaining the repository workflow that publishes WakaTime statistics
to the README.

## Preconditions

- `WAKATIME_API_KEY` is configured as a repository Actions secret.
- The workflow token can write the stats branch, create pull requests, and
  dispatch the repository CI workflow.
- The WakaTime action is pinned to a reviewed immutable commit.

## Steps

1. Check the pinned action metadata for `TARGET_BRANCH` and `TARGET_PATH` support.
2. Check out `main`; create the dedicated stats branch from its current commit if
   missing. If it is behind `main`, merge `main` into it and let conflicts fail.
3. Run the action with `TARGET_BRANCH` set to the stats branch and
   `TARGET_PATH` set to `README.md`.
4. In a separate least-privilege job, create a draft PR only when the README
   differs, then dispatch CI for the stats branch because token-authored PR
   events do not reliably start other workflows.
5. Review the PR diff and checks for the exact head SHA before merging.

## Verify

Confirm the hosted run updates only the stats branch, opens or reuses a draft PR,
and produces passing CI for the exact PR head SHA.

## Pitfalls

- The action fails if its target branch does not exist or its README path is
  unavailable on that branch.
- A README conflict while syncing must stop for human review.
- `GITHUB_TOKEN` permissions or organization policy may prevent branch writes,
  PR creation, or workflow dispatch.

## Provenance

2026-12-01, OmniAgent. UNVERIFIED until a hosted run proves branch creation,
draft PR creation, and CI status on the exact head SHA.
