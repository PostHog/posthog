# PostMono

PostMono applies a monorepo's test policy to the evidence about one change, and writes which suites each stage runs.

```sh
uv run --no-project tools/postmono/run.py pick --base <sha> --head <sha> --evidence-dir <dir> --facts facts.json --out plan.json [--require-stamps] [--explain]
uv run --no-project tools/postmono/run.py pick --diff-file diff.txt --evidence-dir <dir> --stage <name> --out plan.json   # local runs
uv run --no-project tools/postmono/run.py check --root .
```

Exit code 2 means no plan was written: the config, the facts or the diff could not be read, or `--require-stamps` came without `--base` and `--head`.
A diff line must have the status `A`, `M`, `D` or `T` and one path, relative and with no empty, `.` or `..` segment, so a rename line from a diff without `--no-renames` is refused.
The caller then runs everything.

## How a plan is made

1. **Admission.** A changed file starts the plan when it matches `[admit] paths` or `[admit] runtime`.
   It is admitted, which gives it obligations, when it matches `runtime`, or matches `paths` and not `[admit] start_only`.
   Every path list is a list of globs: `**` spans directories, and the last pattern that matches a path decides, so a `!` pattern removes what earlier ones matched and a later pattern adds it back.
   With no changed file that starts it, nothing starts, unless the stage runs everything.
   A start-only file starts the plan and asks for nothing itself, so alone it runs nothing and it is never `uncertain`.
   A changed file that matches `[admit] joins` and is not admitted starts nothing. Once another file started the plan and no `[shared]` file changed, it is placed like an admitted file.
   With a `[shared]` change, a joining file that matches `[admit] joins_with_shared` makes its unit `changed` and nothing more, and any other joining file counts for nothing.
   A changed file that matches `[admit] joins_always` and is not admitted starts nothing either. Once another file started the plan, it is placed like an admitted file, with or without a `[shared]` change.
2. **Obligations.** Each admitted file gives targets (units and suites) obligations of a kind, each with a witness.
   A file no rule claims is `uncertain` for every target.

   | Kind                   | Made when                                                                                    |
   | ---------------------- | -------------------------------------------------------------------------------------------- |
   | `changed`              | the unit owns the file                                                                       |
   | `dependent`            | the unit imports a changed unit: one hop to an isolated unit's contract, any depth otherwise |
   | `transitive_dependent` | more than one hop to an isolated unit's contract                                             |
   | `selected`             | the selector names the unit or test files, and the target has a kind the subset narrows      |
   | `outside_selector`     | a `[shared]` file changed: the part the selector did not name                                |
   | `test_cascade`         | a non-isolated unit changed, and only its test files changed (`[units] tests`), see below    |
   | `unit_cascade`         | a non-isolated unit changed (every target), or an isolated unit's contract changed (suites)  |
   | `model_cascade`        | a `unit_cascade` whose file matches `[units] models`                                         |
   | `selector_full`        | the selector requested a full run                                                            |
   | `run_all`              | a `[run_all]` file changed                                                                   |
   | `reach`                | a reach evidence file names the target                                                       |
   | `input`                | an `[[inputs]]` path changed                                                                 |
   | `uncertain`            | evidence is missing or incomplete, the selector is untrusted, or no rule claims a file       |

   A file matching `[units] data` claims its owner and its `[[inputs]]` readers and starts no cascade.
   A `test_cascade` needs every changed unit file to be a test file or to match `[units] tests_beside`; a link's path (see below) is judged by the changed paths it stands for. Otherwise the test files cascade like code.
   Without a `[shared]` change in the diff, it also needs at least one changed unit file that is a test file, and every changed file of the diff, admitted or not, to be a unit's test file or to match `[units] data` or `[units] tests_beside`.
   An isolated unit's contract is its watched files, any deleted file, and any file the graph does not cover.
   The plan walks importers when a non-isolated unit has a placed file, when an isolated unit's contract changed, or when a `[shared]` file changed. Then a deleted file under a unit directory that the graph covers makes every unit `uncertain`, admitted or not: the graph describes the head tree, so no edge names the deleted module's importers. Without a walk a deletion widens nothing.
   A changed path that a links evidence pair names as a target, or a path under one or a directory above one, also counts as a change at the link's path (`link` plus the part under the target), whether or not it is admitted.
   That path is placed like an admitted file, except that `[units] data` does not stop its cascade, and a link inside an isolated unit makes the unit `changed` and nothing more, unless the graph evidence names the link's path in the unit's `watched` list, which makes it a contract change.
   When a `[shared]` file changed too, any changed file of an isolated unit reaches its importers, contract or not.
   A `[shared]` file makes every unit `uncertain` when no usable graph exists: no graph evidence is configured, or the file is missing, malformed, incomplete or names a unit with no directory. Only the graph can say which units the change reaches.
   A `[shared]` file whose trusted selector selects no test for a suite is `uncertain` for every target, unless the suite's `empty_ok` explains the empty answer: every changed `empty_ok` file still exists, the selector sees cascades, and every other changed file belongs to a unit or matches the suite's `empty_ok_beside` without being admitted.

3. **Trust.** A selector that failed, or whose file is missing, turns `selected` and every kind its subset narrows into `uncertain`.
   A selector blind to cascades turns the three cascade kinds into `uncertain`.
   A trusted selector that selects no test for a suite with a `unit_cascade` turns every `unit_cascade` into `uncertain`, since an empty subset cannot stand in for the cascade.
   A suite's `subset_needs` lists the variants that count here: a subset with no test in any of them is empty. It defaults to every variant, and each name must be a variant of the suite.
   A full-run request turns `outside_selector` and `test_cascade` into `selector_full`, and adds `selector_full` beside every `unit_cascade`.
   `selected` stays, so only a stage row can drop the subset.
4. **Stage.** The stage's rows remove kinds per group (`units` or a suite id) and send them to a `later` stage.
   `after_full_pass` rows apply only when the facts say a full run passed.
   A row with `unless_shared = true` applies only when no admitted `[shared]` file outside a unit changed.
   A row with `unless_triggered = [...]` applies only when none of the named reach sources was triggered.
   A row with `unless_models = true` applies only when no changed file of the diff, admitted or not, matches `[units] models` without matching `[units] data` or `tests_beside`.
   A row with `unless_outside_units = true` applies only when every changed file of the diff, admitted or not, belongs to a unit or matches `[units] data` or `tests_beside`.
   `"*"` is every kind that no other row of the stage lists for that group.
   A target whose obligations are all removed is `deferred`.
   A target the facts skip is `skipped`, whatever its obligations, unless the stage runs everything.
   A skip on the `later` stage also counts as running what was deferred there: the skip is the operator's call, and that stage's plan shows it with its reason.
   A suite whose only remaining kind is `selected` runs the selector's subset per variant.
   An `everything = true` stage runs every unit and every variant.

`postmono check` refuses an unknown kind, group, stage or `unless_triggered` reach source, a row whose `later` is its own stage, and a row whose `later` stage would defer one of the row's kinds again, with or without a full pass, a `[shared]` change or a triggered reach source.
It also refuses a `[run_all]` path, an `[[inputs]]` path or a reach trigger that `[admit]` never admits, since rules only see admitted files.
A path without wildcards must be admitted itself; a glob must overlap an `[admit] paths` or `runtime` glob, and excludes and `start_only` are not checked for it.
It refuses a second graph or links evidence source, since `pick` reads only one of each.
It refuses a key it does not know in any table or row, since a misspelled rule or row condition would read as absent, and a value of the wrong type.
Every glob, less a leading `!`, must be a relative path spelled as git spells one: no leading `/`, no empty, `.` or `..` segment. `[units] glob` takes no `!` pattern.
With `--root`, it also refuses an `[[inputs]]` row that names a unit with no directory.

## Evidence lookup

`pick` reads each evidence file by its `[evidence]` `file` name from `--evidence-dir`.
The config is refused, like any policy bug, when a `file` is not a plain file name: one with a `/` or `\`, `.`, `..` or an empty name.
Without `--evidence-dir` there is no evidence: every source reads as missing with the reason `no --evidence-dir given`, so the plan widens.
Evidence never comes from inside `--root`, where the change under test could have written it.
When the evidence directory, or the resolved path of an evidence file, lies inside the resolved root, that source reads as missing, with the reason.

**Stamps.** Any evidence file may carry `"base"` and `"head"`, the full SHAs of the revisions it describes.
With `--base` and `--head`, `pick` resolves both with `git rev-parse`, and a stamp that differs makes its file read as missing (`<file> describes head <sha>, not <sha>`).
A file without stamps is read without this check.
With `--require-stamps`, a file without a `head` stamp reads as missing too.
A selector or reach file also needs a `base` stamp then, since its answer holds for one diff only.
The graph and links files describe the head tree alone, so they need only `head`.
A diff file names no revision, so with `--diff-file` stamps are not compared, and `--require-stamps` is refused.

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

A unit the graph does not list counts as non-isolated, so a producer must list every unit that can be isolated.
The file needs a `units` table with `isolated` true or false on every entry, a `watched` list on every isolated unit, `covers`, and an `imports` table, which may leave out a unit that imports nothing.
Without them the graph reads as malformed, which widens the plan.
A graph whose `units` or `imports` names a unit with no directory, as a key or an imported unit, is unusable: every cascade it would decide is `uncertain`, and the plan's evidence entry names the unit.
A changed file under a unit the `units` table leaves out, when `covers` matches it, makes every unit and suite `uncertain`, since nothing says whether that unit is isolated.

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

`status` is `ok`, `failed`, `not_run` or `disabled`.
A producer writes `not_run` only for a run that would otherwise give an `ok` answer that sees every cascade, requests no full run and names nothing, because no changed file can be in the selector's answer. The planner reads it as exactly that answer.
A selector that cannot answer, for example because its test durations are missing or it crashed, writes `failed`, never `not_run`, even when no changed file could be in its answer.
An answer blind to cascades or with a full-run request is not `not_run` either: the producer writes it as it is (`sees_cascades: false`, or the `full_run` reasons) or as `failed`.
A `not_run` file with `sees_cascades` other than true, or a non-empty `full_run`, `subset` or `units`, contradicts its status and reads as malformed (`failed`).
A producer writes `disabled` when the selector is switched off for the run, so it gave no answer. The planner reads it like `failed`: untrusted, and blind to cascades.
A missing file reads as `not_run` too, but stays untrusted: the planner runs in full what the subset would have narrowed.
An `ok` answer needs `subset`, `full_run` and `units`, each empty when it names nothing. Without one the file reads as malformed, since a missing field would otherwise read as an empty answer. `subset` may leave out a variant it selects no test for.

A list field that is not a list of strings makes the whole file unknown, so the plan widens as if it were missing.
So does a `subset` key that is no variant of a suite whose `subset_from` names this selector.
So does a `subset` entry that is no repo path, such as an empty name, since it would stand for a selected test that does not exist.
A trusted answer whose `units` names a unit with no directory reads as `failed`, since it may have meant a unit it left out.
A suite counts only the files under its own variants, so a selector that several suites share can leave one of them with an empty selection.

**Reach evidence** (`kind = "reach"`, read only when a changed file matches its `triggers`):

```json
{ "format": 1, "complete": true, "targets": ["core", "gamma"] }
```

**Links evidence** (`kind = "links"`): every tracked symbolic link and each repo path it runs through, one pair per path.

```json
{ "format": 1, "links": [{ "link": "apps/alpha/catalog/current.json", "target": "apps/alpha/catalog/items.json" }] }
```

A producer leaves out a link that sits where no test runs, so a change that reaches only that link plans nothing.
Each `link` and `target` is a repo path spelled as the diff spells it: not empty, no leading or trailing `/`, no `//`, and no `.` or `..` segment. A link is matched against changed paths as a string, so any other spelling would match nothing.
A missing or malformed links file, one without a `links` list or with a path spelled otherwise included, makes every target `uncertain`, since any changed path could be a link's target.

**plan.json** lists every unit and suite with a verdict: `run`, `deferred` (with `later` stages), `skipped` (with the facts' reason) or `unaffected`.
Each entry carries its obligations and the ids of the rows that removed any of them, and `decisions` explains each row.
A suite entry has `full` and, per variant, `{"run": "full"}`, `{"run": "subset", "files": [...], "rest_later": [...]}` or `{"run": "deferred", "later": [...]}`.
Its `evidence` summary has one entry per evidence source with the reason the source was not used, if any, and `sha256`, the hex digest of the file's bytes, for every file `pick` read, so a recorded artifact can be checked against what the plan used.
The same inputs give the same bytes.
