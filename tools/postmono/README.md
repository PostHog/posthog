# PostMono

PostMono applies a monorepo's test policy to the evidence about one change, and writes which suites each stage runs.

```sh
uv run --no-project tools/postmono/run.py pick --base <sha> --head <sha> --facts facts.json --out plan.json [--explain]
uv run --no-project tools/postmono/run.py pick --diff-file diff.txt --stage <name> --out plan.json   # local runs
uv run --no-project tools/postmono/run.py check --root .
```

Exit code 2 means no plan was written: the config, the facts or the diff could not be read.
The caller then runs everything.

## How a plan is made

1. **Admission.** A changed file is admitted when it matches `[admit] runtime`, or matches `[admit] paths` and not `[admit] inert`.
   With no admitted file, nothing starts, unless the stage runs everything.
2. **Obligations.** Each admitted file gives targets (units and suites) obligations of a kind, each with a witness.
   A file no rule claims is `uncertain` for every target.

   | Kind                   | Made when                                                                                    |
   | ---------------------- | -------------------------------------------------------------------------------------------- |
   | `changed`              | the unit owns the file                                                                       |
   | `dependent`            | the unit imports a changed unit: one hop to an isolated unit's contract, any depth otherwise |
   | `transitive_dependent` | more than one hop to an isolated unit's contract                                             |
   | `selected`             | the selector names the unit or test files, and the target has a kind the subset narrows      |
   | `outside_selector`     | a `[shared]` file changed: the part the selector did not name                                |
   | `test_cascade`         | a non-isolated unit changed only test files (`[units] tests`)                                |
   | `unit_cascade`         | a non-isolated unit changed (every target), or an isolated unit's contract changed (suites)  |
   | `model_cascade`        | a `unit_cascade` whose file matches `[units] models`                                         |
   | `selector_full`        | the selector requested a full run                                                            |
   | `run_all`              | a `[run_all]` file changed                                                                   |
   | `reach`                | a reach evidence file names the target                                                       |
   | `input`                | an `[[inputs]]` path changed                                                                 |
   | `uncertain`            | evidence is missing or incomplete, the selector is untrusted, or no rule claims a file       |

   A file matching `[units] data` claims its owner and its `[[inputs]]` readers and starts no cascade.
   An isolated unit's contract is its watched files, any deleted file, and any file the graph does not cover.

3. **Trust.** A selector that failed or did not run turns `selected`, `outside_selector` and `test_cascade` into `uncertain`.
   A selector blind to cascades turns the three cascade kinds into `uncertain`.
   A full-run request turns `outside_selector` and `test_cascade` into `selector_full`.
4. **Stage.** The stage's rows remove kinds per group (`units` or a suite id) and send them to a `later` stage.
   `after_full_pass` rows apply only when the facts say a full run passed.
   A row with `unless_shared = true` applies only when no admitted `[shared]` file outside a unit changed.
   `"*"` is every kind that no other row of the stage lists for that group.
   A target whose obligations are all removed is `deferred`.
   A target the facts skip is `skipped`, whatever its obligations, unless the stage runs everything.
   A skip on the `later` stage also counts as running what was deferred there: the skip is the operator's call, and that stage's plan shows it with its reason.
   A suite whose only remaining kind is `selected` runs the selector's subset per variant.
   An `everything = true` stage runs every unit and every variant.

`postmono check` refuses an unknown kind, group or stage, a row whose `later` is its own stage, and a row whose `later` stage would defer one of the row's kinds again, with or without a full pass or a `[shared]` change.
It also refuses a `[run_all]` path, an `[[inputs]]` path or a reach trigger that `[admit]` never admits, since rules only see admitted files.
A path without wildcards must be admitted itself; a glob must overlap an `[admit] paths` or `runtime` glob, and excludes and `inert` are not checked for it.
With `--root`, it also refuses an `[[inputs]]` row that names a unit with no directory.

## Files

**facts.json**, written by the job that resolves the stage:

```json
{ "stage": "ready", "full_pass": false, "skips": { "some_unit": "quarantined" }, "stage_source": "pull_request" }
```

**Graph evidence** (`kind = "graph"`):

```json
{
  "format": 1,
  "complete": true,
  "covers": ["**/*.py"],
  "units": {
    "alpha": { "isolated": false, "watched": [] },
    "gamma": { "isolated": true, "watched": ["apps/gamma/api.py"] }
  },
  "imports": { "beta": ["alpha", "gamma"] }
}
```

A unit the graph does not list counts as non-isolated.

**Selector evidence** (`kind = "selector"`):

```json
{
  "format": 1,
  "status": "ok",
  "reason": "",
  "full_run": [],
  "sees_cascades": true,
  "subset": { "core": ["shared/test_core.py"] },
  "units": ["beta"]
}
```

`status` is `ok`, `failed` or `not_run`. A missing file reads as `not_run`.

A list field that is not a list of strings makes the whole file unknown, so the plan widens as if it were missing.

**Reach evidence** (`kind = "reach"`, read only when an admitted file matches its `triggers`):

```json
{ "format": 1, "complete": true, "targets": ["core", "gamma"] }
```

**plan.json** lists every unit and suite with a verdict: `run`, `deferred` (with `later` stages), `skipped` (with the facts' reason) or `unaffected`.
Each entry carries its obligations and the ids of the rows that removed any of them, and `decisions` explains each row.
A suite entry has `full` and, per variant, `{"run": "full"}`, `{"run": "subset", "files": [...], "rest_later": [...]}` or `{"run": "deferred", "later": [...]}`.
The same inputs give the same bytes.
