# .stamphog

The PostHog monorepo's own stamphog configuration.

How the hosted product reads this directory: [`products/stamphog/README.md`](../products/stamphog/README.md#customize-the-review-for-your-repository).
What each file contains and how per-folder overrides resolve: [the engine's "Policy files" section](../products/stamphog/packages/pr-approval-agent/README.md#policy-files).

## What this repository configures

`policy.yml` declares only what differs from the shipped default, which the engine merges it onto:

- `infra_cicd` replaces its `paths` list. It also matches `.github/pr-deploy`, and of the workflows it keeps only the ones that the `master` branch ruleset requires `team-security` to review, so those stay denied for every author. Of the compose files it leaves out only the local-only ones that `dev_stack` matches, so the files a hobby deploy or an image build reads stay denied for every author.
- `ci_workflows` is an extra, owner-only category. It matches every file under `.github/workflows/` and `.depot/workflows/`, and its `exempt_author_teams` lets stamphog approve there only for authors on `team-devex`.
- `dev_stack` is an extra, owner-only category. It matches the compose files that only local runs start (`docker-compose.dev-full.yml`, `playwright` and `sandbox`), and its `exempt_author_teams` lets stamphog approve there only for authors on `team-devex`.
- `stamphog_policy` extends its paths with `packages/owners-yaml/`, because the resolver there is a gate input. It also matches the dependency, revert and timing manifest proof workflows, the `tools/change-prover/` package with the prover and the scanner, and the `setup-uv` action they run, because an edit to them changes what a proof checks.
- `ownership_files` is an extra, owner-only category. It matches every `product.yaml`, and every `owners.yaml` through `edit_paths`, so a PR that only adds lines to one, such as a new rule, is not denied. Its `exempt_author_teams` lets stamphog approve there only for authors on `team-devex`. It is not part of `stamphog_policy`, because that category exempts nobody. A PR that changes one of these files reads ownership at the merge base, so its own edit cannot make the author an owner.
- `devex_guardrails` is an extra, owner-only category. It matches the semgrep rules, ratchet baselines, invariant tests and lint code that guard the house patterns, and its `exempt_author_teams` lets stamphog approve there only for authors on `team-devex`, so an edit to a guard from any other team gets a human review.
- `request_boundaries` is an extra category. It matches the shared webhook verification and outbound request transport under `posthog/ingress/` and `posthog/egress/`, and it exempts nobody.
- `agent_steering` is an extra, owner-only category. It matches the root `AGENTS.md`, the five topic guides moved out of it (`.agents/agent-automation.md`, `architecture.md`, `ci.md`, `code-style.md` and `feature-usage-tracking.md`), the PR template, the `writing-pr-descriptions` skill, `.claude/settings.json`, `.claude/hooks/` and `.mcp.json`, and its `exempt_author_teams` lets stamphog approve there only for authors on `team-devex`.
- `workflows_delivery` is an extra, owner-only category. It matches the CDP, Workflows and Messaging API, models and plugin-server worker code, and its `exempt_author_teams` lets stamphog approve there only for authors on `team-workflows`.
- `mcp_core` is an extra, owner-only category. It matches the MCP `exec` tool, the server instructions, the core instruction templates and the guidance rules, and its `exempt_author_teams` lets stamphog approve there only for authors on `team-context-and-mcp`. It replaces a required CODEOWNERS review, which also blocked the team on its own changes.
- `deny_exceptions` lifts `auth` and `billing` for `products/warehouse_sources/backend/temporal/data_imports/sources/` and `products/warehouse_sources/sources/`, because connector code does OAuth and talks to the Stripe API without touching PostHog's auth system or its billing. It lifts `workflows_delivery` for the CDP and Messaging API test directories. It lifts the `k8s` pattern of `infra_cicd` for `.rs` files under `rust/`, because a Rust source file named after Kubernetes is not infra code. It lifts `auth` for the `.json` config files under `products/authorization/`, `migrations` for the Markdown under `.agents/skills/`, and the `certificate` pattern of `crypto_secrets` for the HTML templates under `posthog/templates/`, because those files match only on a folder or file name.
- `allow` extends its path patterns with `.github/CODEOWNERS`.
- `attestations` names the `Migration risk` check, pinned to the `tests-posthog` App, as the one that may lift `migrations` for the Django migration files it classified as Safe, their `max_migration.txt`, and an empty `__init__.py` next to them. It also names the `Dependency proof` check, pinned to the publish job of `.github/workflows/dependency-proof.yml`, which signs each result with its OIDC token, as the one that may lift `deps_toolchain` for the `package.json`, `pnpm-lock.yaml`, `pnpm-workspace.yaml`, `pyproject.toml`, `uv.lock` and `requirements*.txt` files it proved. Its `issuer` key points at `tools/change-prover/issuer.yml`, the prover's own list of the default-branch paths it runs from, so the policy holds only who the publisher is and what it may lift. It also names the `Revert proof` check, pinned the same way to the publish job of `.github/workflows/revert-proof.yml` and to the same manifest, as the one that may lift `public_api` for a PR titled `Revert` that cleanly reverts one recent merged PR. The entry's comment says why it lifts nothing else. It also names the `Timing manifest proof` check, pinned the same way to the publish job of `.github/workflows/timing-manifest-proof.yml` and to the same manifest, as the check that proves a Storybook timing refresh PR changes only `common/storybook/storybook-timings.json` in the shape the refresh workflow writes. It lifts nothing, because the manifest matches no deny category. It exists so the bot's PR passes `every_file_attested`.
- `bot_authors` names `renovate[bot]` and `tests-posthog[bot]`, the App that opens the Storybook timing manifest PRs. Each entry's `attestations` list limits which proofs count for that bot: Renovate counts only `Dependency proof`, and `tests-posthog[bot]` counts only `Timing manifest proof`, because workflows that run on pull requests can also mint its token. Stamphog approves a bot PR only when those proofs proved every file in it.

The repository uses the shipped default `review-guidance.md`.

`steering.md` tells the reviewer to refuse a diff that adds a suppression or an exemption for one of those guards.
A path rule cannot see these, because the marker sits in product code or in a busy file.
That covers the isolation exemptions inside the product `turbo.json` files, which stay off the deny list because most of their edits are routine input additions.

`ownership` comes from the shipped default, which declares one `hogli-resolver` source at the repo root, so stamphog reads the same merged view the reviewer auto-assigner builds.

`overrides` comes from the shipped default and grants folders a ceiling of 75 files and 1500 lines.
Two folders currently take it up: [`products/desktop/`](../products/desktop/AGENT_APPROVALS.md) and [`products/visual_review/`](../products/visual_review/AGENT_APPROVALS.md).

## Proposing a change

Open a PR that edits these files.
Stamphog can never auto-approve it: the `stamphog_policy` deny category matches `.stamphog/**`, any `AGENT_APPROVALS.md`, and the engine itself, so every change routes to a human reviewer.
The loader also hard-fails if that self-governance entry is missing or loses a shipped pattern, so it cannot be dropped silently.
