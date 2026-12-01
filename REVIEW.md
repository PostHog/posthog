# Review instructions

A `REVIEW.md` in a subdirectory adds rules only for changes under that directory.

## What must-fix means here

Must-fix is the highest severity a review tool has, such as P0 or P1 in PostHog Review.
Reserve it for a finding that would break behavior, expose data, or block a rollback: incorrect logic, a query that is not scoped to the caller's team, a secret or person data in a log line or error message, and a migration that the code running before the deploy cannot work with.
Rate a broken rule from `AGENTS.md` or a guide by what the break causes.

Style, naming, file layout, and refactoring suggestions are never must-fix.
Report at most five of them, at the lowest severity.
PostHog Review does not report them at all.

## Require evidence

- Cite the `file:line` that shows the behavior a finding claims.
- Before you report a missing check, look for it in the callers, the serializer, the base class, and the middleware.

## Do not report

- Anything a CI check already enforces, such as lint, formatting, type errors, and semgrep rules.
- The warn-only sections of the CI report comment, such as bundle size, complexity, and duplication.
- Generated files, such as anything under a `generated/` directory, `posthog/schema.py`, and `frontend/src/queries/schema.json`.
  Report on the source they come from instead.
- Lockfiles, such as `pnpm-lock.yaml`, `uv.lock`, `Cargo.lock`, and `go.sum`.
- Snapshot files under `__snapshots__/` and `*.ambr`, unless the snapshot shows a behavior change, such as a query that lost its `team_id` filter.
- Test setup that breaks a production rule on purpose, such as test data written for several teams.
