# PostMono reference

The full reference for [PostMono](README.md): the terms, the commands, the policy format, how a plan is made, the evidence, facts and plan formats, the edge cases, and how a repo adopts PostMono.
Start with the [README](README.md) to learn what PostMono does and why a change ran the tests it ran.

## Glossary

| Term           | Meaning                                                                                                                                                                                                                                                |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| policy         | The repo's rules, in `postmono.toml`. It lists what counts as a code change, the units, the suites, the evidence sources and the stages.                                                                                                               |
| unit           | A directory whose tests run as one job, for example one product or package. `[units] glob` finds them.                                                                                                                                                 |
| suite          | A shared test suite that belongs to no unit, for example the tests of the core application. It has one or more variants.                                                                                                                               |
| variant        | One run of a suite, such as a separate CI leg with its own settings. A plan runs each variant in full, as a subset, or not at all.                                                                                                                     |
| target         | A unit or a suite. Every target gets a verdict in the plan.                                                                                                                                                                                            |
| stage          | A point in a change's life where tests run, such as a draft, a review or a merge queue. The caller says which stage the current run is. Stages have no order of their own.                                                                             |
| later stage    | The stage that a deferred obligation moves to. Every stage row names one in `later`.                                                                                                                                                                   |
| caller         | The CI job that calls PostMono and acts on its plan. When PostMono writes no plan, the caller runs everything.                                                                                                                                         |
| facts          | `facts.json`: the current stage, whether a full run already passed, and the units an operator skips. The job that resolves the stage writes it.                                                                                                        |
| evidence       | Files that other tools write about the change or the tree, such as the import graph or a test selector's answer. PostMono checks each file before it uses it.                                                                                          |
| producer       | The tool that writes one evidence file. Producers belong to the repo, not to the core.                                                                                                                                                                 |
| admitted file  | A changed file that the policy treats as a code change, so it can give targets obligations. See [Admission](#1-admission).                                                                                                                             |
| placed file    | An admitted file that PostMono has given to its owner unit, which then has a `changed` obligation, or to the `[shared]` changes. Only placed files start cascades and walks through the import graph.                                                  |
| claimed file   | An admitted file that some rule gives an obligation: a unit owns it, or it matches `[shared]`, `[run_all]`, an `[[inputs]]` path or a reach trigger. An admitted file that no rule claims is `uncertain` for every target.                             |
| obligation     | A reason a target has to run, with a kind such as `changed` or `dependent`. See [the kinds table](#2-obligations).                                                                                                                                     |
| witness        | The files or reasons behind an obligation. `--explain` prints them after each kind.                                                                                                                                                                    |
| isolated unit  | A unit that other targets can reach only through a fixed list of its files, its watched files. The graph evidence says which units are isolated. A change to any other file of the unit reaches no other target, unless a `[shared]` file changed too. |
| watched files  | The files of an isolated unit that other code may import or load, as the graph evidence lists them per unit. A unit that is not isolated has no such list: other code may use any of its files.                                                        |
| contract       | The part of an isolated unit whose change can reach the unit's importers: its watched files, any deleted file, and any file the graph does not cover. A change to one of them is a contract change.                                                    |
| cascade        | Running more than the changed unit, because the change can reach other targets. The three cascade kinds are `test_cascade`, `unit_cascade` and `model_cascade`.                                                                                        |
| graph          | Evidence of kind `graph`: which units are isolated, their watched files, and which unit imports which.                                                                                                                                                 |
| selector       | Evidence of kind `selector`: a tool's answer about which test files a change needs (its subset), whether it sees cascades, and whether it requests a full run. Only an `ok` answer is trusted.                                                         |
| subset         | The test files that a trusted selector names, per variant. A suite can run its subset now and the rest at a later stage.                                                                                                                               |
| reach          | Evidence of kind `reach`: the targets that a special kind of change reaches, for example a schema change. It is read only when one of its trigger files changed.                                                                                       |
| links          | Evidence of kind `links`: the repo's symbolic links, so a change to a link target counts at the link's path too.                                                                                                                                       |
| full pass      | A full run of every test already passed for this change. Stage rows under `after_full_pass` can then defer more.                                                                                                                                       |
| verdict        | What the plan says for a target: `run`, `deferred` (waits for a later stage), `skipped` (an operator skip from the facts) or `unaffected` (nothing asks for it).                                                                                       |
| `uncertain`    | The obligation kind for "PostMono cannot tell": evidence is missing or broken, or no rule claims an admitted file. A stage row can defer it to a later stage, but nothing narrows it.                                                                  |
| adapter        | The repo's own code that builds or checks the policy from its sources and writes the evidence. See [Writing an adapter](#writing-an-adapter).                                                                                                          |
| model monorepo | The invented repo in `tests/model_monorepo/` that the tests and the examples plan against. Its unit, suite and stage names differ from any real repo's on purpose.                                                                                     |
| `chooser`      | The model monorepo's selector evidence source. Its units and its `core` suite take their subsets from it.                                                                                                                                              |
| `gate`         | The model monorepo's stage that stands for a merge queue. It has no rows, so it defers nothing, and the `local` and `review` stages defer cascades to it.                                                                                              |

## Commands

```sh
# The plan for a CI run: two revisions, the evidence directory and the facts file.
uv run --no-project tools/postmono/run.py pick --base <sha> --head <sha> --evidence-dir <dir> --facts facts.json --out plan.json [--require-stamps] [--explain]

# A local run: a saved diff and a stage name. full_pass is false and no unit is skipped.
git diff --name-status --no-renames <base>...<head> > diff.txt
uv run --no-project tools/postmono/run.py pick --diff-file diff.txt --evidence-dir <dir> --stage <name> --out plan.json --explain

# Check the policy file.
uv run --no-project tools/postmono/run.py check --root .
```

`pick` reads the policy from `<root>/postmono.toml` (`--root` defaults to `.`), or from the file that `--config` names.
`--explain` prints the written plan: one line per target that is not `unaffected`, then its obligations with their witnesses, then the stage rows that deferred any of them.
The evidence directory must lie outside `--root`; see [Where evidence is read from](#where-evidence-is-read-from).
Without `--evidence-dir`, every evidence source reads as missing, so the plan widens.

**Exit codes.**

- `0`: `pick` wrote the plan, or `check` found the policy valid.
- `2`: no plan was written. The policy, the facts or the diff could not be read, `--require-stamps` came without `--base` and `--head`, or the command line was wrong. The caller then runs everything.

A diff line must have the status `A`, `M`, `D` or `T` and one path, relative and with no empty, `.` or `..` segment.
So a rename line from a diff without `--no-renames` is refused, with exit 2.

## The policy file

The policy file has these tables:

| Table           | What it holds                                                                                                                      |
| --------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `[admit]`       | Which changed files start a plan and which are admitted. See [Admission](#1-admission).                                            |
| `[units]`       | `glob` finds the units. `tests`, `models`, `data` and `tests_beside` sort the files inside them. `subset_from` names a selector.   |
| `[suites.<id>]` | One suite: its `variants`, its selector (`subset_from`), and `empty_ok`, `empty_ok_beside` and `subset_needs` for empty subsets.   |
| `[shared]`      | `paths`: code outside the units that any unit can import, so a change to it walks the graph and asks the selector.                 |
| `[run_all]`     | `paths`: files whose change runs every target, such as lock files or the policy itself.                                            |
| `[[inputs]]`    | One row per data path, with the `units` that read it, for readers that the import graph cannot see.                                |
| `[evidence]`    | One entry per evidence source: its `kind` (`graph`, `selector`, `reach` or `links`), its `file` name, and `triggers` for a reach.  |
| `[[stages]]`    | One entry per stage: its `name`, `everything = true` for a stage that runs everything, and its `defer` and `after_full_pass` rows. |

Every path list is a list of globs.
`**` spans directories, and the last pattern that matches a path decides.
So a `!` pattern removes what earlier patterns matched, and a later pattern adds it back.

## How a plan is made

A plan is made in four steps.

### 1. Admission

A changed file **starts** the plan when it matches `[admit] paths` or `[admit] runtime`.
With no changed file that starts it, nothing starts and every target is `unaffected`, unless the stage runs everything.

A changed file is **admitted**, which lets it give obligations, when it matches `runtime`, or matches `paths` and not `[admit] start_only`.
A start-only file starts the plan and asks for nothing itself, so alone it runs nothing, and it is never `uncertain`.

`[admit] runtime` holds files that tests read while they run, such as prompt templates, which a broad exclude such as `!**/*.md` would otherwise drop.
`joins`, `joins_with_shared` and `joins_always` admit a file only once another file started the plan; see [Joining files](#joining-files).

### 2. Obligations

Each admitted file gives targets obligations of a kind, each with a witness.
An admitted file that no rule claims is `uncertain` for every target.

| Kind                   | In short                                  | Made when                                                                                    |
| ---------------------- | ----------------------------------------- | -------------------------------------------------------------------------------------------- |
| `changed`              | the unit's own files changed              | the unit owns the file                                                                       |
| `dependent`            | the unit imports what changed             | the unit imports a changed unit: one hop to an isolated unit's contract, any depth otherwise |
| `transitive_dependent` | the unit imports it through another unit  | more than one hop to an isolated unit's contract                                             |
| `selected`             | the selector named it                     | the selector names the unit or test files, and the target has a kind the subset narrows      |
| `outside_selector`     | the rest of a shared change               | a `[shared]` file changed: the part the selector did not name                                |
| `test_cascade`         | only tests of a non-isolated unit changed | a non-isolated unit changed, and only its test files changed (`[units] tests`)               |
| `unit_cascade`         | a non-isolated unit or a contract changed | a non-isolated unit changed (every target), or an isolated unit's contract changed (suites)  |
| `model_cascade`        | a data model changed                      | a `unit_cascade` whose file matches `[units] models`                                         |
| `selector_full`        | the selector asked for a full run         | the selector requested a full run                                                            |
| `run_all`              | a run-everything file changed             | a `[run_all]` file changed                                                                   |
| `reach`                | a reach evidence file names it            | a reach evidence file names the target                                                       |
| `input`                | a data file it reads changed              | an `[[inputs]]` path changed                                                                 |
| `uncertain`            | PostMono cannot tell                      | evidence is missing or incomplete, the selector is untrusted, or no rule claims a file       |

`outside_selector` and the three cascade kinds are the kinds that a trusted selector's subset can narrow.
A file matching `[units] data` claims its owner and its `[[inputs]]` readers, and starts no cascade.

The plan walks importers in the graph when a non-isolated unit has a placed file, when an isolated unit's contract changed, or when a `[shared]` file changed.
When a `[shared]` file changed too, any changed file of an isolated unit reaches its importers, contract or not.
The finer rules for test cascades, deletions, links and empty subsets are in [Edge cases](#edge-cases).

### 3. Trust

The selector's answer counts only as far as it can be trusted:

- A selector that failed, or whose file is missing, turns `selected` and every kind its subset narrows into `uncertain`.
- A selector blind to cascades turns the three cascade kinds into `uncertain`.
- A trusted selector that selects no test for a suite with a `unit_cascade` turns every `unit_cascade` into `uncertain`, since an empty subset cannot stand in for the cascade.
  A suite's `subset_needs` lists the variants that count here: a subset with no test in any of them is empty. It defaults to every variant, and each name must be a variant of the suite.
- A full-run request turns `outside_selector` and `test_cascade` into `selector_full`, and adds `selector_full` beside every `unit_cascade`.
  `selected` stays, so only a stage row can drop the subset.

### 4. Stage

The current stage's rows remove kinds per group (`units`, or a suite id) and send them to a `later` stage.

- `defer` rows always apply. `after_full_pass` rows apply only when the facts say a full run passed.
- `"*"` is every kind that no other row of the stage lists for that group.
- `why` is free text that the plan and `--explain` show for the row.
- The plan names a row `<stage>.defer[<n>]` or `<stage>.after_full_pass[<n>]`, counted from 0 in its list.

A row can carry conditions. It applies only when all of them hold:

| Condition                     | The row applies only when                                                                                                |
| ----------------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| `unless_shared = true`        | no admitted `[shared]` file outside a unit changed                                                                       |
| `unless_triggered = [...]`    | none of the named reach sources was triggered                                                                            |
| `unless_models = true`        | no changed file of the diff, admitted or not, matches `[units] models` without matching `[units] data` or `tests_beside` |
| `unless_outside_units = true` | every changed file of the diff, admitted or not, belongs to a unit or matches `[units] data` or `tests_beside`           |

Then each target gets its verdict:

- A target with no obligation is `unaffected`.
- A target whose obligations are all removed is `deferred`, with its `later` stages.
- A target that the facts skip is `skipped`, whatever its obligations, unless the stage runs everything.
  A skip on the `later` stage also counts as running what was deferred there: the skip is the operator's call, and that stage's plan shows it with its reason.
- A suite whose only remaining kind is `selected` runs the selector's subset per variant, and the rest of each variant at the `later` stages.
- An `everything = true` stage runs every unit and every variant.
- Any other target runs, and a suite then runs every variant in full.

`postmono check` makes sure that every deferral lands in a stage that runs it. See [Checking the policy](#checking-the-policy).

## Evidence

### Where evidence is read from

`pick` reads each evidence file by its `[evidence]` `file` name from `--evidence-dir`.
The config is refused, like any policy bug, when a `file` is not a plain file name: one with a `/` or `\`, `.`, `..` or an empty name.
Without `--evidence-dir` there is no evidence: every source reads as missing with the reason `no --evidence-dir given`, so the plan widens.
Evidence never comes from inside `--root`, where the change under test could have written it.
When the evidence directory, or the resolved path of an evidence file, lies inside the resolved root, that source reads as missing, with the reason.

### Stamps

Any evidence file may carry `"base"` and `"head"`, the full SHAs of the revisions it describes.
With `--base` and `--head`, `pick` resolves both with `git rev-parse`, and a stamp that differs makes its file read as missing (`<file> describes head <sha>, not <sha>`).
A file without stamps is read without this check.
With `--require-stamps`, a file without a `head` stamp reads as missing too.
A selector or reach file also needs a `base` stamp then, since its answer holds for one diff only.
The graph and links files describe the head tree alone, so they need only `head`.
`--require-stamps` also needs `--root` to have `--head` checked out, since the units come from the directories under `--root`.
A diff file names no revision, so with `--diff-file` stamps are not compared, and `--require-stamps` is refused.

### Graph evidence

`kind = "graph"`:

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

`covers` lists the files that the graph describes, such as every Python file.
A unit the graph does not list counts as non-isolated, so a producer must list every unit that can be isolated.
The file needs a `units` table with `isolated` true or false on every entry, a `watched` list on every isolated unit, `covers`, and an `imports` table, which may leave out a unit that imports nothing.
Without them the graph reads as malformed, which widens the plan.
A graph whose `units` or `imports` names a unit with no directory, as a key or an imported unit, is unusable: every cascade it would decide is `uncertain`, and the plan's evidence entry names the unit.
A changed file under a unit the `units` table leaves out, when `covers` matches it, makes every unit and suite `uncertain`, since nothing says whether that unit is isolated.

### Selector evidence

`kind = "selector"`:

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

`subset` lists test files per variant, `units` names the units the selector wants to run, `full_run` lists the reasons for a full-run request, and `sees_cascades` says whether the answer accounts for cascades.

`status` is `ok`, `failed`, `not_run` or `disabled`:

- `ok` is a trusted answer. It needs `subset`, `full_run` and `units`, each empty when it names nothing. Without one the file reads as malformed, since a missing field would otherwise read as an empty answer. `subset` may leave out a variant it selects no test for.
- `failed` means the selector could not answer, for example because its test durations are missing or it crashed.
- `not_run` means the selector did not run, because no changed file can be in its answer. The planner reads it as an `ok` answer that sees every cascade, requests no full run and names nothing.
- `disabled` means the selector is switched off for the run, so it gave no answer. The planner reads it like `failed`: untrusted, and blind to cascades.

A missing file reads as `not_run` too, but stays untrusted: the planner runs in full what the subset would have narrowed.
The producer rules for `not_run`, and the reasons a selector file reads as unknown, are in [Edge cases](#selector-files-that-read-as-unknown).

### Reach evidence

`kind = "reach"`, read only when a changed file matches its `triggers`:

```json
{ "format": 1, "complete": true, "targets": ["core", "gamma"] }
```

Each target it names gets a `reach` obligation, witnessed by the trigger files.
A missing or incomplete reach file, or one that names an unknown target, makes every target `uncertain`.

### Links evidence

`kind = "links"`: every tracked symbolic link and each repo path it runs through, one pair per path.

```json
{ "format": 1, "links": [{ "link": "apps/alpha/catalog/current.json", "target": "apps/alpha/catalog/items.json" }] }
```

A producer leaves out a link that sits where no test runs, so a change that reaches only that link plans nothing.
Each `link` and `target` is a repo path spelled as the diff spells it: not empty, no leading or trailing `/`, no `//`, and no `.` or `..` segment. A link is matched against changed paths as a string, so any other spelling would match nothing.
A missing or malformed links file, one without a `links` list or with a path spelled otherwise included, makes every target `uncertain`, since any changed path could be a link's target.
[Edge cases](#links) says how a change at a link target is placed.

## facts.json

The job that resolves the stage writes it:

```json
{ "stage": "ready", "full_pass": false, "skips": { "some_unit": "quarantined" }, "stage_source": "pull_request" }
```

`skips` maps a unit to the reason an operator skips it.
`stage_source` says what decided the stage, and the plan repeats it.
In a local run, `--stage <name>` stands in for the file, with `full_pass` false and no skips.

## plan.json

The plan lists every unit and suite with a verdict: `run`, `deferred` (with `later` stages), `skipped` (with the facts' reason) or `unaffected`.

- Each entry carries its obligations and the ids of the rows that removed any of them. `decisions` explains each row, with its `later` stage and its `why`.
- A suite entry has `full` and, per variant, `{"run": "full"}`, `{"run": "subset", "files": [...], "rest_later": [...]}` or `{"run": "deferred", "later": [...]}`.
- `admission` says whether anything `started` the plan, and lists under `uncertain` the admitted files that no rule claims.
- `reached` lists the units with a `changed`, `input`, `dependent` or `transitive_dependent` obligation.
- `inputs` holds the digests of the policy and the facts.
- The `evidence` summary has one entry per evidence source, with the reason the source was not used, if any. It also has `sha256`, the hex digest of the file's bytes, for every file `pick` read, so a recorded artifact can be checked against what the plan used.

The same inputs give the same bytes.

## Checking the policy

`postmono check` refuses a policy that the planner could not honor:

- an unknown kind, group, stage or `unless_triggered` reach source;
- a row whose `later` is its own stage, and a row whose `later` stage would defer one of the row's kinds again, with or without a full pass, a `[shared]` change or a triggered reach source;
- a `[run_all]` path, an `[[inputs]]` path or a reach trigger that `[admit]` never admits, since rules only see admitted files. A path without wildcards must be admitted itself; a glob must overlap an `[admit] paths` or `runtime` glob, and excludes and `start_only` are not checked for it;
- a second graph or links evidence source, since `pick` reads only one of each;
- a key it does not know in any table or row, since a misspelled rule or row condition would read as absent, and a value of the wrong type;
- a glob that, less a leading `!`, is not a relative path spelled as git spells one: no leading `/`, and no empty, `.` or `..` segment. `[units] glob` takes no `!` pattern.

With `--root`, it also refuses an `[[inputs]]` row that names a unit with no directory.
`pick` runs the same checks, apart from the `--root` one, so a policy that `check` refuses writes no plan.

## Edge cases

### Joining files

Some files count only beside another change, such as vendored files inside a unit.

- A changed file that matches `[admit] joins` and is not admitted starts nothing. Once another file started the plan and no `[shared]` file changed, it is placed like an admitted file.
- With a `[shared]` change, a joining file that matches `[admit] joins_with_shared` makes its unit `changed` and nothing more, and any other joining file counts for nothing.
- A changed file that matches `[admit] joins_always` and is not admitted starts nothing either. Once another file started the plan, it is placed like an admitted file, with or without a `[shared]` change.

### Test cascades

A `test_cascade` needs every changed unit file to be a test file or to match `[units] tests_beside`, the files that may change beside tests, such as docs.
A link's path is judged by the changed paths it stands for.
Otherwise the test files cascade like code.
Without a `[shared]` change in the diff, it also needs at least one changed unit file that is a test file, and every changed file of the diff, admitted or not, to be a unit's test file or to match `[units] data` or `[units] tests_beside`.

### Deleted files

The graph describes the head tree, so no edge names a deleted module's importers.
When the plan walks importers, a deleted file under a unit directory that the graph covers makes every unit `uncertain`, admitted or not.
Without a walk a deletion widens nothing.

### Links

A changed path that a links evidence pair names as a target, or a path under one or a directory above one, also counts as a change at the link's path (`link` plus the part under the target), whether or not it is admitted.
That path is placed like an admitted file, with two differences:

- `[units] data` does not stop its cascade.
- A link inside an isolated unit makes the unit `changed` and nothing more, unless the graph evidence names the link's path in the unit's `watched` list, which makes it a contract change.

### Shared changes without a usable graph

A `[shared]` file makes every unit `uncertain` when no usable graph exists: no graph evidence is configured, or the file is missing, malformed, incomplete or names a unit with no directory.
Only the graph can say which units the change reaches.

### Empty subsets

A `[shared]` file whose trusted selector selects no test for a suite is `uncertain` for every target, unless the suite's `empty_ok` explains the empty answer.
It does when every changed `empty_ok` file still exists, the selector sees cascades, and every other changed file belongs to a unit or matches the suite's `empty_ok_beside` without being admitted.

### Selector files that read as unknown

A producer writes `not_run` only for a run that would otherwise give an `ok` answer that sees every cascade, requests no full run and names nothing, because no changed file can be in the selector's answer.
A selector that cannot answer writes `failed`, never `not_run`, even when no changed file could be in its answer.
An answer blind to cascades or with a full-run request is not `not_run` either: the producer writes it as it is (`sees_cascades: false`, or the `full_run` reasons) or as `failed`.
A `not_run` file with `sees_cascades` other than true, or a non-empty `full_run`, `subset` or `units`, contradicts its status and reads as malformed (`failed`).

A list field that is not a list of strings makes the whole file unknown, so the plan widens as if it were missing.
So does a `subset` key that is no variant of a suite whose `subset_from` names this selector.
So does a `subset` entry that is no repo path, such as an empty name, since it would stand for a selected test that does not exist.
A trusted answer whose `units` names a unit with no directory reads as `failed`, since it may have meant a unit it left out.
A suite counts only the files under its own variants, so a selector that several suites share can leave one of them with an empty selection.

## Writing an adapter

The core owns the planning rules. Everything that knows a particular repo lives in that repo:

| Concern                                                               | The core (`tools/postmono/`) | The repo (its `postmono.toml`, producers and CI)       |
| --------------------------------------------------------------------- | ---------------------------- | ------------------------------------------------------ |
| Obligation kinds, the trust rule, stage deferral, the plan format     | yes                          | no                                                     |
| The config check (every deferral lands in a stage that runs it)       | yes                          | no                                                     |
| Unit globs, paths, stage names, suite and variant names               | no                           | yes, as data in `postmono.toml`                        |
| Which stage the current run is (events, labels, kill switch, history) | no                           | yes: the job that holds the tokens writes `facts.json` |
| Evidence production (import graph, test selector, reach scans)        | no                           | yes: each producer writes its documented format        |
| Scheduling, sharding, running, outcome scoring                        | no                           | yes                                                    |

A repo that adopts PostMono:

1. Writes `postmono.toml`, and runs `postmono check` on it in CI, so a broken policy fails its own change.
2. Writes one producer per evidence source, in the formats above, into a fresh directory outside the checkout. A producer that fails writes no file, so the plan widens.
3. Writes `facts.json` from the job that knows the stage.
4. Runs `pick`, and runs everything when `pick` exits nonzero or writes no plan.
5. Schedules the plan's work, and makes sure that each `later` stage really runs.
