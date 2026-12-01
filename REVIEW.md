# Review instructions

This file sets what a review of this repository reports and at what severity.
PostHog Review and local agent reviews both apply it.
`AGENTS.md` and the guides it routes to hold the rules for the code, and this file does not repeat them.
A `REVIEW.md` in a subdirectory adds rules for changes under that directory.

## What must-fix means here

Must-fix is P1 in PostHog Review and Important in a Claude review.
Reserve it for a finding that would break behavior, expose data, or block a rollback: incorrect logic, a query that is not scoped to the caller's team, a secret or person data in a log line or error message, and a migration that the code running before the deploy cannot work with.
Style, naming, file layout, and refactoring suggestions are Nit at most.
Rate a broken rule from `AGENTS.md` or a guide by what the break causes.

## Cap the nits

Report at most five Nits per review.

## Require evidence

- Cite the `file:line` that shows the behavior a finding claims.
- Before you report a missing check, look for it in the callers, the serializer, the base class, and the middleware.

## Do not report

- Anything CI already checks: ruff, mypy, oxlint, Oxfmt, TypeScript, semgrep, Hoglint, `product:lint`, and actionlint.
- The warn-only sections of the CI report comment, such as bundle size, complexity, and duplication.
- Generated files, such as anything under a `generated/` directory, `posthog/schema.py`, and `frontend/src/queries/schema.json`. Report on the source they come from instead.
- Lockfiles, such as `pnpm-lock.yaml`, `uv.lock`, `Cargo.lock`, and `go.sum`.
- Snapshot files under `__snapshots__/` and `*.ambr`, unless the snapshot shows a behavior change, such as a query that lost its `team_id` filter.
- Test setup that breaks a production rule on purpose, such as test data written for several teams.
