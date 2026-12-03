# postmono-posthog

PostHog's adapter for PostMono. `tools/postmono/` is the generic planner and names no repo; everything that reads PostHog's own files lives here.

```sh
uv run --no-project tools/postmono-posthog/run.py model --root . --out model.json
uv run --no-project tools/postmono/run.py pick --model model.json ...
```

Standard library only, so it runs before any environment sync.

## The model

`postmono.toml` holds only what the repo cannot tell: decisions with their reasons.
`model` reads it, fills every list the repo states, and writes the full policy as JSON, in the tables `pick --model` reads through the core's own checks.
A reader that cannot read its source fails the whole build: exit 2 and no file, so CI runs its full fallback.
No reader returns a partial list.

| Reader                | Source                                                                                                                                                                          | Fills                                                                                                                                                                                                                                                                                                                                                                                               |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `PathsFilterReader`   | `.depot/workflows/ci-backend.yml`, job `changes`, step `id: filter`                                                                                                             | `[admit] paths` (the `backend` group), `[admit] runtime` (the three `*_read_at_runtime` groups), `[evidence] schema` triggers, `[suites.django] empty_ok_beside` (the `!**/*.<ext>` excludes), `[shared]`                                                                                                                                                                                           |
| `PytestConfigReader`  | root `pytest.ini`, and every tracked config that sets `python_files`                                                                                                            | `[units] tests`; each `-p` plugin module joins `[admit]` and `[shared]`                                                                                                                                                                                                                                                                                                                             |
| `DjangoMatrixCheck`   | the same workflow, job `build_django_matrix`                                                                                                                                    | nothing: refuses variants that do not match the rows the job builds                                                                                                                                                                                                                                                                                                                                 |
| `DjangoArgvReader`    | the same workflow, job `django`: the arrays after `# postmono: django.<variant>` and `django.ignores` markers, and the `CLICKHOUSE_COMPAT_PYTEST_TARGETS` env literal           | `[suites.django] empty_ok`: each `run_elsewhere` subtree marked `empty_ok`, times `empty_ok_kinds`. Refuses a subtree the job ignores and no variant targets that `run_elsewhere` does not name, and an entry whose workflow never passes it to pytest                                                                                                                                              |
| `UnitTestFileCheck`   | tracked files of every unit, less the subtrees `products/conftest.py` skips (`_SUBTREES_RUN_ELSEWHERE` and every top-level `dags/`)                                             | `[units] testless`. Refuses a unit with Python under a `test/` or `tests/` directory and no test module                                                                                                                                                                                                                                                                                             |
| `ProducerRegistry`    | the same workflow, job `turbo-discover`: steps marked `# postmono: producer <evidence> <flag>` or `# postmono: facts <flag>`, and each entry script's literal `PRODUCER_INPUTS` | `[run_all]` and `[admit]`: every producer script and declared input. Refuses an `[evidence]` source without a producer step, a step that runs more or less than one script or passes its flag no path ending in the evidence file, a script without `PRODUCER_INPUTS`, an input that is no tracked file, and a producer, input, pytest plugin or PostMono path the `backend` filter would not start |
| `HoglintConfigReader` | `hoglint.toml` and its local `extends`                                                                                                                                          | `[run_all]`, with `.github/scripts/hoglint_run.py`                                                                                                                                                                                                                                                                                                                                                  |
| `UnitTreeReader`      | the unit parent of `[units] glob`                                                                                                                                               | `[run_all]`: every non-Markdown file in the parent and the target of every symlink there                                                                                                                                                                                                                                                                                                            |

The readers accept a restricted grammar and refuse the rest, since the adapter has no YAML parser.
The paths-filter reader parses only its named groups; a status prefix, an extglob, an anchor or alias, or unbalanced braces in them is refused.
paths-filter lets any exclude veto any include, while PostMono's globs let the last match decide, so each group's excludes go after its includes.

`tools/postmono-replay/model_diff.py` lists every file whose class differs between a hand-written policy and the model, which is how a change to a reader is reviewed.

## In CI

The plan job in `.depot/workflows/ci-backend.yml` (job id `turbo-discover`, shown as "Plan backend tests") runs, in order:
the facts producer (`backend-full-run-state.js --facts`), the evidence producers into a fresh `$RUNNER_TEMP/postmono/evidence`, `model`, `postmono pick --require-stamps`, a stage guard, and `turbo-discover.js --plan`, which places the plan's work.
When any of that fails, `turbo-discover.js --full` plans every product with tests and every Django variant from the tree alone; a failure there fails the job.
The `DISABLE_BACKEND_TEST_SELECTION` repo variable skips `pick`, so every run takes the full fallback: it is the lever for a bug in the plan.
`repo-checks` builds the model and runs `postmono check`, so a policy or source the readers refuse turns its own pull request red.

## Evidence envelope

`StampedEvidenceWriter` (`evidence_file.py`) is how a Python producer writes its evidence file: it stamps `base` and `head` with full commit ids and writes through a temporary file, so a producer that fails leaves no file.

## Tests

`cd tools/postmono-posthog && uv run --group test pytest`
