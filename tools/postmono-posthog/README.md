# postmono-posthog

PostHog's adapter for [PostMono](https://github.com/PostHog/postmono#readme), the planner that picks which backend tests a pull request runs.
The core, [PostHog/postmono](https://github.com/PostHog/postmono), names no repo and is pinned in the root `pyproject.toml`. Everything that reads PostHog's own files lives here:

- **The model builder.** PostHog's `postmono.toml` holds only decisions, each with its reason. `model` reads it, fills every list that the repo already states (CI path filters, `pytest.ini`, the Django matrix, the evidence producers, `products/`), and writes the full policy as JSON. This is the `[model] builder` that the core's [Policies built from the repo](https://github.com/PostHog/postmono/blob/main/REFERENCE.md#policies-built-from-the-repo) describes.
- **The evidence envelope.** `StampedEvidenceWriter` stamps and writes the evidence files of PostHog's Python producers.

The adapter, the core and the [replay gate](../postmono-replay/README.md) are owned by `team-devex` (each directory's `owners.yaml`).
The plan job's id `turbo-discover` and the script name `turbo-discover.js` are historical: neither uses Turbo any more.

## My PR ran unexpected tests

PostMono decides which **Product tests** jobs and which **Django tests** variants run in Backend CI on Depot, and whether Django runs in full or as a subset of selected test files.
In PostMono's terms each product is a unit, and Django is a suite with the variants `core`, `temporal`, `poe` and `compat`.
The core README's [Your tests ran differently than you expected](https://github.com/PostHog/postmono#your-tests-ran-differently-than-you-expected) explains the reasons the plan gives.

**Where the plan is.** Open the Backend CI on Depot run of your pull request and find the job **Plan backend tests**.

- The step **Pick the backend tests** prints the plan with `--explain`: each product or suite that is not unaffected, the reasons it runs with the files behind them, and the stage rows that deferred some of them.
- When no plan was used, the job's step summary says `Backend tests ran in full without a PostMono plan:` and the reason.
- The job uploads the artifact `postmono-run`, kept for 30 days, with `facts.json`, `model.json`, the `evidence/` directory, `plan.json` and `result.json`, the jobs the plan placed. `depot ci artifacts` lists and downloads it.

**What the verdicts mean.**

- `run`: the tests run on this pull request.
- `deferred`: the tests wait for a later stage, `ready` or `queue`. Deferred tests still run, and must pass in the Trunk merge queue before your pull request merges.
- `skipped`: an operator switched the product off, with the reason: the `SKIP_PRODUCT_TESTS` variable (dashed product names, comma separated) or a skip-mode entry in `.test_quarantine.json`.
- `unaffected`: nothing in your change reaches the product.

A product with no test module is in the plan's `testless` list and gets no job, whatever its verdict.

**Force a full run.** Add the `run-ci-backend` label. It takes effect from the next push, or when the pull request is marked ready, since label events do not start Backend CI.
That run reads the label and then removes it, so later pushes select tests again. Add the label again for another full run.

**Report a wrong plan** to `team-devex`, the owner in `owners.yaml`, with a link to the run.

**Run it locally.**

```sh
git diff --name-status --no-renames origin/master...HEAD > /tmp/diff.txt
uv run --no-project tools/postmono-posthog/run.py model --root . --out /tmp/model.json
uv run --locked --only-group postmono postmono pick --model /tmp/model.json --diff-file /tmp/diff.txt \
    --stage ready --out /tmp/plan.json --explain
```

Without `--evidence-dir`, every evidence source reads as missing, so this plan runs everything; it shows that the model builds and which rules a file meets.
Units come from the directories under `products/`, so an untracked local directory there, such as `__pycache__`, shows up as a unit too.
To see the CI answer, download the run's `postmono-run` artifact to a directory outside the checkout and read its `plan.json`, or plan again with `--evidence-dir <artifact>/evidence --facts <artifact>/facts.json` and the same diff.

## Stages

`.github/scripts/backend-full-run-state.js` picks the stage of each run: the first row that matches wins. The stage rows in `postmono.toml` then say what waits.

| Stage        | When                                                                                                                                            | What runs                                                                                                                                                                                                                                                                                                                                                                                              |
| ------------ | ----------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `master`     | not a pull request event, such as a schedule or a dispatch. A push to master skips the plan job                                                 | everything                                                                                                                                                                                                                                                                                                                                                                                             |
| `forced`     | the pull request has the `run-ci-backend` label                                                                                                 | everything                                                                                                                                                                                                                                                                                                                                                                                             |
| `queue`      | a Trunk merge queue run (a `trunk-merge/` branch)                                                                                               | everything the change needs: nothing is deferred and nothing is narrowed to a subset                                                                                                                                                                                                                                                                                                                   |
| `draft`      | a draft pull request                                                                                                                            | no product jobs, and at most the selector's Django subset for a change outside `products/`. The rest waits for `ready` or `queue`                                                                                                                                                                                                                                                                      |
| `unnarrowed` | the `DISABLE_BACKEND_TEST_SELECTION` kill switch is on                                                                                          | the full fallback, since the switch also skips `pick`                                                                                                                                                                                                                                                                                                                                                  |
| `recovery`   | a ready pull request after a failed merge queue attempt, when the full-run lookup failed, or while `DISABLE_QUEUE_GATED_PRODUCT_CASCADES` is on | as `ready`, but a product cascade runs in full on the pull request                                                                                                                                                                                                                                                                                                                                     |
| `ready`      | any other ready pull request                                                                                                                    | the products the change reached and their direct dependents, and the selector's Django subset. Indirect dependents (unless a shared file outside `products/` changed), the rest of Django, and the cascade of a product change wait for `queue`, unless a model, a migration, a file outside `products/`, a schema change, a lib change, or a missing, failed or empty selection asks for the full run |

After a full run passed on the pull request, a `ready` run also waives the selector's request for a full run, unless a schema or lib change blocks it.
The `why` of each row in `postmono.toml` says the same per row, and `--explain` prints it.

A product or variant **deferred to `queue`** runs in the Trunk merge queue, before your pull request lands. The queue runs everything the change needs.
**Deferred to `ready`** means it runs once the pull request is marked ready for review.

## Where the rules live, and how to change one

- **Decisions** are in `postmono.toml` at the repo root, each with a comment that gives its reason. The core reference documents the [policy tables](https://github.com/PostHog/postmono/blob/main/REFERENCE.md#the-policy-file), and [Keys only the adapter reads](#keys-only-the-adapter-reads) lists PostHog's own.
- **Derived lists** come from the repo, as the [readers table](#readers) says. To change one, change its source, such as the `backend` paths filter in `.depot/workflows/ci-backend.yml` or `pytest.ini`.

A change to either can move every plan. Build the model, run `postmono check`, and run the [replay gate](../postmono-replay/README.md#running-it); the pull request states its numbers.

## How it runs in CI

The plan job in `.depot/workflows/ci-backend.yml` (job id `turbo-discover`, shown as "Plan backend tests") runs, in order:

1. the facts producer (`backend-full-run-state.js --facts`);
2. the evidence producers, into a fresh `$RUNNER_TEMP/postmono/evidence`;
3. `model`;
4. `postmono pick --require-stamps`;
5. a stage guard that checks the plan's stage against what the workflow itself knows (`master`, `forced`, `queue`);
6. `turbo-discover.js --plan`, which places the plan's work.

| Evidence     | File                      | Producer                                                  |
| ------------ | ------------------------- | --------------------------------------------------------- |
| `graph`      | `hoglint-evidence.json`   | `.github/scripts/hoglint_run.py watched --level isolated` |
| `selector`   | `selection.postmono.json` | `tools/snob_backend_test_selection_shadow.py`             |
| `schema`     | `schema-impact.json`      | `.github/scripts/schema-impact.js`                        |
| `libs`       | `lib-importers.json`      | `.github/scripts/lib_importers.py`                        |
| `quarantine` | `quarantine-lifts.json`   | `.github/scripts/quarantine-lifts.js`                     |
| `links`      | `links.json`              | `.github/scripts/postmono_links.py`                       |

**The fallback.** When any of that fails, `turbo-discover.js --full` plans every product with tests and every Django variant from the tree alone; a failure there fails the job.

**The kill switches.** Both are Depot CI variables, set with `depot ci vars`, that `ci-backend.yml` reads as `vars.<name>`. `team-devex` owns them.

- `DISABLE_BACKEND_TEST_SELECTION` skips `pick`, so every run takes the full fallback. It is the lever for a bug in the plan.
- `DISABLE_QUEUE_GATED_PRODUCT_CASCADES` puts ready pull requests on the `recovery` stage: product cascades run in full on the pull request, and the rest of the narrowing stays.

**The policy check.** `repo-checks` builds the model and runs `postmono check`, so a policy or source that the readers refuse turns its own pull request red. The plan job alone would only fall back to the full run and stay green.

**The tests.** The "PostMono tests" job in `.github/workflows/ci-scripts.yml` runs the core, adapter and replay test suites on pull requests that touch PostMono, its policy, or a source the readers parse.

## Readers

`model` reads `postmono.toml`, fills every list the repo states, and writes the full policy as JSON, in the tables that `pick --model` reads through the core's own checks.
A reader that cannot read its source fails the whole build: exit 2 and no file, so CI runs its full fallback.
No reader returns a partial list.

| Reader                | Source                                                            | Fills                                                                                      |
| --------------------- | ----------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| `PathsFilterReader`   | `ci-backend.yml`, job `changes`, step `id: filter`                | `[admit] paths` and `runtime`, `[evidence] schema` triggers, `empty_ok_beside`, `[shared]` |
| `PytestConfigReader`  | `pytest.ini` and every tracked config that sets `python_files`    | `[units] tests`, and each `-p` plugin into `[admit]` and `[shared]`                        |
| `DjangoMatrixCheck`   | `ci-backend.yml`, job `build_django_matrix`                       | nothing: it checks the variants                                                            |
| `DjangoArgvReader`    | `ci-backend.yml`, job `django`: the `# postmono:` marked arrays   | `[suites.django] empty_ok`                                                                 |
| `UnitTestFileCheck`   | the tracked files of every unit                                   | `[units] testless`                                                                         |
| `ProducerRegistry`    | `ci-backend.yml`, job `turbo-discover`: the marked producer steps | `[run_all]` and `[admit]`: every producer script and declared input                        |
| `HoglintConfigReader` | `hoglint.toml` and its local `extends`                            | `[run_all]`                                                                                |
| `UnitTreeReader`      | the unit parent of `[units] glob`                                 | `[run_all]`                                                                                |

`[units] testless` reaches the plan: the core repeats it as the plan's `testless` list (less names with no unit directory), and `turbo-discover.js` gives those units no job.

### What each reader reads and refuses

- **`PathsFilterReader`** fills `[admit] paths` from the `backend` group and `[admit] runtime` from the three `*_read_at_runtime` groups. `[suites.django] empty_ok_beside` comes from the group's `!**/*.<ext>` excludes.
- **`DjangoMatrixCheck`** refuses variants that do not match the rows the job builds.
- **`DjangoArgvReader`** reads the arrays after the `# postmono: django.<variant>` and `django.ignores` markers, and the `CLICKHOUSE_COMPAT_PYTEST_TARGETS` env literal. It fills `empty_ok` with each `run_elsewhere` subtree marked `empty_ok`, times `empty_ok_kinds`. It refuses a subtree that the job ignores, that no variant targets, and that `run_elsewhere` does not name, and an entry whose workflow never passes it to pytest.
- **`UnitTestFileCheck`** leaves out the subtrees that `products/conftest.py` skips (`_SUBTREES_RUN_ELSEWHERE` and every top-level `dags/`). It refuses a unit with Python under a `test/` or `tests/` directory and no test module.
- **`ProducerRegistry`** reads the steps marked `# postmono: producer <evidence> <flag>` or `# postmono: facts <flag>`, and each entry script's literal `PRODUCER_INPUTS`. It refuses an `[evidence]` source without a producer step, a step that runs more or less than one script or passes its flag no path ending in the evidence file, a script without `PRODUCER_INPUTS`, an input that is no tracked file, and a producer, input, pytest plugin or PostMono path that the `backend` filter would not start.
- **`HoglintConfigReader`** adds `.github/scripts/hoglint_run.py` to `[run_all]` beside the config files.
- **`UnitTreeReader`** fills `[run_all]` with every non-Markdown file in the unit parent and the target of every symlink there.

### Keys only the adapter reads

`model` consumes these keys of `postmono.toml` and leaves them out of the model, so the core never sees them:

| Key                              | Meaning                                                                                                                                       |
| -------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- |
| `[model] builder`                | The command that builds the model. The core names it when it refuses to read `postmono.toml` without `--model`.                               |
| `[producers.inputs]`             | The inputs of a producer script that carries no `PRODUCER_INPUTS` of its own. A script takes its inputs from exactly one of the two places.   |
| `[units] extra_tests`            | Test files that no pytest config names, such as snapshots, added to `[units] tests`.                                                          |
| `[shared] exclude`               | Backend paths outside `products/` that are no `[shared]` change.                                                                              |
| `[shared] reach_too`             | Reach triggers that stay `[shared]` changes too. Other reach triggers are left out of `[shared]`.                                             |
| `[suites.django] run_elsewhere`  | Each subtree the Django job ignores, with the workflow (`by`, and `job`) that runs it, and `empty_ok` for a subtree no Django module imports. |
| `[suites.django] empty_ok_kinds` | The file globs that an `empty_ok` subtree counts for, such as `**/*.py`.                                                                      |

## Editing the workflow safely

The adapter has no YAML parser, so the readers accept a restricted grammar and refuse the rest.
Each reader finds one marked block by its indentation, so a workflow edit can never make a reader return less.
The paths-filter reader parses only its named groups; a status prefix, an extglob, an anchor or alias, or unbalanced braces in them is refused.
paths-filter lets any exclude veto any include, while PostMono's globs let the last match decide, so each group's excludes go after its includes.

When you edit `.depot/workflows/ci-backend.yml`:

- Keep the job ids `changes`, `build_django_matrix`, `django` and `turbo-discover`, the `filter` step id, and the group names the readers parse.
- Keep the `# postmono: ...` markers with the steps and arrays they mark. A new evidence producer step needs its own `# postmono: producer <evidence> <flag>` marker, and its script needs `PRODUCER_INPUTS` (in JS, on the line after `// postmono: producer-inputs`) or a `[producers.inputs]` row.
- Build the model and run `postmono check` before you push. `repo-checks` runs the same and fails the pull request on a refusal.

## Evidence envelope

`StampedEvidenceWriter` (`evidence_file.py`) is how a Python producer writes its evidence file.
It stamps `base` and `head` with full commit ids and writes through a temporary file, so a producer that fails leaves no file, which reads as missing.
`.github/scripts/postmono-evidence.js` is the same envelope for producers written in JS.
The core reference's [Stamps](https://github.com/PostHog/postmono/blob/main/REFERENCE.md#stamps) section says how `pick` checks them.

## Reviewing a reader change

`tools/postmono-replay/model_diff.py` lists every file whose class differs between a hand-written policy and the model, which is how a change to a reader is reviewed.
Then run the [replay gate](../postmono-replay/README.md#running-it) with the model.

## Tests

```sh
uv run --locked --only-group postmono-test python -m pytest tools/postmono-posthog
```

The adapter uses the standard library only, so it runs before any environment sync. Its tests import the planner, so they run in the root project's environment with the `postmono-test` group, at the pin CI uses.
