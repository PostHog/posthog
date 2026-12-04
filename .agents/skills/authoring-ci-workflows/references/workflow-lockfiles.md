# Maintaining workflow lockfiles

Read this before changing a workflow listed in `.github/workflows/actions.lock`, its action dependencies, or the lockfile itself.

The lockfile's `workflows` section lists the onboarded workflows.
Onboard another workflow in its own change.
Renovate bumps actions in a weekly PR and regenerates the lockfile in the same PR.
The `ghActionsLock` constraint in `.github/renovate.json5` must name the same `gh-actions-lock` version as `ci-lint-workflows.yml`.

## Update and verify

Use the `gh-actions-lock` version pinned in `.github/workflows/ci-lint-workflows.yml`.

After changing an onboarded workflow's action references, regenerate and verify only that workflow.
Without a workflow path, `gh actions-lock` onboards every workflow.

```sh
gh actions-lock .github/workflows/<workflow>.yml
gh actions-lock --verify .github/workflows/<workflow>.yml
```

Commit the workflow and the generated lockfile together.

Add or keep the rule-specific `nosemgrep` annotation above each locked tag or branch-name reference.
Semgrep's mutable-action-tag rule does not read `actions.lock`.
A full-commit reference needs no annotation.

At the pinned `gh-actions-lock` version (`v0.4.0`), regenerating a workflow rewrites a full-commit reference to the branch name when the commit is the tip of a branch in the action's repository, as observed with and without a trailing comment, and keeps a commit behind that tip.
The tool keys the lock entry by that branch name and records the exact commit, and `--verify` passes.
When the runner accepts the pin, it uses the recorded commit, and a push to that branch does not change the lock entry.
Once that branch has a later commit, change the workflow's reference back to the recorded 40-character commit, regenerate and verify the workflow, read the workflow's `uses:` lines, and drop the `nosemgrep` annotation only from a reference the tool left as a commit.
The regeneration adds an entry keyed by the commit and keeps the branch-named entry: remove that entry from the workflow's list and from `dependencies` when no workflow references it, then verify again.

Review the generated diff:

- Read the workflow's `uses:` lines as well as the lockfile diff, so you catch any ref rewrite by `gh actions-lock` and add the needed `nosemgrep` annotation.
- Confirm that changed commits match the intended dependency update, and investigate changed repository or owner IDs.
- Confirm that the run onboarded no other workflow and rewrote no shared action.

Never delete the lockfile to resolve an error.
Restore a valid copy and regenerate.
Do not use `--relock` or `--accept-moved` to silence a provenance error before you review the upstream change.

## Coverage boundaries

- The lockfile does not cover remote reusable-workflow calls at `jobs.<job_id>.uses`. Keep their inline SHA pins.
- The runner checks the remote actions inside a local `./` composite against the calling workflow's own lockfile entry, and fails the job when a pin is missing.
  `gh-actions-lock` does not follow `./` actions, so it cannot add those pins.
  A workflow that uses a `./` composite with a remote action stays off the lockfile, and `--verify` fails when an onboarded workflow's composite gains one.
- Do not migrate local actions to `$/`.
  The runner fetches a `$/` action from the repository archive, and `.gitattributes` excludes `.github/` from that archive, so the action is not found.
  Without that exclusion, every job that uses a `$/` action downloads the whole repository archive, about 213 MB.

See GitHub's [lockfile maintenance guide](https://docs.github.com/en/actions/how-tos/secure-your-work/lock-workflow-dependencies) and the [gh-actions-lock limitations](https://github.com/github/gh-actions-lock#limitations).
