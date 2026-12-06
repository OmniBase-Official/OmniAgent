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

## Completed chat-authorized task: validate_dataset.validate_file

### Goal
Refactor `validate_dataset.validate_file` into focused private helpers without changing its public signature or validation behavior.

### Done
- Separated dataset preflight, record validation, streaming scan, and quality-warning assembly.
- Added a mixed-input characterization test for report counts and error/warning order.
- No commit, push, or merge was performed.

### Next
- Await owner/SE review before any publication decision.

### Open edge cases
- Preserve the existing file metadata/read race behavior and all configured byte, line, and record limits.

### Verify commands
- `.venv\Scripts\python.exe -m ruff check .`
- `.venv\Scripts\python.exe -m mypy`
- `.venv\Scripts\python.exe -m pytest`
- `git diff --check`
