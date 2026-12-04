# PostMono core

`tools/postmono/` is the generic test planner.
[README.md](README.md) holds everything about it. This file only says where to read and which rules bind a change here.

## Where to read

- Why a change ran or skipped tests: the README's [Glossary](README.md#glossary), [A worked example](README.md#a-worked-example) and [How a plan is made](README.md#how-a-plan-is-made).
- A policy, evidence, facts or plan format: the README section of that name.
- Whether something belongs in the core or in the repo: [Writing an adapter](README.md#writing-an-adapter).
- A change to the planner itself: [Changing PostMono](README.md#changing-postmono).

## Rules for a change here

- Every rule in [Changing PostMono](README.md#changing-postmono) holds. The first one is `[lint: tests/test_pick.py::test_core_names_no_repo_and_no_stage]`; the others are `[review]`.
- After `POSTMONO_UPDATE_EXPECTED=1`, read the diff of `tests/expected.json` before you commit it.
- A change that can move a plan runs the replay gate in [`tools/postmono-replay`](../postmono-replay/README.md), and the pull request states its numbers.

## Tests

`cd tools/postmono && uv run --group test pytest`
