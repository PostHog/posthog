---
name: shipping-api-changes-to-sdks
description: Takes a finished PostHog feature that SDKs should expose, such as a new API endpoint, a new option on an existing call, or a new capability, and brings it to the docs, the sdk-specs contract, and a merged PR in every SDK it applies to. Use after the backend work is merged, when asked to document a feature and add it "to the SDKs" or "to sdk-specs".
---

# Shipping a feature to the SDKs

Start here once the backend work is merged. What is left is often a dozen PRs across several repositories: the spec, one per SDK, and the docs. This skill sets their order and the checks that keep a reviewer from finding the gaps late.

Work the steps in order. Start a step only when the one before it is merged or, where a step says so, open as a draft that names it.

## 1. Read what shipped

The SDK contract follows the feature as it shipped, so read it from the merged backend PRs and the code, not from memory or the original plan.

- List what an SDK must expose: each new endpoint or operation, and each new field or option with its name, shape, default and limits.
- List each error the server returns and its code. An SDK passes those codes through; it does not repeat the server's rules.
- Note how the feature is turned on: for everyone at deploy, behind a feature flag, or behind a per-team setting. An SDK can ship before it is on, but its docs and release notes must not promise it to users who can't use it yet. While it is off, the server refuses the new fields (for example with `field_not_accepted`), so a live SDK run waits until it is on.

Done when you can list everything an SDK must expose, its errors, and how it is turned on.

## 2. sdk-specs

[PostHog/sdk-specs](https://github.com/PostHog/sdk-specs) holds the contract every SDK implements. Follow its AGENTS.md and its OpenSpec skills (`openspec-propose`, `openspec-apply-change`, `openspec-archive-change`, `writing-acceptance-tests`).

1. Find the capability spec under `openspec/specs/<capability>/spec.md`, and read its Applicability section for which SDKs it covers, such as server SDKs only. A feature with no capability yet gets a new one; the README table lists them all.
2. List the open PRs for that capability with `gh pr list --repo PostHog/sdk-specs --search "<capability>"`. When your feature builds on a part that an open PR specifies, stack on that PR instead of copying it, and say so in your PR body.
3. Propose, apply and archive the change in one PR. Add a scenario to `acceptance/public/<capability>.feature` for each new behavior.
4. Have the SDK check only what it must to build a valid request, such as a field's type, and leave values and limits to the server. A later server-side change then needs no SDK release.
5. Run `npx -y @fission-ai/openspec validate --all --no-interactive` and read its totals.
6. Ask for review when you open the PR, not at the end. `@PostHog/team-client-libraries` owns every file; post the ask in #approvals-client-libraries.

Done when the spec PR is open and ready for review, and its validation passes.

## 3. SDK PRs

`compliance/<sdk>.md` in sdk-specs names each SDK's repository and the package that holds the capability. Open one PR per SDK the spec applies to. Some SDKs share a repository, such as posthog-node in the posthog-js monorepo.

Run the SDKs as parallel lanes, one agent per SDK, each in its own clone or worktree branched from the SDK's default branch. Give each lane:

- the spec PR as the contract, with the requirement names and acceptance scenarios to satisfy;
- the backend PRs for context;
- the instruction to read the SDK repository's AGENTS.md or CONTRIBUTING first and follow its changeset, test and lint rules;
- the instruction to mirror the closest existing operation or option in that SDK, with no refactors;
- one test per behavior in the spec, written first, including each refusal the SDK makes before sending a request;
- full doc comments on each new option: what it does, its limits, the release that adds it, and each refusal code. Those comments are the SDK reference (see step 5);
- the instruction to commit the regenerated reference when the repository's CI checks it, such as posthog-js's "Check public API references";
- a changeset for the release that ships the feature;
- the instruction to open a draft PR that links the spec PR, and to report the PR URL, head SHA, the release version, and the test command with its result.

Keep the feature PR apart from a docs-only PR in the same SDK: reviewers approve a docs change and a behavior change differently.

Lanes share one GitHub API limit, so tell them not to poll `gh` in loops. A delegated lane can't watch its PR: the conductor watches each one and marks it ready once CI is green and every bot thread is answered.

Done when every SDK has a draft PR with green tests.

## 4. Merge and release

1. Merge the docs PR. Merge the spec PR once client libraries approve it. Merge a stacked spec PR into its base first, so the stack lands on `main` in one merge.
2. Mark each SDK PR ready once the spec is merged, and merge it through that repository's own process. StampHog doesn't approve SDK repositories, so a person from client libraries reviews each one. Post one message in #team-client-libraries that links every PR.
3. Merging releases the SDK when the PR carries a changeset. Note each released version for the docs step.
4. When the feature is behind a flag or setting that is still off, tell its owner the SDKs are out. Until it is on, a call that uses it gets the server's refusal.

Done when the spec and every SDK PR are merged and released.

## 5. Docs

Document the feature only once the SDKs that expose it are released, so the docs never name an option users can't install yet. Follow [PostHog/posthog.com](https://github.com/PostHog/posthog.com)'s AGENTS.md.

- **Generated SDK references** (Python, Node, Go, Rust): the doc comments from step 3 are the docs. Each repository commits them to `references/` on `main`, either in the PR or with its "Generate references" workflow, run by hand after merge. Strapi pulls `references/` from `main` at 10:00 and 22:00 UTC, and the next posthog.com build serves them at `/docs/libraries/<sdk>`. Check that the generator passes on `main` first: a broken one stops every update.
- **Hand-written SDK references** (Ruby, PHP, .NET, Elixir): these SDKs have no generator. Add the option to `contents/docs/libraries/<sdk>/index.mdx` in the same shape as a generated reference: a heading per method, its signature, then Parameters, Returns, Raises and Examples tables.
- **Product docs:** show each option once, on the feature's shared page, with a value a caller would set, its limits and its refusal codes. Add the release that ships it to the SDK version table. Keep per-SDK install pages short, and link to the references for every option.

Done when the docs PR is merged and every SDK reference shows the option.
