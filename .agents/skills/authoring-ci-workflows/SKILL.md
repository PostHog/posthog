---
name: authoring-ci-workflows
description: >
  Use when adding or editing a GitHub Actions workflow, composite action, reusable workflow, or `actions.lock` under `.github/`: new CI jobs, triggers, matrices, checkout/clone tuning, action pinning and lockfiles, GitHub App token auth, concurrency groups, `timeout-minutes`, `paths` filters, reusing an earlier passing result, caching, runner choice, or a new host CI downloads from (Depot egress allow list).
  Covers PostHog's workflow-authoring conventions and the reasons behind them: the 500-runs/10s dispatch cap, shallow vs full clone, per-SHA push concurrency, dedicated App-token rate-limit buckets, and fork-safe secrets on a public repo.
  Points to the linters (`bin/hogli lint:workflows`, actionlint) that enforce the mechanical rules, and to the narrower skills for production deploys, secrets, and Depot runners.
  Not for debugging red CI (use debugging-ci-failures) or wiring a new secret end to end (use managing-github-actions-secrets).
---

# Authoring CI workflows

Before you propose a change to CI, check [things already tried](../../../docs/internal/ci-things-already-tried.md) for the idea. It records what was measured, and why some good-sounding changes were reverted or rejected.

Conventions for `.github/workflows/**` and `.github/actions/**`.
The linters own the mechanical rules (below); this skill is the **judgment calls** they can't enforce.

## Before you write

- Copy from a canonical file rather than from memory.
  `ci-paths-filter.yml` is the smallest complete example, with triggers, concurrency, a timeout, an app token, and a Depot runner.
  Use `.depot/workflows/ci-backend.yml` for bounded-depth checkouts, per-SHA concurrency, draft/ready handling, and sharding.
- Related skills — reach for these instead of duplicating them here:
  - `/gating-production-deploys` — any job that pushes a prod image or dispatches a Charts deploy.
    Read its [ordered-image reference](../gating-production-deploys/references/ordered-image-releases.md) for new monorepo publishers and shared-build consumers.
  - `/managing-github-actions-secrets` — creating the GitHub App / secret a workflow reads.
  - `/depot-github-runners` — Depot runner labels and sizing.
  - `/debugging-ci-failures` — CI is red and you need to know why.

## What the linters already enforce

Run `bin/hogli lint:workflows` and `actionlint` before pushing — they gate CI, and they (not this list) are the source of truth for what's enforced.
Today that's: `timeout-minutes` on every job, the canonical PR concurrency block, a repo-wide budget for unscoped PR event dispatches, `dorny/paths-filter` negation safety, justification for full-depth checkouts, cache-write gating, semgrep service coverage, MCP path-filter coverage of the trees the MCP build compiles, Storybook path-filter coverage of every `staticDirs` source, required-check gate hygiene, secrets a reusable workflow reads being declared and passed by its callers, runner labels that name an OS version rather than a floating `-latest` alias, `#`-free values for the action inputs an inner shell re-parses, and generic GHA correctness (bad `secrets.*` / `needs:` refs, deprecated `::set-output`, unknown runner labels).
Renovate bumps actions in a weekly PR and regenerates `actions.lock` in the same PR.

## Check what a condition does before you push it

The linters check the shape of an `if:`; `tools/workflow-plan` checks what it does.
It evaluates every job and step condition with GitHub's own expression evaluator against a synthetic draft PR, ready PR, fork PR, merge-queue run, master push, hourly schedule, and manual dispatch, and prints which jobs run:

```bash
hogli ci:plan .depot/workflows/ci-backend.yml            # one row per job, one column per scenario
hogli ci:plan .depot/workflows/ci-backend.yml --steps changes
hogli test:workflows                                       # the pinned expectations, run in ci-lint-workflows
```

`tools/workflow-plan/tests/workflows.test.ts` pins the expected jobs and results for each scenario.
Drafts skip the product matrix; merge-queue runs use the full matrix.
Forks skip telemetry, and a `no-ci` draft still reports its gate.
Hourly runs use the matrices and skip PR-only checks.
Superseded runs record the gate as `cancelled`.
Every job with an `if:` in the backend and frontend workflows must appear in at least one expectation, or the coverage test fails.
When you change a condition in `.depot/workflows/ci-backend.yml` or `ci-frontend.yml`, update its expectation and run the suite.
Add expectations when introducing conditional jobs in another heavy suite.
The planner treats every paths filter as matched and uses stubbed step outputs for selector scripts.
It does not model trigger `paths:`, concurrency, or matrix expansion beyond a cell count; see [the README](../../../tools/workflow-plan/README.md).

## The dispatch budget (500 runs / 10s / repo)

GitHub caps _workflow-run dispatch_ at 500 runs per 10s per repo; overflow fails as `startup_failure` and takes unrelated runs in the same window down with it (a stack restack pushing many branches is the usual trigger).
**Minimize runs dispatched, not just work done** — draft status doesn't help, runs dispatch before skip logic applies.

- A reusable-workflow call counts as **one** run.
  Small always-fire PR workflows should be jobs under a single `workflow_call` parent, not their own dispatches (see `pr-updated.yml` / `pr-opened.yml` folded behind their parent — [fold pr housekeeping into one dispatch](https://github.com/PostHog/posthog/pull/68964)).
  Event-type scoping moves to job-level `if:` guards:

  ```yaml
  jobs:
    turbo:
      if: contains(fromJSON('["opened", "synchronize", "reopened"]'), github.event.action)
      uses: ./.github/workflows/ci-turbo.yml
  ```

- Prefer a trigger-level `paths:` filter over dispatch-then-skip: a run that only starts to no-op still spends a dispatch ([gate container workflows on trigger paths](https://github.com/PostHog/posthog/pull/68975)).

  ```yaml
  on:
    pull_request:
      paths:
        - '.github/workflows/ci-x.yml'
        - 'path/to/product/**'
    workflow_dispatch:
  ```

- **Judgment call — trigger `paths:` vs a runtime `dorny/paths-filter` job.**
  Use trigger `paths:` for a workflow that is _skippable as a whole_.
  Never put a trigger `paths:` on a workflow whose check is **required** by branch protection: a required check that doesn't dispatch on a PR leaves it stuck "waiting for status" and unmergeable.
  Keep those firing on every PR and gate internally with a `changes` job (also the right call when several jobs branch on different path sets).
  Heavy matrices (`ci-backend`, `ci-nodejs`) do exactly this — deliberate.
- Delete dead dispatchers outright.
  A disabled-but-still-triggered workflow keeps dispatching no-op runs against the cap — remove the trigger, don't just disable it.
- **A filter has to cover what the job actually compiles, not just where the code lives.**
  A build that reaches out of its own tree — through a tsconfig `paths` alias, a workspace dependency, a generated file — breaks when a filter lists only the service directory.
  The PR touching the imported tree skips the job, the merge-queue run skips it too, and the break lands on master, where it then fails every later PR whose diff does match.
  Cover the _enclosing directory_, not the imported file: the module drags its own relative imports along.
  When the imported tree is busy, give it a second filter output and gate only the jobs it can actually break, rather than widening the one that also fires an expensive suite.
  `WF009` derives the MCP filters' required trees from the MCP sources and fails when one is uncovered; a build with the same shape wants the same treatment.

## Concurrency

Every PR-triggered workflow gets the canonical block:

```yaml
concurrency:
  group: ${{ github.workflow }}-${{ github.head_ref || github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
```

- Cancel superseded **PR** runs; never cancel across **master** pushes.
  `WF002` rejects a bare `cancel-in-progress: true` on any push-triggered workflow.
  Where latest-wins is genuinely right (a cache warmer), say so with `# hogli-lint: allow-master-cancel -- <reason>`.
- Use `github.ref` as the fallback, never `github.run_id` — `run_id` is unique per run, so it silently gives every push its own group and dedup is lost.
- Publish-on-push workflows must not let two master pushes race `:latest` / a deploy dispatch.
  Key the push arm per-SHA (see `.depot/workflows/ci-backend.yml`):

  ```yaml
  group: ${{ github.workflow }}-${{ github.event_name == 'push' && github.sha || github.head_ref || github.ref }}
  ```

## Required-check gates

The "gate" is the collate job that emits the required status check by reading `needs.*.result`.
By convention its display name ends in `Pass` (`Django Tests Pass`, `Visual regression tests pass`), but `WF007` also finds gates structurally when a step reads `needs.<dep>.result`, because the convention is not universally followed.
A job that inspects results without gating anything opts out with `# hogli-lint: not-a-required-gate — <reason>` above the job key.
Gates and the workers they inspect share the **same** condition:

| Job     | Condition                 | Why                                                                                                           |
| ------- | ------------------------- | ------------------------------------------------------------------------------------------------------------- |
| Gate    | `if: ${{ !cancelled() }}` | It emits an explicit verdict on every completed run, and a superseded run records `cancelled`, not `failure`. |
| Workers | `if: !cancelled()`        | So a superseded run actually stops instead of holding the concurrency slot.                                   |

The gate condition must contain `!cancelled()`, with optional `${{ }}` wrapping.
`always()` is rejected: it is identical to `!cancelled()` on any run that is not cancelled, but on a superseded run it runs the gate after the cancel and reports `failure`, which inflates every CI failure-rate metric with runs a developer merely pushed over.

**Extra predicates may only be OR-ed on, never AND-ed.**
This is a correctness rule, not a style one.
A conjunction gives the gate a second way to be false, and a job skipped by its own condition records `skipped`, which branch protection reads as a pass.
Both conclusions occur in the same cancelled run: in [run 33496887370](https://github.com/PostHog/posthog/actions/runs/33496887370) `Calculate running time` recorded `cancelled` while `Backend coverage report` recorded `skipped`, because an AND-ed predicate of its own was already false.
A disjunction cannot be false while `!cancelled()` is true, so cancellation stays the gate's one false predicate and the conclusion stays `cancelled`.

Cancellation still fails closed.
A gate on `!cancelled()` that never starts records conclusion `cancelled`, never `skipped`.
Measured on a superseded run ([evidence](https://github.com/PostHog/posthog/actions/runs/33513529762)): the gate recorded `cancelled` with zero steps, while the `always()` control ran after the cancel and recorded `failure`.
GitHub's [status checks reference](https://docs.github.com/en/pull-requests/reference/status-checks) lists `success`/`neutral`/`skipped` as passing and never places `cancelled` among them, and a commit whose only checks are cancelled rolls up to `FAILURE` ([evidence](https://github.com/PostHog/posthog/actions/runs/33513732017)).
That is inference rather than a documented guarantee, which is the reason for the next rule.

**A workflow that cancels its own run must OR that signal onto its gate.**
`ci-backend` cancels itself when repo checks or OpenAPI types fail deterministically, to stop paying for runners on a failure a retry cannot fix.
Under a bare `!cancelled()` those real failures would report `cancelled` too, which both hides them from the failure-rate metric and rests merge safety on the inference above.
OR-ing the deterministic-failure output back on keeps the honest verdict, because the disjunct is true, so the gate dispatches despite the cancel:

```yaml
if: >
  !cancelled()
  || needs.repo-checks.outputs.deterministic_failure == 'true'
  || needs.check-openapi-types.outputs.deterministic_failure == 'true'
```

Measured on a self-cancelled run ([evidence](https://github.com/PostHog/posthog/actions/runs/33513529687)): the bare `!cancelled()` gate recorded `cancelled`, the OR-ed gate ran and recorded `failure`.
Only superseded runs then report `cancelled`, and every real failure keeps a `failure` conclusion.

**A failure-rate metric keyed on a gate job must exclude `cancelled`.**
Only `success` and a decisive failure are a verdict, so a denominator that counts `cancelled` measures push behavior, not test health.
Find those rows through the _run's_ conclusion, not the gate job's.
The gate job's own conclusion changed on 2026-09-04: a superseded gate recorded `failure` before that date and records `cancelled` after it.
A metric that drops the superseded rows from the numerator and the denominator stays comparable across that date.
One that filters on the gate job's conclusion alone does not.
The run's conclusion lives in the warehouse table `github_workflow_runs`.
The `posthog-ci-running-time` event cannot supply it: the action fills that event's `conclusion` property from the job named in its `status-job` input, and every caller passes a gate job name.
It writes the same value to the `workflow_run` group, so both of those fields carry a gate conclusion under a run-shaped name.
A metric keyed on jobs joins `github_workflow_jobs` to that table on `run_id`, then scopes the job side to a single `run_attempt`.
The runs snapshot keeps one row per run id, at its newest attempt, so an unscoped read stamps that conclusion onto every earlier attempt's gate and counts the gate once per attempt.
Do not enforce that scope by joining `run_attempt` equality: it blanks or drops every earlier attempt, which is the population that actually ran after a partial re-run (`products/engineering_analytics/backend/logic/views/job_costs.py` records that decision).
Reuse the canonical predicates instead of writing a new denominator: `CONCLUSIVE_RUN_CONDITION` in `products/engineering_analytics/backend/logic/queries/_workflow_filters.py`, and `computeHealthSummary` in `products/engineering_analytics/frontend/lib/runHealth.ts`.
That run-level key identifies superseded runs only where the workflow never cancels its own run.
Where it does (the rule above), a deterministic failure records run conclusion `cancelled` too, so the canonical predicates drop that honest `failure` together with the superseded rows.
Measured on Backend CI [run 34204389260](https://github.com/PostHog/posthog/actions/runs/34204389260): the run recorded `cancelled` while the `Django Tests Pass` gate recorded `failure`.
Keep those rows in the numerator and the denominator, and find them through the cancel jobs: each one dispatches only on its deterministic-failure signal, so a `success` from any of them marks that population on both sides of 2026-09-04.

Four rules for the gate body:

1. **Allowlist every dependency, never denylist.** Assert `success`/`skipped` and fail everything else.
   A dependency tested only against `== 'failure'` lets `cancelled` through, and one bad dependency is enough — a gate that clears four correctly and one with a bare `failure` test is still wrong.
   The trap is the `changes` detector: clearing it with `== 'failure'` and then reading `needs.changes.outputs.*` reports green on cancellation, because those outputs are empty and the gate takes its "nothing to test" exit.
2. **`needs` every job that produces coverage, and every upstream that can skip one.**
   If a job's failure would only cascade into a downstream job being _skipped_, the gate reads that as a pass and you get a green check with zero tests run.
   The usual shape is a `changes` detector one step above the suite: it fails, the suite skips, and the gate reports success having run nothing ([measured on ci-nodejs](https://github.com/PostHog/posthog/actions/runs/32472790735)).
   Name every job whose failure would skip one you do test, not only the direct ones.
   Stop there. A test selector whose failure leaves the suite running in full is not gate-critical, and demanding it turns a recovered run into a red required check.
3. **Legitimate skips must still pass.** A frontend-only PR skips backend jobs by design.
4. **Every dependency's result must reach a fail-closed allowlist guard.**
   One inline `if` per dependency is the clearest form, but a shared shell helper or an `env:` block is equally fine: `WF007` traces each result through assignments, `${!var}` indirection, and helper argument positions within that step.
   The guard must compare with `!=`, join multiple allowed values with `&&`, and unconditionally `exit 1` when entered.
   Comparisons in another step, comments, logs, or branches that do not exit nonzero prove nothing and are rejected.
   A result whose guard `WF007` cannot follow is reported rather than assumed safe, so an unusual routing may need the checks moved inline.

`WF007` enforces 1, 2, 4, and the `!cancelled()` condition, and it takes the dependency list from `needs:` as well as the step body, so a job you wired into `needs:` and then forgot to test is reported rather than silently trusted.
For rule 2 it walks the `needs:` graph above each dependency and reports any job the gate does not test, which is the half a linter can see.
It follows an edge only when the upstream's failure would actually skip the job below it.
A job whose `if` calls no status function is skipped by any failed upstream, and so is one held behind `success()` or `cancelled()`, since neither is true in that state.
A job that reaches `always()`, `!cancelled()` or `failure()` keeps running, and is skipped only where its own condition compares against the failed job and goes false: an output reads back empty, while `result` reads back `failure`, so a recovery path testing `result == 'failure'` still runs.
The half it cannot see is a coverage job with no `needs:` edge into the gate at all: "reporting job" and "coverage job" look identical from outside the graph, so that one is on you and the reviewer.

### What GitHub does with each conclusion

Rule 3 works because a `skipped` check run satisfies a required context, in the Trunk queue as well as on GitHub. `Build Docker image` rides on that: it concludes `skipped` on most PRs and they merge anyway.

Three cases behave in ways the name does not suggest:

- A required context that **no check run reports** stays pending and blocks. A trigger-level `paths:` filter that silences the whole workflow produces exactly this.
- A **job-level** `continue-on-error: true` posts a `failure` check run even though dependents read `success` and the run goes green. Use step-level `continue-on-error` plus an explicit verdict step instead.
- A **matrix that expands to zero cells** fails its dependents on GitHub Actions and posts no check run at all. Guard any `fromJSON` matrix with an `if:` that skips the job when the list is empty.

Most required checks in this repo's `master` ruleset are pinned to the `github-actions` app, `integration_id: 15368`.
Backend CI has two exceptions.
`Backend CI on Depot / Test results` is pinned to the PostHog tests app, `2492437`.
`Backend CI on Depot / Django Tests Pass on Depot` has no app pin because Depot posts it from more than one app.
A check from another app cannot satisfy a pinned requirement, even when its name matches.
See [`/depot-ci`](../depot-ci/references/posthog-check-run-semantics.md) for measurements and the rulesets query.

## Checkout / clone — sparse first, then shallow

This repo is 45k tracked files and 4.6 GiB of packed objects, so **what you materialize costs more than how much history you fetch**.
Measured checkout-step durations, from the GitHub API on real runs:

| Pattern                                         | depot-ubuntu-24.04 | GitHub-hosted ubuntu |
| ----------------------------------------------- | ------------------ | -------------------- |
| `sparse-checkout` of a few paths, cone mode off | 0–7s               | 0–7s                 |
| plain checkout (depth 1)                        | 11–13s             | 22–44s               |
| `fetch-depth: 1000` + `filter: blob:none`       | 53–59s             | —                    |

- **Biggest lever: check out only the paths the job reads.**
  Sparse-checkout is not just for single files — a job that runs a local composite action, reads a JSON config, or lints one directory should name those paths and nothing else.

  ```yaml
  - uses: actions/checkout@<sha> # v6
    with:
      sparse-checkout: |
        .github/actions/paths-filter
        .github/clickhouse-versions.json
      sparse-checkout-cone-mode: false
  ```

- **Always set `sparse-checkout-cone-mode: false`.**
  Cone mode additionally materializes every file in the repo root — here 70 files and 21.5 MB, `.test_durations` alone 18.5 MB — which is most of what you were trying to avoid.
  Cone mode also only takes whole directories, so it drags in all of `bin/` when you wanted one script.

- **`filter: blob:none` is counterproductive if the job then materializes the tree.**
  It removes blobs from the fetch, but `git checkout` immediately lazy-fetches every blob in HEAD in a second round trip, which is slower than having fetched them in the pack.
  That lazy fetch also intermittently fails its per-blob credential lookup with `could not read Username for github.com` (#59779, blocked a merge until retried).
  Pair `blob:none` with `sparse-checkout` so the lazy fetch is a handful of blobs, or drop it and take the plain depth-1 checkout.

- **Default:** plain `actions/checkout` (depth 1). Add nothing.

- **Asking for changed files or a merge base:** ask the GitHub API, not local history.
  On `pull_request` the checkout's HEAD is the merge commit, so `repos/{repo}/compare/{default_branch}...{merge_sha}?per_page=1` returns the merge base and the change set in one call.
  It lists at most 300 files, so a list at the cap is truncated. Past it, fetch the merge base without blobs and `git diff --name-only --no-renames <sha> HEAD`, which reads only trees.
  `repos/{repo}/pulls/{n}/files` is no substitute: it diffs the PR head against its own base, not the merge commit, and reads whatever head the PR has when the call runs.
  List a rename's `previous_filename` too, since the old path counts as deleted.
  To read one file at the merge base, `git fetch --no-tags --depth=1 --filter=blob:none origin <sha>` and `git show <sha>:<path>` it, or use the contents API.
  `trunk-impacted-targets.yml` is the reference.

- **Diffing against the PR base:** you need real history, so bound the depth, filter blobs, **and** sparse-checkout the files the job reads:

  ```yaml
  - uses: actions/checkout@<sha> # v6
    with:
      fetch-depth: 1000
      filter: blob:none
      sparse-checkout: .github/actions/paths-filter
      sparse-checkout-cone-mode: false
  - name: Fetch PR base for affected diff
    if: github.event_name == 'pull_request'
    env:
      BASE_REF: ${{ github.event.pull_request.base.ref }}
    run: git fetch --no-tags --depth=1000 --filter=blob:none origin "$BASE_REF:refs/remotes/origin/$BASE_REF"
  ```

  A sparse working tree does not affect `git merge-base`, `git diff <a>...<b>`, `git log --name-status`, `git ls-tree`, `git ls-files`, or `git show <rev>:<path>` — those read the object database or the index.
  Only commands that compare against the worktree (`git diff HEAD`, `git status`) see the skip-worktree entries.
  One caveat when `blob:none` is also set: `git show <rev>:<path>` still needs that blob, and a sparse checkout never downloaded it, so the read becomes a lazy fetch that can fail.
  Name any file a step reads that way in the sparse set — `ci-dagster.yml` does this for `docker-compose.base.yml`, whose contents feed a cache key.

- **`changes` / paths-filter gating jobs:** on `pull_request` the vendored `.github/actions/paths-filter` diffs via the GitHub API and never touches the tree.
  Its opt-in reuse of an earlier passing result also reads only the API (see [Reusing an earlier passing result](#reusing-an-earlier-passing-result)).
  The only reason to check out is that a local action must exist on disk, so sparse-checkout `.github/actions/paths-filter` plus any file the job's own steps read.
  **Never pass `base: HEAD` to paths-filter from a sparse job** — that routes it to `git diff HEAD`, which a sparse worktree makes return nothing, so every downstream job silently skips green.

- **If one step in a gating job needs history, check the history out in a second, conditional step.**
  `ci-nodejs.yml`'s affected-crate detection diffs the merge base, so its `changes` job used to carry a full-history checkout: 75s of an 80s job (median of 12 runs), and every job in the workflow waits on it.
  A sparse filter-action checkout for the gate first, then a `fetch-depth: 0` + `filter: blob:none` + sparse `rust/ proto/ .github/` checkout behind `steps.filter.outputs.rust == 'true'`, puts the ~2s path on every run that does not touch Rust and leaves Rust runs paying what they paid before.

- **Foot-gun:** `git fetch --deepen=N` with **no refspec** falls back to the wildcard `refs/heads/*` and pulls _every branch_.
  Always pass an explicit, `--no-tags`, `--filter=blob:none` refspec scoped to the base ref.
  (Bumping `actions/checkout`'s own `fetch-depth` is safe — it uses a scoped `refs/pull/N/merge` refspec.)
- The linter rejects `fetch-depth: 0` unless you add `filter: blob:none`, use `sparse-checkout`, or justify it with `# hogli-lint: allow-full-depth-checkout -- <reason>`.
  Genuinely full-history jobs: repo mirroring (`foss-sync.yml`), tag/submodule version math (`release-cli.yml`, `desktop-tag.yml`).
  Most base-diff jobs should use bounded `1000 + blob:none` **plus** a sparse set.

## Pinning and tool versions

- **Pin third-party actions to full 40-character commit SHAs** with `# vX.Y.Z` comments.
  Workflows already listed in `.github/workflows/actions.lock` may use exact version tags backed by locked commits, or keep a locked branch name when `gh-actions-lock` rewrites a branch-tip commit.
  Before editing one or the lockfile, read [Maintaining workflow lockfiles](references/workflow-lockfiles.md) for the exact rule and follow-up.
  Keep inline SHA pins elsewhere: copying an onboarded workflow does not onboard its copy.
  The other sanctioned exception is a debug-only action.
  In-repo composites use a local path with no ref (`uses: ./.github/actions/pnpm-install`).
- **Node version comes from `.nvmrc`** — `node-version-file: .nvmrc`, never a hardcoded `node-version:`.
  Sparse-checkout `.nvmrc` if the job has no checkout.
- **Pin `setup-uv`'s `version:`** — an unpinned `setup-uv` calls the GitHub API on every job and burns the rate limit.

## Never splice a caller's input into a command an inner shell re-parses

A composite action that builds `sh -c "... $INPUT"` hands the container's shell a **script**, not a flag list. That inner shell re-parses it, and `exec` replaces the shell on the first command — so a token that ends a command there truncates every flag after it. With `#`, a newline or `;` the truncation is silent: `exec` never returns, nothing else runs, and the job exits 0. `&` and `|` truncate the command too, but the leftover flag then runs as a command of its own and the step fails with 127.

The input reaches it looking innocent. Inside a YAML block scalar (`args: >-`) a `#` is **data**, not a YAML comment, and a more-indented line is not folded, so it keeps its newlines. Neither needs unusual input — a note or an indented flag is enough.

Measured on [#101671](https://github.com/PostHog/posthog/pull/101671) before this was fixed: `semgrep-go` loaded 5 of the 7 configs it listed, `semgrep-rust` 5 of 7, `semgrep-general` 4 of 6, and the `--exclude-rule` / `--include` scopes below the comment went with them. CI was green throughout.

Quoting harder is not the fix — the value already sits inside double quotes, and another pair collapses every flag into one argument. **Split it yourself and pass positional parameters**, the way `.github/actions/semgrep-ci` now does:

```bash
set -f                          # split on whitespace WITHOUT expanding globs
semgrep_args=($SEMGREP_ARGS)
set +f
... sh -c 'exec tool ... "$@"' sh "${semgrep_args[@]}"
```

Nothing re-parses the value: each word reaches the tool verbatim, a glob arrives unexpanded for the tool to match itself, and a stray `#` becomes an argument the tool rejects loudly instead of a comment that eats the rest.

`WF012` watches for the pattern coming back. It flags any action that splices an input into an inner shell, and checks that action's callers until it stops. An empty `SHELL_SPLIT_INPUTS` is the healthy state.
`#` stays fine in every other input — `dorny/paths-filter` `filters:`, `actions/github-script` `script:`, a webhook `payload:` — so the rule is per-input, never blanket.

## Network fetches

Downloads from outside the runner need retries, or a transient reset becomes a red check with no findings ([actionlint died on `curl: (35)`](https://github.com/PostHog/posthog/actions/runs/32022348027/job/95364480249)).

```bash
curl -fsSL --retry 5 --retry-all-errors --retry-max-time 60 --connect-timeout 10 -o "$out" "$url"
```

- `--retry-all-errors` is the part that catches a reset; plain `--retry` covers only timeouts and 408/429/5xx, and `--retry-connrefused` adds `ECONNREFUSED`, not `ECONNRESET`.
- Drop it on GitHub API calls: with `-f` it also retries 403 and 404, spending five more requests on an already-empty token bucket.
- No `--retry-delay` (it replaces exponential backoff with a fixed wait). Keep `-f`, or an error page lands in your output file at exit 0.
- Don't retry anything non-idempotent (webhook posts, telemetry), or where a shell loop or readiness wait already retries.

### New hosts need the egress allow list

Depot runners reach only the hosts on the organization's egress allow list, which devex keeps in Depot, outside this repo.
When a change makes a Depot job contact a host it did not before (a download, a new action or image, a webhook, a redirect target), tell the developer, add an `Egress:` line to the PR description, and send it to devex with `hogli devex:feedback`.
[The egress reference](references/egress-allow-list.md) has the steps, what to try before asking for a rule, and how to see what a job contacts.

## Tokens — dedicated App tokens for high-volume calls

`GITHUB_TOKEN` shares one ~15k req/hr bucket across every job of every run in the repo; it goes hot at merge peaks and change-detection jobs fail before real work starts.
A dedicated GitHub App installation is its own bucket — rate-limit headroom plus blast-radius isolation.

```yaml
- uses: actions/create-github-app-token@<sha> # v3.1.1
  id: app-token
  # forks can't read org secrets — fall back to github.token
  if: github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository
  with:
    client-id: ${{ vars.GH_APP_POSTHOG_PATHS_FILTER_APP_ID }}
    private-key: ${{ secrets.GH_APP_POSTHOG_PATHS_FILTER_PRIVATE_KEY }}

# a later step consumes the token (falling back to github.token on forks):
- uses: some-action@<sha>
  with:
    token: ${{ steps.app-token.outputs.token || github.token }}
```

- **Right-size, don't over-isolate.** One heavy consumer (change detection on a hot matrix) deserves its own app; a long tail of light workflows can share `GITHUB_TOKEN`.
  Convention: `GH_APP_<PURPOSE>_APP_ID` (an org **variable** — app IDs are not sensitive) + `GH_APP_<PURPOSE>_PRIVATE_KEY` (an org secret).
- **Use variables for non-sensitive configuration** (IDs, dates, limits, switches), because each workflow can access at most 100 organization secrets. Keep credentials and other sensitive values in secrets. Do not log confidential values, even when GitHub masks secrets.
- Cross-repo tokens set explicit `owner:` + `repositories:` (least privilege).
- Creating the app + secret is out of scope here — use `/managing-github-actions-secrets`.

### Secrets in reusable workflows

A `workflow_call` workflow receives no secrets on its own.
A `secrets.X` it reads interpolates to an empty string unless it declares `X` under `on.workflow_call.secrets` and every caller passes it, or a caller uses `secrets: inherit`.
Nothing fails when that happens: an App-token step under `continue-on-error` falls back to `github.token` and the check stays green, which is how `ci-turbo` silently lost its dedicated rate-limit bucket.
`WF010` fails an undeclared read, and fails a caller that omits a secret declared `required: true`.
Declare `required: false` only when the callee genuinely works without the value, the way a smoke-test build withholds a publish key on purpose; that is the callee's promise, and the linter takes it at its word.

## Forks and untrusted PRs (public repo)

Fork `pull_request` runs (and Dependabot) get a read-only `GITHUB_TOKEN` and no secrets.
Make those runs pass, and never let untrusted code reach a secret.

- Guard secret-needing steps with `if: github.event.pull_request.head.repo.full_name == github.repository`, and degrade rather than fail (`|| github.token`, or the raw test outcome).
- Secret-injecting builds (BuildKit `--secret`, registry login) must skip forks — gate **both** the `changes` job and any `always()` build job ([block fork PRs from rust image build](https://github.com/PostHog/posthog/pull/68628)).
- Comment or label only on same-repo PRs — the fork token can't write.
- To act on a fork PR with secrets/write (reviewer or label bots), use `pull_request_target`: base-repo permissions, but it must **never check out and run fork code**. That's why those workflows can't fold into a `pull_request` parent.
- First-time contributors need maintainer approval before workflows run (`action_required`) — expected.
- Depot CI runs no fork PR at all, so a fork PR never gets the required backend check and is re-created in-repo after review. Never re-push a fork's head in-repo to get it a Depot run before that review. See [Pull requests from forks](../../../docs/published/handbook/engineering/fork-pull-requests.md).

## Timeouts

Every job sets `timeout-minutes`, sized ~2-3x observed max; gate/aggregation jobs get ~5m.
The default is 6 hours — a hung job burns paid minutes silently.
**Caveat:** `timeout-minutes` is invalid on a job that only `uses:` a reusable workflow — put the timeout inside the called workflow instead.

## Caching

Route through the shared composites rather than hand-rolling `actions/cache`: `./.github/actions/pnpm-install` (single `pnpm-<os>-<lockhash>` key, restore only; `pnpm-store-cache.yml` writes it on master), `astral-sh/setup-uv` with `enable-cache: true`, Depot cache via `./.github/actions/build-n-cache-image`.
One canonical key per artifact; gate saves to master or key deliberately per-ref.

**pnpm on a `depot-*` runner uses Depot Cache, not GitHub Actions cache.** Depot transparently handles the `actions/cache` API calls made by `pnpm-install`.
`pnpm-store-cache.yml` warms two separate backends: Depot Cache on its `depot-*` matrix leg and GitHub Actions cache on its `ubuntu-*` leg.
Never use GitHub's cache API, usage total, or 10 GB limit to diagnose pnpm caching on Depot jobs, and do not propose migrating those jobs to Depot Cache: they already use it.
Inspect Depot's cache data for Depot jobs and GitHub's cache data only for GitHub-hosted jobs.
Keep the pnpm writer master-only because Depot Cache is repository-scoped and has no branch isolation.
PR-scoped writes on GitHub-hosted runners still fragment GitHub's 10 GB LRU cache.

**Any job that runs `manage.py migrate` against a fresh Postgres must restore the master schema dump first**, keeping the migrate as a seconds-long top-up.
A from-scratch replay of the full migration history grows with every migration merged and already costs more than most jobs' `timeout-minutes`, so an uncached migrate is a timeout that hasn't fired yet ([agent-skills cancelled at 30 min with the checks green](https://github.com/PostHog/posthog/actions/runs/32250956659/job/96061773764)).
Copy the three steps (compute keys, `actions/cache/restore`, prime) from `ci-agent-skills.yml` for compose-stack jobs or `ci-rust-flags-integration.yml` for service-container jobs; `hogli db:restore-schema-fresh` reads `TARGET_DB` to pick the database.
A miss falls through to the full migrate, so the restore is never a correctness risk.
The only sanctioned exception is a job whose purpose is validating the migration history itself (ci-backend's `check-migrations`), where a restored dump would mask what it checks.

## Token scopes

Declare `permissions:` in the workflow, either one top-level block or one per job (stricter, and what most workflows here do).
The repository default is read-only, so a workflow without a block works today and silently inherits whatever the default becomes next.
`hogli lint:workflows` runs `WF015-explicit-permissions` over every workflow on an untrusted trigger (`pull_request`, `pull_request_target`, `issue_comment`, `workflow_run`).

A trusted-context trigger (`pull_request_target`, `issue_comment`, `workflow_run`) runs with the base repository's token and secrets, so it must never check out the pull request head: that puts contributor code one `run:` step away from those credentials.
Check out the base ref and read the head commit as data instead.
`WF016-untrusted-trigger-checkout` fails closed: on a trusted trigger, a checkout's `ref:` and `repository:` may only be literals or read base-side contexts (`github.sha`, `github.ref`, `github.event.pull_request.base.*`, `github.event.repository.*`, `vars.*`).
`env.*`, `matrix.*`, `needs.*.outputs`, `steps.*.outputs` and event payload fields are reported, because any of them can carry the head SHA.
Local reusable workflows are followed to any depth, and a callee's `inputs.<name>` is judged by what its caller passes, or by the input's `default:`.
A job that builds the head on purpose, behind its own approval gate, puts `# hogli-lint: allow-trusted-checkout -- <reason>` above its job key (`canary-flags-enable.yml` does).

A reusable-workflow call is exempt from `WF015` only while every job the callee runs declares its own `permissions:`, following the callee's own local calls; a bare job anywhere in that chain is reported on the caller, because at that point it inherits the default.

## Required status checks

The checks that gate a merge live in the `master` branch ruleset, outside this repository, and a renamed job that produces one leaves every pull request waiting for a check that will never report.
`.github/required-status-checks.txt` mirrors that list so a change to it is a diff, and `WF017-required-status-checks` fails when a listed name has no producing job, or when the job producing it sets `continue-on-error` (which reports the check green whatever the job did).
A check posted from a step through the checks API, like `Backend CI on Depot / Test results`, counts as produced only when the name sits inside a step that calls the checks API (`check-runs`), so a leftover `echo` of a renamed check does not hide the rename.

After changing the ruleset, run `bin/refresh-required-status-checks` and commit the result with the ruleset change.

## Runners

`depot-ubuntu-<version>[-<vCPU>]` for build/compute-heavy jobs (the `-4`/`-8` suffix bumps CPU from the 2-vCPU default); GitHub-hosted for light jobs.
Two kinds of light job go on Depot instead, because their GitHub-hosted queue costs more than their work: one on the critical path of a merge-queue required check, which picks Depot on `trunk-merge/` runs only, and one whose queue lands on a required-check lane a pull request waits on. The second kind is any job whose `started_at - created_at` is minutes for seconds of work: a `changes` detector first in its workflow, or a gate that only reads `needs` results.
A job that runs fork-controlled code keeps the GitHub-hosted fallback, because Depot injects cache credentials ambiently and withheld fork secrets do not cover it. The expression in `ci-frontend.yml` is the shape to copy.
**Name the OS version, never `ubuntu-latest`.**
GitHub moves the `-latest` aliases to a new image on its own schedule (24.04 became `latest` in 2025, 26.04 follows), which changes the toolchain and system packages under every job at once with nothing in this repo to bisect.
`WF011` rejects `ubuntu-latest`, `macos-latest`, `windows-latest` and the `depot-*-latest` mirrors in `runs-on` and in `strategy.matrix`, so use `ubuntu-24.04` (or `depot-ubuntu-24.04`) and land an image bump as its own PR.
A runner matrix that an expression builds (`fromJSON(needs.plan.outputs.val)`) is opaque to the linter, so it fails closed: pin the labels where they are generated (`dist-workspace.toml` for the release workflows) and put `# hogli-lint: allow-generated-runner-matrix -- <where they are pinned>` above the job key.
New Depot labels must be added to the allow-list in `.github/actionlint.yaml` or actionlint fails.
**Size a test job from its own queue, not from its average.** A shard count that hides setup work, or a runner that cannot host the workers a test phase needs, is a wall-clock floor no cache removes. Compare the same job on the two sizes before you pick one: the merge queue and a pull request run the same suite, so a queue run is the A/B.
**A pytest step is single-core, so count the steps before you size the runner.** A job that runs four pytest steps one after another leaves every core above the first idle. `Warehouse sources checks and tests` was a 2-vCPU runner for four serial steps, and `-n auto` on any of them could only start two workers because there were two cores. On `depot-ubuntu-24.04-4` its catalog step went from 146-176s to 107-120s and its repo invariants from about 159s to 94-109s, taking the job from a 789s median to 698s. Give `-n auto` only to suites whose files are independent units of work: no database fixture, and no import from a sibling tree. A suite that is not independent fails loudly on the first run, which is how a parameterised test over a `set` surfaced: its ids followed the hash seed, so two xdist workers collected different lists. Fix that at the test with `sorted()`, as `docs/internal/ci-things-already-tried.md` says, rather than pinning `PYTHONHASHSEED`. **Weigh the suite's granularity first, too:** 46,736 tests that each take under 20ms went from 346s in one process to 604s across four workers, because dispatch costs more than the tests do.

Sizing the Playwright job: the E2E `playwright` job runs on `depot-ubuntu-24.04-16` with 12 Playwright workers and 8 Granian workers in the merge queue, and on `depot-ubuntu-24.04-8` with 6 and 4 on a pull request. Ten full runs a side, the test step takes a median 426s at 6 workers on 8 vCPU against 252s at 12 workers on 16 vCPU, and the job wall 12.6 min against 9.1 min. Workers scale together: extra Playwright workers without extra Granian workers added test failures and no speedup, so the size is what buys the wall. The larger runner costs about 45% more billed vCPU minutes for that job, which is why it stays with the queue: a queue run's wall gates a merge, and a pull request mostly runs selected specs where setup dominates. Sizing every pull request run up was measured at about +$1.9k a month, so it needs a week of `runner_billing_multiplier` telemetry from the capture job before anyone proposes it again.

**A job that runs on `push`, `schedule` or `workflow_run` also runs in the private mirror.**
That mirror gets every master commit and is the repository with `CD_DEPLOY_ENABLED`, but it is private, so its GitHub-hosted minutes are billed where this repository's are free.
Give such a job `runs-on: ${{ (github.repository_owner == 'PostHog' && github.repository != 'PostHog/posthog') && 'depot-ubuntu-24.04' || 'ubuntu-24.04' }}`, the way the fan-in gates and the CD jobs do.
Key the expression on this repository and never name the mirror in a workflow.
The owner check keeps personal forks on GitHub-hosted runners, because Depot serves only repositories the organization owns.
Do not guard CD out of the mirror with `github.repository == 'PostHog/posthog'`: deploys run there.

Details: `/depot-github-runners`.

## Draft vs ready-for-review

The merge gate is the merge queue's run on a `trunk-merge/` branch.
So a heavy suite runs its narrowed subset on drafts _and_ on ready PRs, and only the queue run takes the full matrix.
`ci-backend.yml`, `ci-frontend.yml`, `ci-storybook.yml`, and `ci-e2e-playwright.yml` all work this way.
A later push that changes none of a suite's files can skip it instead (see [Reusing an earlier passing result](#reusing-an-earlier-passing-result)).
Exclude the queue with `!startsWith(github.head_ref, 'trunk-merge/')`, or with `draft != true` since those PRs open as drafts — not with `draft == true`.

Still add `ready_for_review` to the `pull_request` types — a `no-ci` draft skips the workflow outright, and that event is what gives it a run — and make aggregator "... Tests Pass" jobs treat `skipped` as success so drafts still report.

What draft state _does_ decide is the fallback when a selection cannot be trusted (config change, oversized diff, selector crash):

- **draft → skip the suite.** Its own ready run selects again, so nothing is lost.
- **ready → full matrix.** No later run on that PR would cover it, and a narrowed run the selector can't vouch for is false confidence.

The real test is not draft-vs-ready, it is whether a later run on this PR exists to defer to.
So **draft → skip is only valid when the workflow lists `ready_for_review` in its `pull_request` types and its "... Tests Pass" aggregator treats `skipped` as success.**
Otherwise the fallback is full on drafts too: `ci-e2e-playwright.yml` skips drafts entirely, so there is no draft run to fall back from.

`turbo-discover.js` (`draft ? 'skip' : 'full'`) and `ci-frontend.yml`'s `fall_back` are the two reference implementations of the draft/ready split; `ci-nodejs.yml` and `ci-e2e-playwright.yml` are the reference for always-full.
Foot-gun: if the job that selects tests is cancelled mid-flight, its `mode` output is empty — normalize empty-mode **on a draft** to `skip`, or the draft grabs the full matrix and serializes the ready run behind it.

### Never push to a merge queue branch

A step that commits to `github.event.pull_request.head.ref` also runs on the queue's PR, where that ref is Trunk's `trunk-merge/` branch.
A push there moves the head off the commit Trunk tests, cancels every in-flight run, and ends the attempt.
The commit stays on an ephemeral branch and never reaches the pull request, so the next attempt repeats it.
On a queue branch such a step must fail and say what to fix on the pull request. It must not commit, and it must not pass with the fix unapplied.
`Check and update OpenAPI types` in `ci-backend.yml` is the reference. The snapshot committers skip the queue through their bot-actor check.

### Forcing the full matrix on a draft

The `run-ci-backend` and `run-ci-frontend` labels force the full matrix, but a label alone starts nothing.
It takes effect on the next push, or when the PR is marked ready for review. An empty commit is enough:

```bash
git commit --allow-empty -m "chore(ci): run the full matrix" && git push
```

The empty commit works because both labels are in `reuse-blocking-labels`.
Without a blocking label, an empty commit changes no file, so a workflow that reuses results skips its suite and keeps the previous verdict.
To make every suite that reuses results run again, add the `ci-no-reuse` label and push, or re-run the workflow: a re-run never reuses.

`run-ci-backend` and `run-ci-frontend` each buy one full run, not one per push.
Frontend CI removes `run-ci-frontend` in `changes` when the `jest` matrix runs, and Backend CI removes `run-ci-backend` in `remove-full-run-label` right after `changes`.
That run still runs the full matrix, because jobs read labels from the event payload, and a re-run never removes a label.
Add the label again for another full run.
A `labeled` event is not a usable one-shot signal here, for the reasons below.

Do not add `labeled`/`unlabeled` back to a merge gate's `on.pull_request.types` to avoid that push.
GitHub cannot filter a label trigger by name, so every unrelated label re-runs the full matrices against a commit CI has already covered.
Guarding it inside the workflow is worse: skipping the gate job cascades to the `if: !cancelled()` aggregator, which counts a skipped dependency as success and posts a green required check with no tests behind it.

### A selector needs telemetry, or nobody knows whether it bites

A narrowing that falls back on most runs looks identical in the YAML to one that works.
The Playwright selector was eligible on 2,783 runs over two weeks and narrowed on 167 of them; the rest fell back, most often on one glob.
That is unreadable without an event, so every selector emits one to the DevEx project (347861): `posthog-ci-test-selection`, `posthog-ci-e2e-spec-selection`, `posthog-ci-jest-selection`, `posthog-ci-nodejs-selection`.

Copy the shape from `capture-jest-selection` in `ci-frontend.yml`:

- Emit **on full runs too**, tagged so they are distinguishable. They are the baseline a narrowed run is measured against.
- Give the fallback a **closed category** plus an unbounded **detail**. The category is what you group by; the detail is what tells you which glob to attack.
- Emit the counts from **every** branch of the selector, including the ones that narrow to nothing.
- `continue-on-error`, `github.run_attempt == '1'`, and the same-repo `if:` — telemetry never reds CI, never double-counts a re-run, and forks have no secret.
- Do not duplicate timings. `posthog-ci-running-time-job` already carries each job's duration; join it on `run_id`.

What this still does not answer is whether a narrowed run would have **caught** what broke.
Only backend scores that, in `tools/test_selection_verdict.py`, which reads the run's JUnit and reports recall.
The cheap oracle for the rest is the queue: the `trunk-merge/**` run tests the same code with the full suite, so a failure there whose file was reachable from the diff and was not selected is a miss, at no extra compute.

### A repository-wide check can scan only what the diff changes

A job that scans every file in the repository pays for the whole tree on every pull request, so its cost grows with the repository while its findings can only come from the files the diff changes.
Narrow it whenever the tool's verdict is per file: no markdownlint rule reads two files, so on a given commit a file the diff left alone cannot change a result.
`frontend-format`'s `Lint markdown files` scanned all 2018 markdown files in about 80s for that reason; a pull request now lints only the markdown it changes, about 1s, while master's push run and the merge queue keep the full scan, which is where drift no single diff shows up in stays covered.
Keep the full scan for a diff that moves the tool's configuration or its ignore rules: those change the verdict for files the diff does not touch.
The step logs which mode it took and how many files, so a fallback that bites is readable from the job log; a selector with no such line needs an event, see below.

### Reusing an earlier passing result

Without reuse, every push to a PR re-runs each suite whose filter matches anything in the whole PR, even when the push touched none of its files.
The vendored paths-filter can instead report its filters as unchanged when the files they match are identical to those of the last head where the suite really ran and passed.
The gated jobs skip and the gate passes through its "nothing to test" path.
The [paths-filter README](../../../.github/actions/paths-filter/README.md#reusing-an-earlier-passing-result-opt-in) owns the inputs, outputs, and the conditions under which it never reuses.
`ci-frontend.yml`, `ci-storybook.yml`, `ci-rust.yml`, `ci-nodejs.yml`, `ci-e2e-playwright.yml`, `ci-mcp.yml`, `ci-python.yml` and `.depot/workflows/ci-backend.yml` use it, all behind the `DISABLE_CI_REUSE` variable.
Depot CI reads variables from its own store, so the switch has to be set there as well as on GitHub to stop backend reuse.

Adopt it only where two things already hold: the gate treats `skipped` as success, and the merge queue runs the full suite.
Reuse compares the PR's own changed files, not the base, so every reused result keeps the master side of the run it reuses, up to 24 hours old. The queue run never reuses, and it is what catches a break from master.

The judgment calls when you adopt or change it:

- **Scope only the filters that can clear.**
  All filters in `reuse-filters` are compared as one set and cleared together, so one broad filter (`'**'`) in scope means reuse never fires.
  Leave such filters out; they keep answering from the real file list. `ci-frontend.yml` is the reference: it scopes four filters and leaves `all_files` out.
- **The scoped filters must match every file the suite reads.**
  Reuse compares only those files, so a file the suite reads outside them can change without stopping a reuse.
  That covers the local actions its gated jobs run, and any file a selector reads from the diff.
  When the trigger filter is narrower on purpose, add a scoped filter that no job reads, as `specSelection` does in `ci-e2e-playwright.yml`.
- **`reuse-checks` names every check whose failure must stop a reuse.**
  That is the required gate, plus any job the scoped filters gate that is not in the gate's `needs`.
  `ci-rust.yml` names `PersonHog e2e gate`, and backend names the `product.yaml` owners job.
  A job that is missing from both shows as skipped after a reuse, even when it failed on the previous head.
- **A check name that embeds a runner label is brittle.**
  Renaming the job or its runner silently stops reuse, and the only sign is a rise in `no-proven-run` in the `posthog-ci-reuse-decision` events.
  When you rename a job, update `reuse-checks` in the same change.
- **`reuse-proof-checks` names a job that runs only when the suite really runs.**
  A gate also passes when its suite was skipped: a reused result, Playwright's debounce, the Storybook bot's baseline push, a `no-ci` label.
  The action searches the branch's earlier heads for the newest one with the same inputs where a proof check concluded `success`, so a green skip is never the result it reuses.
  That head need not be the previous one: a revert, a rebase or a force-push can reuse a run from before it.
  Pick a job gated by the scoped filters and by nothing else, such as a build or a selection job, not one that also runs on unrelated changes.
- **Keep filters out of scope when a job they gate must post on every head.**
  Backend leaves its migration filters out, so `check-migrations` still runs on a migration PR and posts the `Migration risk` check that stamphog waits for.
  The job also starts on `migrations_any`: a ClickHouse or async migration matches only `backend` among the filters that start it, and `backend` is cleared by a reuse.
- **Bind the checks to the App that posts them with `reuse-check-apps`.**
  It defaults to `github-actions`. Backend lists the three Depot apps, because Depot posts one check name from more than one of them.
- **Labels that force a fuller run go in `reuse-blocking-labels`** (`run-ci-backend`, `run-ci-frontend`, `test-new-events-schema`), plus `ci-no-reuse` in every workflow.
- **Anything that acts on a filter being `false` must also check `reused`.**
  After a reuse, `false` means "unchanged since a green run", not "nothing here".
  Backend's coverage cleanup is the example: it clears stale coverage only when `needs.changes.outputs.reused != 'true'`.
- **Without `ready_for_review` in the trigger types, the first push after a draft is marked ready always runs.**
  The action refuses a previous run that started before the PR was ready, and `ci-rust.yml` has a bare `pull_request:` trigger.
- **Declaring outputs in the action's `action.yml` changes the object type** that the ignore pattern in `.github/actionlint.yaml` anchors on.
  Update both patterns in the same change, or actionlint fails on every per-filter output.

Before you widen reuse, read the measured alternatives in [things already tried](../../../docs/internal/ci-things-already-tried.md#treat-comment-only-or-formatting-only-edits-as-unchanged-for-reuse).

## The hourly master lane

The merge queue's `trunk-merge/**` run tests every commit before it lands, so re-running a heavy suite on the master push tests a commit that CI already covered.
Those suites skip `push` and take their master coverage — and their Trunk flaky-test baseline — from an hourly `schedule:` instead.

Crons are offset so the runs do not all fire at once, and the offsets live here rather than in the workflows:

| Workflow                            | Minute |
| ----------------------------------- | ------ |
| `ci-frontend.yml`                   | 7      |
| `ci-nodejs.yml`                     | 13     |
| `.depot/workflows/ci-backend.yml`   | 23     |
| `ci-dagster.yml`                    | 33     |
| `ci-python.yml`                     | 43     |
| `ci-mcp.yml`                        | 53     |
| `ci-rust.yml`                       | 3      |
| `ci-backend-update-test-timing.yml` | 17     |
| `ci-storybook.yml`                  | 27     |

Adding a seventh: pick an unused minute, add the row, and keep the gap at ten minutes.

`ci-backend-update-test-timing.yml` sits in the table too.
It is one small job that merges the artifacts of the hourly runs, not a suite, so it does not need the ten-minute gap.
`ci-storybook.yml` fires once a day, at 02:27 UTC, for its webkit and firefox shards, so it does not need the gap either.

**Give the cron its own concurrency group.**
`cancel-in-progress` is false outside pull requests, but GitHub still keeps at most one _pending_ run per group, so a newer run replaces an older pending one.
An hourly run that shares the ref group with master pushes therefore holds the group for its whole duration while pushes queue behind it, and each new push discards the previous pending one along with whatever per-commit checks it carried.

```yaml
group: ${{ github.workflow }}-${{ github.event_name == 'schedule' && 'scheduled' || github.head_ref || github.ref }}
```

That keeps hourly runs queueing behind each other rather than stacking, and leaves push behavior untouched.
Prefer the `'scheduled'` key when the push lane still runs real per-commit work, because a per-SHA push arm also gives up the deduplication that collapses a burst of master pushes into one run.

**The paths filter must be skipped on `schedule`, and every output it feeds must default to `true`.**
On a cron the action has nothing to diff against: it gets no `base` input, so base resolves to the default branch and equals head, and `before` is set only on push events.
It falls back to the last commit alone, so one docs-only commit narrows the hourly run to nothing and reports green having tested almost nothing — a silent failure, not a red one.
Guard the step with `if: github.event_name != 'push' && github.event_name != 'schedule'`, and give each consumed output a `|| 'true'` default.

Any _step_ that reads a filter output needs the same `schedule` arm.
`ci-dagster.yml`'s `build-matrix` is the cautionary case: without it the matrix is `[]` and the hourly run passes having run no tests.

A lane that stops producing runs is invisible to the master-red alerter: it reads run completions, so a dropped cron reads as unreadable and drops out of evaluation rather than paging.
Add every converted workflow to `SCHEDULED_GATING_WORKFLOWS` in `ci-alerts-devex.yml` in the same change, or its failures stop paging altogether.

Backend CI runs on Depot CI from `.depot/workflows/ci-backend.yml` for same-repository pull requests, master pushes, manual runs, and the hourly schedule.
Its full scheduled matrix runs only on the `23 */3 * * *` cron.
The other cron sets `CORE_ONLY_RUN`, which keeps the default-variant Core shards and drops products, Temporal, compat, persons-on-events off, and the events_json rows.
A schedule that matches neither cron string runs the full matrix.
Depot stores those runs and their original artifacts; GitHub receives check results.
Use `.github/scripts/depot_backend_runs.py` to read the Depot runs and artifacts.
The consumers are:

- The alerter lists Backend CI in `DEPOT_WORKFLOWS` and reads master push and scheduled runs from the files that script writes. `SCHEDULED_FULL_MATRIX_WORKFLOWS` splits the scheduled runs into a Core-only lane and a full-matrix lane, so a green Core-only run cannot reset a red full-matrix streak.
- `ci-backend-update-test-timing.yml` downloads timing artifacts from Depot, from full-matrix runs only (`--matrix full`).
- `ci-backend-schema-mirror.yml` copies the newest master schema dump into a GitHub artifact and GitHub Actions cache every ten minutes so GitHub-hosted jobs and fork pull requests can read it.
- The master run trace reporter reads master push and scheduled runs from Depot. Depot's public API exposes workflow and job timestamps, but no step or job-queue timestamps, so those traces stop at jobs.

## Backwards-compat with unrebased PRs

A workflow edit hits every open PR the instant it merges (it runs against PR-merged-with-master), but companion changes — a new dependency, file, or config — only reach a branch when it rebases.
If the workflow starts _requiring_ something unrebased branches lack, every in-flight PR fails before its tests run.
Make new behavior degrade gracefully when the prerequisite is absent, or gate it.
Roll out a new blocking lint the same way: ship `continue-on-error`, clear the inbox, promote to blocking.
A new or tightened baseline ratchet in `posthog/test/repo_invariants/` meets queued PRs that passed CI before it existed, so report its mismatch through `enforce_baseline` in `ratchet.py` with a `blocking_from` date a few days out: new violations only warn until then.
Before that date, fix or add to the baseline every violation that landed during the grace period, or master goes red on it.

## New-workflow checklist

- [ ] Triggers scoped: trigger `paths:` where the whole workflow is skippable; a required check must still fire on every PR (never paths-gate it into never dispatching).
- [ ] Canonical `concurrency:` block (per-SHA push arm if it publishes on push).
- [ ] `timeout-minutes` on every job (except reusable-caller jobs).
- [ ] Checkout names only the paths the job reads (`sparse-checkout` + cone mode off), or is shallow; bounded `1000 + blob:none` only for base diffing.
- [ ] Third-party actions SHA-pinned, or the already-onboarded workflow's lockfile regenerated and verified.
- [ ] Node from `.nvmrc`; `setup-uv` version pinned; runner labels name an OS version (`ubuntu-24.04`, never `ubuntu-latest`).
- [ ] External fetches retry (`--retry-all-errors`), except where a repeat has a side effect.
- [ ] Any host a Depot job did not contact before is flagged to the developer and devex ([egress allow list](references/egress-allow-list.md)).
- [ ] High-volume API calls on a dedicated App token with `|| github.token` fork fallback.
- [ ] Fork PRs handled: secret-needing steps guarded with the same-repo `if:`; no secret-injecting build runs on forks.
- [ ] No step pushes to a `trunk-merge/` branch: a step that commits to the PR head fails there instead.
- [ ] Caching through the shared composites; writes gated to master.
- [ ] Any job running `manage.py migrate` restores the master schema dump first, with the migrate as top-up (see Caching).
- [ ] Prod image push / deploy dispatch gated per `/gating-production-deploys`.
- [ ] `bin/hogli lint:workflows` and `actionlint` pass locally.
