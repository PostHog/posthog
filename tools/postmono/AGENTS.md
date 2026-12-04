# PostMono: rules for the core

`tools/postmono/` is a generic monorepo test planner.
It reads a diff, a policy file (`postmono.toml`), evidence files and a facts file, and writes `plan.json`.
PostHog is its first user, and the core must stay usable by any monorepo.

## What belongs where

| Concern                                                               | `tools/postmono/` (core) | PostHog (root `postmono.toml`, producers, workflows) |
| --------------------------------------------------------------------- | ------------------------ | ---------------------------------------------------- |
| Obligation kinds, the trust rule, stage deferral, the plan format     | ✅                       | ❌                                                   |
| The config check (every deferral lands in a stage that runs it)       | ✅                       | ❌                                                   |
| Unit globs, paths, stage names, suite and variant names               | ❌                       | ✅ as data in `postmono.toml`                        |
| Which stage the current run is (events, labels, kill switch, history) | ❌                       | ✅ the job that holds the tokens writes `facts.json` |
| Evidence production (import graph, test selector, reach scans)        | ❌                       | ✅ each producer writes its documented format        |
| Scheduling, sharding, running, outcome scoring                        | ❌                       | ✅                                                   |

## Rules

- **The core names no repo, CI system, merge queue or stage.** `[lint: tests/test_pick.py::test_core_names_no_repo_and_no_stage]` A PostHog specific belongs in `postmono.toml` or in a producer.
- **The core uses the standard library only.** `[review]` It runs with `uv run --no-project`, so a dependency would need a project environment in CI.
- **Missing or bad evidence widens the plan, and bad config, facts or diff writes no plan.** `[review]` The caller treats a missing plan as "run everything".
- **A new behavior gets a case in `tests/cases.json` with a reviewed plan in `tests/expected.json`, both keyed by the case name.** `[review]` The case runs against the model monorepo, whose stage and unit names differ from PostHog's on purpose. `POSTMONO_UPDATE_EXPECTED=1` rewrites the expected plans; read the diff before you commit it.
- **Every addition names the caller that acts on its answer and the decision it replaces.** `[review]` Evidence production, architecture enforcement, scheduling and outcome scoring stay with their owners.

## Formats

`README.md` documents the policy file, the evidence files, `facts.json` and `plan.json`.

## Tests

`cd tools/postmono && uv run --group test pytest`
