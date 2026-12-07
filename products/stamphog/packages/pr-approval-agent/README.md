# PR approval agent

A Python package that reviews one pull request and returns a verdict.
It runs deterministic safety gates over the changed files, classifies the PR into a tier, then lets an LLM reviewer look for showstoppers.

The package reads its policy from the `.stamphog/` directory of the checked-out tree it runs in.
It writes nothing to GitHub.
The verdict is the output, and the caller decides what to do with it.

Two entrypoints:

- `review_pr.py` fetches the PR itself with the `gh` CLI and reviews it from the current checkout.
- `review_local.py` reviews from a pre-fetched context JSON, with a checkout that is already at the PR head (`head_checkout=True`).

The stamphog product in [`products/stamphog/`](../../../stamphog/) runs `review_local.py` in a sandbox.

## Verdicts

| Verdict  | Meaning                                                                                                     |
| -------- | ----------------------------------------------------------------------------------------------------------- |
| APPROVED | The gates passed and the reviewer found no showstoppers                                                     |
| REFUSED  | A gate denied the PR (deny-list, size, bot author, pending CI check) or the reviewer found a concrete issue |
| ESCALATE | Only a human can rule out a showstopper                                                                     |
| WAIT     | No verdict yet: a reviewer bot or a CI check is pending                                                     |
| ERROR    | The run could not produce a verdict                                                                         |

These are the values of `Pipeline.final_verdict`, which both entrypoints return.
The nested LLM reviewer does not choose a verdict.
It reports facts in a fixed schema: the risky territory the diff enters, the reviews on the current head, whether the author is on the owning team or has STRONG familiarity, the unresolved substantive concerns, and any other refusal ground the policy names.
`verdict_rule.py` derives `APPROVE`, `REFUSE` or `ESCALATE` from those facts, and the pipeline maps that onto the names above:

- any refusal ground or unresolved concern: `REFUSE`
- risky territory with no current-head review, no owning-team author and no STRONG familiarity that covers the change: `ESCALATE`
- everything else: `APPROVE`

STRONG familiarity covers the change only when the PR modifies at least `FAMILIARITY_MIN_MODIFIED_LINES` existing lines (in `policy.py`) and its new lines (added lines minus the modified lines blame measured) do not outnumber them.
Blame measures the lines a PR modifies, so familiarity says nothing about code the PR only adds.

Asked for a verdict directly, the model sees the same facts but does not apply this rule reliably, so the rule lives in code.

`WAIT` means either that an allowlisted reviewer bot still had a review in flight (👀 reaction) after the polling budget, or that a check named in the policy's `attestations` had not reported yet.
Neither is a verdict on the PR, so the caller can retry unchanged.
`ERROR` means the run failed before it could judge the PR: the LLM backend was unreachable through credentials, credit or an outage, the reviewer hit a non-retryable analysis failure such as its turn limit, or `review_pr.py` could not create the worktree for a stacked PR.
It is never a judgment on the PR.

How a verdict reaches GitHub, and what happens to a trigger label, is the caller's concern.
For the hosted product see [`products/stamphog/README.md`](../../README.md#what-a-pr-author-sees).

## Local review

```bash
# run from the repository root
uv run products/stamphog/packages/pr-approval-agent/review_pr.py 46594

# dry run (gates only, no LLM calls)
uv run products/stamphog/packages/pr-approval-agent/review_pr.py 46594 --dry-run

# save full result as JSON
uv run products/stamphog/packages/pr-approval-agent/review_pr.py 46594 --output-json /tmp/review.json

# verbose (show agent tool calls)
uv run products/stamphog/packages/pr-approval-agent/review_pr.py 46594 -v
```

`review_pr.py` requires the `gh` CLI authenticated and `OPENAI_API_KEY` in your environment, or `AI_GATEWAY_URL` with `AI_GATEWAY_API_KEY`.
`ANTHROPIC_API_KEY` is only needed with `STAMPHOG_REVIEWER_ENGINE=claude`.
It uses PEP 723 inline metadata, so `uv run` handles dependencies automatically.

## How it works

```text
review requested
  │
  ▼
Prerequisites (hard gate)
  - Not draft, no merge conflicts
  - No outstanding "changes requested" reviews
  │
  ▼
Deny-list (hard gate)
  - Checks file paths against sensitive categories
  - Any match → gates DENY
  - PR-title keywords never deny on their own. They surface as scrutiny
    flags the LLM must verify against the diff (REFUSE if the change
    behaviorally touches the flagged domain, judge normally if incidental)
  │
  ▼
Size ceiling (hard gate)
  - >1200 substantive lines or >50 substantive files → too large for auto-review
    (limits derived from 60 days of size-gate denials and git history: the share
    of merged PRs that get a follow-up fix on the same files within 14 days rises
    gently up to ~1200 substantive lines and jumps past it, and people already
    stamp PRs this size in Slack within minutes)
  - A folder's AGENT_APPROVALS.md can raise either ceiling for its own files,
    within the `overrides` contract in policy.yml (see "Policy files" below)
  - The whole PR still has to fit the most generous ceiling in play, so
    per-scope budgets never sum. With no folder grant that roof is the global
    ceiling above, so the gate keeps measuring the PR size these limits were
    derived from
  - Docs (.md/.txt/.rst anywhere; artifact-extension files under docs/),
    snapshots (.snap/.ambr, __snapshots__/), images,
    lockfiles (`.lock`-extension files and known lockfile names such as
    `pnpm-lock.yaml`, `package-lock.json` and `go.sum`), tests (test dirs and
    .test/.spec/_test files), Storybook stories (`.stories.tsx` etc.; they still
    don't classify as tests), Django migrations (`migrations/NNNN_*.py`; the
    deny-list and attestations handle migration risk), generated/ artifacts
    (regenerated-artifact extensions only: .ts/.tsx/.js/.jsx/.json/.md/.snap/.pyi/.txt),
    `.gen.`/`.generated.` files, files a trusted root `.gitattributes` marks
    `linguist-generated` (see below), and Drizzle Kit schema snapshots
    (`migrations/meta/NNNN_snapshot.json`; the migrator reads only the SQL and
    `_journal.json`, which still count) don't count toward the ceiling, because they
    inflate diffs without adding review surface. All files still count toward tier
    classification and still appear in the diff the LLM reads.
  - Only the repository's root `.gitattributes` counts, never a nested one. A PR
    cannot mark its own files: both runtimes read the default branch's copy. The
    server places it in a hosted checkout over the PR head's copy, and a CLI run
    reads `origin/<default branch>`, never the merge base, which for a stacked PR can
    be an unmerged layer its author controls. git evaluates the text in a scratch repository. A
    CLI run that cannot read it exempts nothing; a hosted run that cannot evaluate
    it fails, which takes the safe path (full review, no approval, or escalation).
  - A hosted review also deletes every nested `.gitattributes` in the checkout, so
    a PR's `-diff` mark cannot make git count a text file as binary with no lines.
    A CLI run diffs in the PR head checkout and keeps that limit: git reads the
    head's `.gitattributes` for the diff. git 2.42's `--attr-source` would close
    it, but the hosted worker ships git 2.39.
  │
  ▼
Tier classification
  - T0-deterministic: docs/tests/config only
  - T1-agent: eligible for review (sub-classified by risk)
  - T2-never: caught by deny-list
  │
  ▼
Wait for in-flight bot reviews (skipped when gates already denied)
  - Reviewer bots (greptile, hex-security, codex) put 👀 on the PR while
    reviewing and swap it for a verdict reaction minutes later; the review is
    triggered at the same moment, so an 👀 at fetch time is a race, not a
    lasting state
  - Polls until allowlisted-bot 👀 reactions clear (up to 5 min); if one
    remains, the verdict is WAIT
  - Bot 👀 older than ~45 min is a crashed reviewer, not an in-flight one:
    ignored, so a wedged bot can't stall every review (reactions never
    expire and humans can't remove another app's reaction)
  - Human 👀 reactions are not waited on; the LLM refuses over them instead
  - If the wait refetched the PR, classification and gates re-run on the
    fresh data before the LLM sees it
  - Hosted runs also get external reviewers' status for the head from the
    server (`review_evidence` in the context, for example PostHog Review). Any
    pending review is WAIT; each completed one against the current merge base
    counts as a current-head review only when it skipped no changed file. Each
    gets its own line in the assurance summary and the verdict, which says why
    a review with skipped files does not count
  │
  ▼
LLM Review
  - GPT-6.1 Sol at low effort in an OpenAI Responses tool loop (openai_reviewer.py), with
    read_file/grep/glob tools confined to the checkout
  - STAMPHOG_REVIEWER_ENGINE=claude on the worker switches to the Claude Agent SDK reviewer
    (Opus 5.5 low, Read/Grep/Glob) as a rollback without a deploy
  - Reports facts, not a verdict; verdict_rule.py derives the verdict (see Verdicts)
  - Explores the repo via git diff, reads source files if needed
  - Looks for showstoppers: production breakage, security, missed deps
  - Receives the PR description (untrusted) and verifies the diff matches the
    author's stated intent. Undisclosed sensitive behavior gets extra scrutiny
  - Reads the discussion-comment timeline (untrusted, newest first, capped)
    alongside inline comments; an un-withdrawn maintainer hold blocks approval
  - Gets a trusted one-line `Assurance:` digest (current-head approvals,
    unresolved inline comments, discussion count) so review state is at a glance
  - Reads other reviewers' signals as context (not a gate): top-level review
    states (annotated current-head vs older-commit), inline comments (tagged
    resolved/outdated), and reactions (👍/👎/👀) on the PR and comments,
    filtered to org members and an allowlist of reviewer bots (installed
    apps like inkeep react for non-review reasons), never the PR author
  - An 👀 reaction signals an in-flight review, so the LLM refuses rather than
    approving over someone who is mid-review (bot 👀 races are waited out
    before the LLM runs; see above)
  - Stamphog's own prior reviews and its own inline comments are excluded from
    the prompt, because they describe an earlier snapshot of the PR and are never
    independent review signal. Quoted stamphog verdicts in other reviewers'
    comments are treated as history, not tampering
  - For changes entering risky territory (migrations, billing, auth, and
    similar; the full list lives in the review guidance file), expects
    independent assurance over the risky part on the current head: a
    substantive reviewer pass, or an owning-team / STRONG-familiarity author;
    escalates otherwise. Outside risky territory no independent review is
    required, regardless of size tier. We move fast and fix forward, and the
    LLM's own reading suffices for contained, reversible changes
  - Gates are authoritative: the LLM can tighten but never loosen
  │
  ▼
Final verdict returned to the caller
```

## Policy files

The engine reads four files from the checked-out tree.
The repo root is resolved from the package's own location, never from the working directory, so the policy always comes from the same tree the engine reviews.

### `policy.yml`

The machine policy is the engine's shipped [`defaults/policy.yml`](defaults/policy.yml) with the repository's optional `.stamphog/policy.yml` merged onto it (`merge_policy` in `policy.py`).
Mappings merge key by key, a list the repository declares replaces the default's list, and an `extend_<name>` key appends to the inherited `<name>` list.
A strict loader validates the merged document: a malformed or incomplete result hard-fails at load rather than reviewing under a half-loaded policy.

Top-level sections:

| Section           | What it declares                                                          |
| ----------------- | ------------------------------------------------------------------------- |
| `version`         | The policy schema version                                                 |
| `deny`            | The T2 categories and the title/path patterns that match them             |
| `deny_exceptions` | Optional per-pattern or category path exceptions without replacing `deny` |
| `allow`           | The path patterns and extensions that make a PR eligible for T0           |
| `size_gate`       | The global `max_lines` and `max_files` ceilings                           |
| `tiers`           | The T1 sub-class thresholds                                               |
| `overrides`       | The keys a folder file may override, and each key's ceiling               |
| `familiarity`     | The author-familiarity bands, a judgment input and never a gate           |
| `ownership`       | The ownership sources that feed the reviewer's advisory team context      |
| `attestations`    | Optional CI checks that may lift deny categories for the files they prove |
| `bot_authors`     | Optional bots whose PRs the hosted server may admit, by login and id      |

A rule may carry a `rationale`.
It records why the rule became what it is, which false positives drove an exclusion and when.
Treat it as historical justification like a commit message, not as a claim about the present.

The `deny` section must keep a `stamphog_policy` category matching the policy files and the engine itself.
The loader hard-fails when the category or one of its required path patterns is missing, and when a repository's file drops a pattern the shipped default declares for it.
It checks the pattern sources only, so every edit to a policy file stays a human-reviewed change.

The loader rejects unknown top-level keys.
The two exceptions are `digest` and `dismiss`, which a hosting server may declare and parse itself; the engine allows them and never reads them.

`deny_exceptions` maps existing category names to non-empty lists of rules.
Each rule requires `path_prefixes`, a non-empty list of literal repository-relative directory prefixes ending in `/`.
Absolute paths, traversal, wildcards, regular expressions, and noncanonical prefixes fail validation.
Optional `extensions` restricts the rule to a non-empty list of literal dot-prefixed file suffixes.
Optional `keyword` restricts the exception to an existing literal pattern in `match.any` or `match.paths`; title-only patterns and arbitrary regular expressions are not accepted.
Without `keyword`, the rule exempts every path pattern in that category within the selected paths.
Rules combine their selectors with AND, and the rules within a category combine with OR.
Prefix and extension comparisons ignore case.
An absent or empty `deny_exceptions` mapping leaves matching unchanged.

The matcher skips only matching patterns on matching files.
Other keywords in the same category, other categories, and non-exempt files in a mixed PR still deny.
Rename checks keep both real paths, so an exempt destination does not waive a protected source.
Title scrutiny remains unchanged.
When these exceptions lift a denial, classification requires `T1-agent` rather than the allow-list or test-only `T0` route.
All remaining gates and the reviewer still apply.
The loader rejects unknown rule fields and categories, malformed selectors, and every exception to `stamphog_policy`.
A repository file containing only this section keeps the inherited `deny` rules, including future additions.
A deny exception without `keyword` also suppresses the category's title scrutiny flag when it covers every changed file, so a connector fix that says "stripe" in its title is not flagged.
See the [repository configuration example](../../README.md#deny-exceptions).

### `review-guidance.md`

The trusted review-norms prose, injected into the reviewer's system prompt: the repository's `.stamphog/review-guidance.md` when present, which replaces the shipped [`defaults/review-guidance.md`](defaults/review-guidance.md) as a whole, else that default.
Ordinary markdown.
Editing it changes the reviewer's behavior directly, so update it deliberately.

### `steering.md`

Optional, and there is no default.
When present, it is appended to the review guidance under a "Repository-specific steering" section, so a repository can add its own advisory norms without replacing the whole guidance file.
An absent file leaves the prompt unchanged.

### `AGENT_APPROVALS.md`

A folder anywhere in the tree may carry an `AGENT_APPROVALS.md` with a `stamphog:` frontmatter block plus advisory prose.

Resolution:

- Every `AGENT_APPROVALS.md` at or above a changed file governs it.
  Guidance accumulates outermost first, and a child file adds to its ancestors rather than replacing them.
- For a delegated key, the nearest file on the chain with a valid grant wins for its files, within the contract ceiling.
  Each key resolves on its own.
  A folder that grants only one key leaves its files to the nearest ancestor grant of the other key, or to the global pool when no ancestor grants it.
  Files whose chain grants nothing belong to the global pool.
- The frontmatter is a positive allow-list.
  Only keys named in the `overrides` contract in `policy.yml` are read, within their ceilings.
  Anything else invalidates the whole file, frontmatter and prose: an unknown key, an out-of-bounds value, or unparseable frontmatter.
  An invalid file contributes nothing itself, but it does not cancel its ancestors.
  Files under it still ride an ancestor's grant, or fall to the global pool if the chain grants nothing.
  Treating invalid as absent grants no extra power, because an author who can write an invalid file could equally delete it.
- The prose is untrusted advisory guidance.
  It is sanitized, length-capped, and injected inside the reviewer prompt's untrusted region.
  It can never override the deny rules or the refusal criteria.

#### Mixed PRs get mixed leniency

Each scope's files are counted against that scope's own ceiling.
A grant covers exactly the files that resolve to it, which is the nearest valid grant of that key on their chain, and nothing else.

Example: with a folder ceiling of 75 files and a global ceiling of 50, a PR changing 60 files under that folder plus 49 files elsewhere passes, because each budget fits.
Add a 51st global file and the PR is denied for the global budget, however much headroom the folder still has.

Files whose chain grants nothing count against the global budget, so splitting files across pseudo-scopes can never inflate the allowance.
That covers a missing folder file, a prose-only file, and a file with only invalid grants.
Lines follow the same rule: a scope's substantive lines count against that scope's own line ceiling, and the global pool's lines against the global line ceiling.
The two ceilings are budgeted separately.
A folder that raises only the line ceiling still counts its files against the one global file budget, which keeps a one-key grant from opening a second budget for the key it never asked for.

#### The roof bounds the whole PR

Per-scope budgets alone would let a PR's total grow with the number of scopes it touches.
A folder granting 1500 lines next to a 1200-line global pool would allow 2700, and every further granting folder would add its own budget on top.
So each ceiling also carries a roof over the whole PR: the most generous ceiling in play for that key.
A PR touching a folder that grants 1500 lines gets a 1500-line roof, whatever else it touches.

The roof needs no separate number in `policy.yml`.
Every grant is validated at or under the contract ceiling, and the global pool is always a scope, so the roof stays between the global default and the contract ceiling.
With no grant in play it equals the global default.

The roof takes no headroom away from a scope.
The per-scope budgets still hold, so the extra lines a folder's grant unlocks are only spendable inside that folder.

#### Delegation contract

The `overrides` section of `policy.yml` names the delegable keys and each key's ceiling.
Today the engine delegates `size_gate.max_files` and `size_gate.max_lines`.

A ceiling bounds two things: the largest value a folder may grant, and the highest a PR's roof can ever go for that key.
It is not the limit every PR gets.
A PR whose files reach no grant keeps the lower global roof.
The loader rejects a ceiling under its own global default, which would otherwise bound nothing.

`deny`, `allow`, `dismiss` and `tiers` are non-delegable by construction.
They are absent from the contract and cannot be granted from a folder file.

## Stacked PRs (Graphite / git stacks)

A stacked PR targets its parent branch, not the repo's default branch, and depends on code the parent introduces but hasn't merged yet.
`PRData.stacked` (`base_ref != default_branch`, so repos whose trunk is `main` work too) drives the handling; the reviewer prompt tells the agent it is looking at a stacked PR.

**Exploration sees the post-stack tree.**
The LLM reviewer's `Read`/`Grep`/`Glob` must run over a tree that already contains the parent PRs' code, so symbols from a not-yet-merged parent resolve and aren't flagged as broken imports.
The diff itself is still computed `base_sha...head_sha`, so the review is scoped to exactly this PR's changes.
How the head tree is materialized differs per entrypoint:

- `review_local.py` runs the pipeline with `head_checkout=True`, because the checkout is already at the PR head. No worktree is created.
- `review_pr.py` reviews from the current checkout, which is not the PR head, so it creates a detached **worktree at the PR head** for stacked PRs.
  If the worktree cannot be created, the verdict is `ERROR` rather than a review against the wrong source tree.
  Symbolic links the PR adds or repoints fail closed, so a PR path cannot resolve outside the worktree.

**The explored tree is PR-authored content.**
The Claude rollback reviewer runs the Agent SDK with `setting_sources=[]` (isolation mode) plus `strict_mcp_config`, so it does **not** load `.claude/settings.json` hooks (command execution), `CLAUDE.md` (injected instructions), or `.mcp.json` from the tree.
Those files are still readable as untrusted _content_ under the anti-injection notice, never as configuration.
The OpenAI reviewer discovers no SDK settings, hooks or MCP servers from the tree. Like the Claude reviewer, its prompt still reads the trusted `.stamphog/review-guidance.md` and optional `.stamphog/steering.md`.
Its tools search through git, which never follows a symbolic link, and refuse any path that resolves outside the checkout.
The diff scratch file is created with `mkstemp` under an unpredictable name, so a tracked symlink in the tree cannot redirect the write.

The base commit of a stacked PR is its parent branch tip, which the checkout does not necessarily carry.
`github.ensure_commits` fetches it for `review_pr.py`. The hosted server instead passes the merge base in the context, and `review_local.py` diffs `merge_base..head` against the shallow checkout.

## Tiers

### T0 - deterministic

Lowest risk. The LLM still reviews but with a lighter bar. The PR touches only safe paths: allow-listed extensions, allow-listed paths, or test files only.
The extension and path lists live under `allow:` in `policy.yml`.

### T1 - agent-reviewed

Sub-classified by risk to calibrate scrutiny, from `tiers:` in `policy.yml`:

| Sub-tier    | Lines       | Files | Breadth           |
| ----------- | ----------- | ----- | ----------------- |
| T1a-trivial | ≤20         | ≤3    | single-area       |
| T1b-small   | ≤100        | ≤5    | not cross-cutting |
| T1c-medium  | ≤300        | ≤15   | not cross-cutting |
| T1d-complex | >300 or >15 | -     | any               |

### T2 - never AI-approved

Deny-listed categories where even a small diff can have high blast radius.
The patterns for each category, and the `rationale` behind them, live under `deny:` in `policy.yml`.
The categories the shipped policy defines:

| Category            | What it covers                                       |
| ------------------- | ---------------------------------------------------- |
| **auth**            | Authentication and authorization surfaces            |
| **crypto_secrets**  | Cryptography, secrets, and key material              |
| **migrations**      | Database and schema migrations                       |
| **infra_cicd**      | Infrastructure, CI, and deployment artifacts         |
| **billing**         | Payments and billing                                 |
| **public_api**      | Public API contracts and schemas                     |
| **deps_toolchain**  | Dependency lockfiles and toolchain/build files       |
| **stamphog_policy** | Stamphog's own policy files, engine, and gate inputs |

Some words are absent on purpose, calibrated against deny-listed PRs over 120 days.
`subscription` means scheduled insight deliveries in the PostHog monorepo, not payments.
`routing` only ever matched app-level DRF routing, never infrastructure.
The bare word `deploy` matches deploy-timing docs and unrelated code, so narrow literals like `bin/deploy` and `deploy.sh` cover real deployment artifacts instead.

Dependency _manifests_ (package.json, pyproject.toml, tsconfig, Cargo.toml, go.mod) don't hard-deny either: without a lockfile change they can't pull in third-party code, because CI installs are frozen-lockfile.
Three guards cover the residual risk that manifest scripts or hooks execute in CI.
A deterministic scan of the manifest's diff hard-denies edits to known scripts, lifecycle and build keys (see `manifest_risk.py`, which fails closed if the diff can't be read).
Manifest PRs are kept out of the T0 fast path.
And the reviewer prompt must REFUSE on execution-bearing changes the scan can't name.

Manifest and lockfile pairing is per-ecosystem, from the `DEPENDENCY_ECOSYSTEMS` table in `gates.py`, which is the single source the deny patterns and helpers derive from.
So a Cargo.lock bump hard-denies on its own but doesn't silence the scripts guard on an unrelated package.json edit in the same PR.

A category's `match.edit_paths` patterns deny like `match.paths`, except for a file whose change only adds lines: a modified or new file with no deleted line.
A rename, a copy, a deletion, a type change or a binary file always matches.
A file that only `edit_paths` let through still gets an agent review, so it never rides the allow-list to a T0 approval.
That PR's ownership is read at the merge base, so a rule it adds cannot make its author an owner of the code it changes.
The deny-list gate message names the files that matched each category, so a refused author knows which change to look at.

Code that legitimately looks like a sensitive domain without touching one gets a `deny_exceptions` rule. The removed `exempt_path_prefixes` key fails the load with a pointer to it.

A deny category may also carry `exempt_author_teams`, a list of bare GitHub team slugs.
It makes the category owner-only: the category does not deny a PR whose author is on one of the teams, and denies everyone else's, so stamphog approves those paths only for the team that owns them.
The deny-list gate message names the teams, so a refused author knows who has to review.
Membership comes from GitHub, never from the PR.
The hosted server looks up every team the author is on, and a local run asks GitHub per team.
A failed lookup counts as no team, so the category denies.
Bot authors are never on a team.
The `stamphog_policy` category cannot carry the key, because a team that may approve policy edits could widen its own exemption.
Unlike CODEOWNERS, the category only stops stamphog: any human approval still counts on GitHub.

A deny category can be lifted by a CI check that the policy names under `attestations`.
Each entry pins a check name to the GitHub App that publishes it, the categories it may lift, the paths it may lift them for, and optionally companion `sibling_files`.
Instead of an App, an entry may name a default-branch `workflow`, its publishing `job` (the name Actions shows) and its `events` (`workflow_run` or `pull_request_target` only).
Any job can post or edit a check run under any name, so StampHog trusts such a result only when the publishing job signed it with a GitHub Actions OIDC token:

- Only the publishing job gets `permissions: id-token: write`, and no other job of the workflow has its name. The job that reads PR data concludes without permissions and stays security code, because the publisher signs whatever it hands over.
- The publishing job requests a token with the audience `stamphog-` plus the sha256 of `stamphog:v1\n<check>\n<conclusion>\n<marker JSON>` (`proof_audience` in the backend's `logic/workflow_proofs.py`), and posts the marker and `<!-- stamphog-oidc:v1 <token> -->` in the check run's summary.
- It signs every result it posts, including the fallback when the conclude job broke, and always uses the object marker that names the PR and head.
- A `workflow_run` publisher proves the PR itself and never trusts the triggering run's data, because a writer can edit that workflow on a branch.
- The StampHog App needs "Actions: read" to look up the publishing job. Without it the entry stays pending.

The token expires after five minutes and is checked later, so StampHog does not check its expiry; its audience binds it to one result.
A writer can still strip the token from a newer result and post an older signed result of the same PR, head and merge base again, which matters only for a publisher that can answer differently on the same inputs.
The check name and App identify the publisher, and the categories and paths are what the policy lets it lift.
An entry may also say what the publisher runs from, in one of two ways, never both.
`issuer` names a manifest the publisher owns, such as `tools/change-prover/issuer.yml`, whose single `paths` key lists the default-branch paths it runs from.
A path that ends in `/` is a directory, pinned by its git tree id, and any other path is a file, pinned by its blob id.
The manifest must cover itself, hold at most 32 unique plain paths, and stay under 16 KiB. A missing or invalid manifest makes the entry lift nothing.
The manifest path must match a `stamphog_policy` path pattern, or the policy fails to load, because the manifest decides what a proof pins.
`publisher_files` lists those paths in the policy itself instead.
The check embeds the files it vouches for in a `<!-- stamphog:v1 ... -->` marker in its summary.
The engine lifts only the listed files that are in the diff and match the entry's paths, by exact path, and only for the entry's categories.
Those files still count toward every other deny category.
A lifted file never rides the allow-list or the test-only route to a T0 approval, because an attestation lifts the deny, not the review.
The reviewer prompt lists each lifted category with its check and files in a trusted "Proven by CI" block, and the guidance tells the reviewer that a listed category is not risky territory for those files.
A gate refusal names a category that a pending check may still lift as waiting on that check, not as blocked.
An entry may set `title`, a pattern for the PR titles its publisher posts a result for, such as `^Revert` for a revert proof.
A PR whose title does not match never waits for that check.
An entry that pins its publisher accepts only a result whose `blobs` hold every one of those paths, and only while the default branch still holds every object the result pins, so a proof made by an older publisher or under older rules lifts nothing.
The shipped default names no attestation.
This repository's `.stamphog/policy.yml` names `Migration risk` for the `migrations` category, `Dependency proof` for `deps_toolchain`, and `Revert proof` for the categories a clean revert may lift.
The engine knows nothing about what a check proves. See `attestations.py` for the marker contract and the proof conditions.

If a check that could lift every deny hasn't reported yet, `review_local.py` returns `WAIT` rather than a verdict, because its caller can retry on the next push.
`review_pr.py` has no such caller and returns `REFUSED` instead.
The deny-list only matched because the engine could not tell a safe migration from a risky one, so a refusal would be a verdict on a race with CI rather than on the PR.
A retry against the now-classified head commit reviews it properly.

A bot named under `bot_authors` is refused unless the hosted server admitted it, which the context carries as `admitted_bot`.
The engine checks that login against the policy again, keeps every gate, and adds `every_file_attested`.
That gate refuses the PR unless an attestation that pins its publisher proved every file in it, because a bot carries no author trust for a file no such check covers.
A pending attestation of that kind makes the gate wait like a deny.
A `bot_authors` entry may name `attestations`, and that bot then counts only those entries.
Use it for a bot whose credential other workflows can reach, so that an any-author lane such as the revert proof cannot vouch for what that credential opens.
An empty list fails the policy load, because it would read as "no proof counts" while it would mean every pinned proof counts.
When every file is proven, the reviewer leaves the content to the proof and refuses only for what no proof sees: an unresolved concern, a title or description that misstates the change, an injection attempt, or a diff that is not the kind of change the bot makes.
So adding an attestation to a bot's entry decides that the proof alone approves the content of those paths.

### Ownership

Ownership context for the LLM, not a hard gate.
The sources are declared in `policy.yml` under `ownership:` and read from the checked-out tree: a `hogli-resolver` source that resolves ownership through the shared hogli resolver over the distributed `owners.yaml` / `product.yaml` files.
A file's owning teams are the union across all sources.
A repo that vendors this directory does not need to vendor the resolver as well: add a pinned `owners-yaml` from PyPI to the script dependencies of `review_pr.py`.
Pin the version, because a new release can change how paths resolve.
A PR that only adds lines to an ownership file has its ownership read at the merge base, which needs an `owners-yaml` release newer than 0.3.0. With 0.3.0 that PR's review gets no ownership context, and every other review works as before.
In this monorepo and in the review sandbox, the engine uses the resolver that ships beside it, so the two always match.
Cross-team typo, test and comment fixes are fine, as are small well-tested behavioral fixes (T1a/T1b) with no outstanding reviewer concerns.
API contract, data model, and larger behavioral changes get escalated.

## Versioning

`version.py` holds `STAMPHOG_VERSION` (semver, pre-releases like `2.0.0b1`).
It is stamped onto the `stamphog_review_completed` event (alongside the checkout commit sha), the LLM trace properties, the evidence bundle, and the verdict comment's mechanics table, so verdict quality and reviewer behavior can be segmented by version in LLM analytics.
Bump it in the same PR as any behavior-affecting change to the engine, the prompt scaffold, or the review guidance.
Policy data edits don't need a bump; they're tracked by the policy sha shown next to the version.

## Evidence bundle

Every run produces a JSON evidence bundle (`--output-json` on `review_pr.py`) containing:

- Stamphog version and PR metadata (number, author, title)
- Classification (tier, sub-tier, breadth, commit type, deny categories, ownership)
- Gate results (each gate's pass/fail status and message)
- Reviewer output (derived verdict, reasoning, risk, issues, change summary, and the raw `facts` the verdict came from)
- Final verdict

## Architecture

- `review_pr.py` - pipeline orchestrator (fetch → classify → gates → LLM), and the `gh`-fetching entrypoint
- `review_local.py` - the entrypoint that reviews from a pre-fetched context JSON
- `policy.py` - policy loader, resolver, and the untrusted-text sanitizer
- `gates.py` - deterministic classification and deny-list logic
- `github.py` - GitHub data fetching via `gh` CLI
- `reviewer.py` - the shared prompt and the Claude Agent SDK rollback reviewer (reports facts)
- `openai_reviewer.py` - the GPT-6.1 Sol reviewer: Responses tool loop and the read-only repo tools
- `verdict_rule.py` - the facts schema and the rule that derives the verdict from it

## Empirical basis

Tier thresholds and deny categories calibrated against 356 PRs that received quick human approval (stamp) in the PostHog repo over ~90 days:

- 126 tiny (1-10 lines), 102 small (11-50 lines) - most quick approvals are small
- 284/356 single-area - narrow scope dominates
- Top profiles: frontend-only (122), python-only (57), python+test (28), config-only (21), test-only (16)
- 184 `fix`, 101 `chore` - fixes and chores are the modal commit types
- Frontend-only cluster: median 9 lines/1 file, 0% has tests
- Python+test cluster: median 73 lines/2.5 files, 100% has tests
- Python-only cluster: median 13 lines/1 file, 3% has tests

Key insight: size alone is not a safe proxy.
Small PRs touching CI workflows, auth, or SAML should never be auto-approved regardless of size.
The deny-list exists precisely for this.
