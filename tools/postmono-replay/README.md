# postmono-replay

The replay gate checks that [PostMono](https://github.com/PostHog/postmono#readme) never runs fewer backend tests than it should.
It checks every change to PostMono's planner or policy.
The gate plans many real and generated changes and compares each plan with two references:

- **The old planner.** What `turbo-discover.js`, the planner that PostHog's backend CI used before PostMono, ran for the same change. The tests that drive the old planner read its scripts from the revision in `OLD_PLANNER_REVISION` (`old_planner.py`), the last one whose `turbo-discover.js` still selected tests.
- **The safety floor.** A short table of what a plan must run for a kind of change, written by hand from the design.

A test that the old planner ran and PostMono does not run fails the gate, unless the case accepts it with a written reason.
An extra test that PostMono runs does not fail the gate. The report lists it with the reason PostMono runs it.

## Cases

A case is one JSON file: a diff, the facts of the run (stage, full pass, operator skips), the evidence files, the units in the tree, and what the old planner ran per stage.
The replay plans every case for every stage and for both full-pass values, and expands each plan into the items it runs: a whole unit, a whole suite variant, or one test file of a variant's subset.
Where the case records what the old planner ran for that stage and full-pass value, the run is compared:

- A missing old item is a divergence, and the case fails.
- An extra item is listed with its reason and does not fail the case.
- A run with no recorded old answer is still planned, so a planner error shows, but it counts as executed, not as clean. A case with no compared run fails.

A case may accept a missing item as a deliberate narrowing under `accepted_missing`, keyed by stage and item, with the reason:

```json
"accepted_missing": { "ready": { "django:core:*": "the merge queue runs it before the change lands" } }
```

The report lists every accepted item with its reason.
An accepted item that the planner runs again is listed as stale, so the entry can be removed.

Cases come in four tiers:

| Tier        | Where it comes from                                                                                                            | Where it lives             |
| ----------- | ------------------------------------------------------------------------------------------------------------------------------ | -------------------------- |
| `original`  | A recorded CI run whose result the old planner reproduced (`record.py`).                                                       | the private replay corpus  |
| `rebuilt`   | A recorded CI run that the old planner did not reproduce; the case lists the fields that differ.                               | the private replay corpus  |
| `generated` | A generated diff, with the old planner run on a scratch tree for every stage and full-pass value (`oracle.py`, `simulate.py`). | the private replay corpus  |
| `simulated` | Written by hand from reading the old planner. These show rule coverage only.                                                   | `cases/` in this directory |

Only `original` cases come from real CI runs.
The gate fails when no case loads, or when the `original` or `generated` tier has no case.

The recorded and generated cases are kept outside this repo, in a separate checkout called the private replay corpus (`$CORPUS` in the commands below), under `postmono/recorded/`, `postmono/oracle/` and `postmono/snapshots/`.
Graph evidence that many cases share sits in one snapshot file per tree (`snapshots.py`), read from the `snapshots/` folder beside a case folder.

## The safety floor

Matching the old planner is not enough: both could be wrong the same way, and a bad policy change shifts every plan at once.
So every plan is also checked against `safety_floor.toml`, a short hand-written list of minimum runs that reads nothing from the planner or the policy.
`floor.py` reads it and shares no code with the planner. Its suites, variants, stage names and admission are written into it on purpose, so a policy edit that drops a variant or renames a stage does not narrow the floor with it.

The floor holds rules ("a change to core Python runs every unit and every Django variant at the queue stage") and invariants that hold for every diff:

- Every stage the floor names has plans, so a renamed or dropped stage fails instead of turning its checks off.
- A `full_plan` stage defers and narrows nothing, and an `everything` stage runs every unit and every listed variant in full.
- Every deferral names a later stage and lands: following `later` and `rest_later` from stage to stage reaches a plan that runs the target, and never loops.
- An admitted file that no reach evidence names and no floor rule claims runs everything at the `full_plan` stages.

A floor violation fails the case, whether or not the run had an old answer to compare.
The comments at the top of `safety_floor.toml` explain each rule key.

The comparison covers the units and the four Django variants.
It does not cover the Django leg that runs against the JSON events table (the `json-targets` jobs), because the scheduler decides that leg, not PostMono. So a clean replay says nothing about it.

## The tools

| Tool            | What it does                                                                                                                                                                                                                                                           |
| --------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `replay.py`     | The gate: replays case folders through the planner and checks each plan against the old answer and the floor.                                                                                                                                                          |
| `faults.py`     | Breaks each evidence file of a case one way at a time (missing, malformed, incomplete, stale) and checks that the plan only widens and says why. Broken facts must make the planner exit 2 with no plan.                                                               |
| `simulate.py`   | Generates diffs (`targeted`: one per rule, boundary and kind of product file; `mixed`: seeded multi-file diffs), runs both planners on each, and writes every failing diff as a permanent case. It also shrinks a failing diff to a smaller one with the same failure. |
| `oracle.py`     | Builds one `generated` case: applies a diff on a scratch worktree and runs the old planner and Hoglint there.                                                                                                                                                          |
| `record.py`     | Records a past backend CI run as an `original` or `rebuilt` case.                                                                                                                                                                                                      |
| `snapshots.py`  | Packs the shared graph evidence of generated cases into snapshot files.                                                                                                                                                                                                |
| `model_diff.py` | Lists every file whose class differs between a hand-written policy and the model that `tools/postmono-posthog` builds. See [Reviewing a reader change](../postmono-posthog/README.md#reviewing-a-reader-change).                                                       |
| `floor.py`      | The safety floor check that `replay.py` and `faults.py` run.                                                                                                                                                                                                           |

The `--help` of `replay.py`, `faults.py`, `simulate.py`, `record.py` and `snapshots.py` shows the script's full docstring, with the exact commands. `oracle.py` and `floor.py` are modules that the others import; read their docstrings in the file.

## Running it

Every command runs from the repo root. The gate's scripts and tests run in the root project's environment with only the `postmono` or `postmono-test` group, which installs the planner from the pin in the root `pyproject.toml`, so the gate replays the same PostMono that CI runs.

The hand-written cases replay in the tests, against the model built from the repo's own `postmono.toml`:

```sh
uv run --locked --only-group postmono-test python -m pytest tools/postmono-replay
```

In CI, the "PostMono tests" job in `.github/workflows/ci-scripts.yml` runs these tests, with the adapter's, on every pull request that touches the adapter, the gate, the policy, the planner's pin, or a source the adapter reads. The planner's own tests run in PostHog/postmono.
It needs no corpus, so it is not the full gate.

`postmono.toml` holds PostHog's decisions only, so the full gate plans with the model built from it (`--model`). `--config` takes a full policy file instead, to compare against.
The full gate needs a checkout of the private replay corpus at `$CORPUS`. From the repo root:

```sh
uv run --no-project tools/postmono-posthog/run.py model --root . --out model.json
uv run --locked --only-group postmono python tools/postmono-replay/replay.py --model model.json \
    --cases tools/postmono-replay/cases \
    --cases $CORPUS/postmono/oracle --cases $CORPUS/postmono/recorded
uv run --locked --only-group postmono python tools/postmono-replay/faults.py --model model.json \
    --cases tools/postmono-replay/cases --cases $CORPUS/postmono/oracle --cases $CORPUS/postmono/recorded
```

`replay.py` with only `--cases tools/postmono-replay/cases` prints the same report for the hand-written cases, then `FAILED: no original or generated case`, because the gate needs both tiers.
The report has one summary line per tier, then one line per run with missing, accepted, stale or extra items, or a floor violation. `--out` writes the full report as JSON.

The simulation needs `node_modules` (for turbo, js-yaml and picomatch) and uv, and each shard needs its own scratch worktree of about 1.5 GB, so run it on a machine with cores to spare. `simulate.py --help` has the sharded command for a full run.

```sh
uv run --no-project tools/postmono-posthog/run.py model --root . --out ~/.cache/postmono-sim/model.json
uv run --locked --only-group postmono python tools/postmono-replay/simulate.py targeted --model ~/.cache/postmono-sim/model.json \
    --workdir ~/.cache/postmono-sim --sample 20 --failures $CORPUS/postmono/oracle
uv run --locked --only-group postmono python tools/postmono-replay/simulate.py mixed --model ~/.cache/postmono-sim/model.json \
    --workdir ~/.cache/postmono-sim --seed 1 --budget 200 --failures $CORPUS/postmono/oracle
```

`simulate.py`, `oracle.py` and `record.py` run code from the revision they build cases from, as you.
So they build cases only from a reviewed base: a commit on the first-parent line of PostHog/posthog's master.
For any other revision, read its diff against master first, then pass `--trust-revision` with its full SHA.

## Changing PostMono or this gate

The planner's code lives in [PostHog/postmono](https://github.com/PostHog/postmono), and this repo pins one commit of it in the root `pyproject.toml`.
A change to the planner is a pull request there. It runs this gate from a posthog checkout against the unreleased planner, and states the numbers in that pull request:

```sh
uv run --no-project tools/postmono-posthog/run.py model --root . --out model.json
uv run --locked --only-group postmono python tools/postmono-replay/replay.py --model model.json \
    --cases tools/postmono-replay/cases --cases $CORPUS/postmono/oracle --cases $CORPUS/postmono/recorded \
    --candidate env -u UV_PROJECT_ENVIRONMENT uv run --project <postmono checkout> postmono
```

Unset `UV_PROJECT_ENVIRONMENT` as shown: under flox it points at the shared venv of this checkout, and a `uv run --project` into another project would rewrite that venv.
The pull request here that bumps the pin links the planner pull requests it takes in.

These rules hold for every change to the planner, the policy or the gate:

- **A change to the planner, the policy, or anything else that can move a plan** runs the full gate, and its pull request states the summary numbers per tier. A change to how evidence or facts are read also runs `faults.py`.
- **A deliberate narrowing** adds an `accepted_missing` entry with its reason to each case it affects, so the pull request shows what runs less, and why. The old answer of a case stays as it was recorded.
- **A failing generated or recorded case** goes to the private replay corpus, never to this repo, together with its snapshot.
- **Name the corpus only as the private replay corpus or `$CORPUS`.** This repo is public and the corpus is not, so no file, commit message or pull request names its repository.
