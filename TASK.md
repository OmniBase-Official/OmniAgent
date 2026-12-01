# TASK

- ID: `ci-wakatime-pr-20261201`
- Title: Submit WakaTime README updates through a pull request
- Status: doing
- Owner: mntoyg
- PRD link: TBD - owner to decide

## Goal

Change the scheduled and manual WakaTime workflow to propose README updates in a
draft pull request and run the required CI checks on the generated branch.

## Done

- Updated the workflow to write stats to a dedicated branch and propose a draft PR.
- Limited write permissions to the job that needs them.
- Updated the README workflow description.

## Next step

Run the hosted workflow on the approved branch and verify the PR checks against
the exact head SHA before marking this task done.

## Open edge cases

- The workflow requires `GITHUB_TOKEN` permissions for contents, pull requests,
  and workflow dispatch under repository/org policy.
- A conflict while syncing the stats branch with `main` must fail for review.
- The hosted action and GitHub API behavior have not been exercised on this change.

## Verify commands

- `git diff --check`
- GitHub Actions run on the exact proposed branch SHA (pending)
