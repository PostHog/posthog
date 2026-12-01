---
name: shipping-api-changes-to-sdks
description: Takes a finished change to a PostHog API that the SDKs wrap, such as a new option on the email send API, and brings it to the docs, the sdk-specs contract, and a merged PR in every SDK. Use after the backend work is merged, when asked to document a feature and add it "to the SDKs" or "to sdk-specs".
---

# Shipping an API change to the SDKs

Start here once the backend change is merged. What is left is about a dozen PRs across several repositories: the docs, the spec, and one per SDK. This skill sets their order and the checks that keep a reviewer from finding the gaps late.

Work the steps in order. Start a step only when the one before it is merged or, where a step says so, open as a draft that names it.

## 1. Read what shipped

The SDK contract follows the API as it shipped, so read it from the merged backend PRs and the code, not from memory or the original plan.

- Note each new field's name, shape, limits, and the error code of each refusal. An SDK maps those codes; it does not repeat the server's rules.
- Note how the field is turned on: for everyone at deploy, behind a feature flag, or behind a per-team switch. An SDK can ship before the switch is on, but its docs and release notes must not promise the field to users who can't use it yet.
- Check the API's own docs and the generated API reference already describe the field. When they don't, the docs step adds it.

Done when you can list every new field with its shape, limits, errors, and how it is turned on.

## 2. Docs

Update the API's docs page in [PostHog/posthog.com](https://github.com/PostHog/posthog.com) under `contents/docs/`, following that repository's AGENTS.md.

- Give each example a value the caller would set. A value PostHog sets itself, such as `List-Unsubscribe` on a marketing email, misleads the reader.
- Name the limits and the error code each refusal returns.

## 3. sdk-specs

[PostHog/sdk-specs](https://github.com/PostHog/sdk-specs) holds the contract every SDK implements. Follow its AGENTS.md and its OpenSpec skills (`openspec-propose`, `openspec-apply-change`, `openspec-archive-change`, `writing-acceptance-tests`).

1. Find the capability spec under `openspec/specs/<capability>/spec.md`. Check its Applicability section for which SDKs it covers, such as server SDKs only.
2. List the open PRs for that capability with `gh pr list --repo PostHog/sdk-specs --search "<capability>"`. When your field depends on a part of the API that an open PR specifies, stack on that PR instead of copying it, and say so in your PR body.
3. Propose, apply and archive the change in one PR. Add a scenario to `acceptance/public/<capability>.feature` for each new behavior.
4. Have the SDK check only the field's shape, such as "is a mapping", and send it as given. The server owns names, values and limits, so a server-side change needs no SDK release.
5. Run `npx -y @fission-ai/openspec validate --all --no-interactive` and read its totals.
6. Ask for review when you open the PR, not at the end. `@PostHog/team-client-libraries` owns every file; post the ask in #approvals-client-libraries.

Done when the spec PR is open and ready for review, and its validation passes.

## 4. SDK PRs

`compliance/<sdk>.md` in sdk-specs names each SDK's repository and the package that holds the capability. Open one PR per SDK the spec applies to. posthog-node lives in the posthog-js monorepo.

Run the SDKs as parallel lanes, one agent per SDK, each in its own clone or worktree branched from the SDK's default branch. Give each lane:

- the spec PR as the contract, with the requirement names and acceptance scenarios to satisfy;
- the backend PRs for context;
- the instruction to read the SDK repository's AGENTS.md or CONTRIBUTING first and follow its changeset, test and lint rules;
- the instruction to mirror how an existing optional field of the same operation is typed, validated and sent, with no refactors;
- one test per behavior, written first: the field is sent as given, a wrong shape is refused before any request, and an operation that doesn't take the field refuses it;
- the instruction to open a draft PR that links the spec PR, and to report the PR URL, head SHA, and the test command with its result.

Done when every SDK has a draft PR with green tests.

## 5. Merge and turn on

1. Merge the docs PR. Merge the spec PR once client libraries approve it. Merge a stacked spec PR into its base first, so the stack lands on `main` in one merge.
2. Mark each SDK PR ready once the spec is merged, and merge it through that repository's own process.
3. When the backend field is behind a switch or flag that is still off, tell the person who owns it that the SDKs are out. Until it is on, a call with the new field gets the backend's refusal.

Done when the docs, the spec and every SDK PR are merged.
