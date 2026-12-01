# Devex semgrep rules

Devex / hygiene rules for the PostHog codebase. Run by the `semgrep-devex` job in `ci-security.yaml` in four passes:

1. **Warnings (informational, master pushes only)** — `semgrep --severity=WARNING` runs all `severity: WARNING` rules over the whole tree. Findings appear in the CI run output but the step does not fail. Use this mode when a rule has a non-zero backlog of existing violations — the list shows up in CI without blocking master while the codebase is cleaned up. The backlog is a property of the tree rather than of a diff, and a pull request is gated by pass 3, so this scan runs on master pushes. It includes the `authorization-through-sdk` migration backlog.
2. **Errors (blocking)** — `semgrep --severity=ERROR --error` runs all `severity: ERROR` rules and fails CI on any finding. Use this mode for hard regression guards: patterns that should never appear, or migration-style rules whose backlog has been cleaned up. On a pull request this scans only the files the PR changes, the way every other semgrep job does; a push to master scans the whole tree. A pull request that edits a devex rule scans the whole tree too, because an edited rule can match code the PR does not touch.
3. **New warnings (blocking, PRs only)** — the WARNING rules run again with `--baseline-commit` set to the PR base, plus `--error`. Findings that already exist on the base are grandfathered; findings the PR introduces fail the job. This stops the bleeding on backlogged rules while the backlog is worked down. Caveat: moving or renaming a file makes its grandfathered findings look new to the baseline diff — either fix them as part of the move or exempt them with `# nosemgrep: <rule-id>`.
4. **New test sleeps (blocking, PRs only)**: `no-fixed-sleeps-in-tests` runs with the same PR baseline on the Python files the PR changes, and its `paths.include` selects the test files. The step passes the files as explicit targets, because Semgrep skips `test/` and `tests/` directories by default.

## Picking a severity

Pick the severity that matches the rule's intent:

- **ERROR** when zero violations are expected — either because the pattern is genuinely new (regression guard) or because a previously-WARNING rule has been cleaned up.
- **WARNING** when there's a known non-zero backlog that will be migrated over time.

A WARNING rule typically gets flipped to ERROR once its backlog hits zero. The rule stays in `.semgrep/rules/devex/`; only the severity changes. To flip a rule:

1. Verify locally that `semgrep --config .semgrep/rules/devex/<rule>.yaml bin/ common/ docs/onboarding/ ee/ frontend/ hog/ packages/ posthog/ products/ services/ tools/` returns zero findings.
2. Edit the rule file: change `severity: WARNING` to `severity: ERROR`.
3. Update the rule's `message:` to drop any "informational, not blocking" phrasing — it's now blocking.

## Conventions for new rules

- Decide severity by expected finding count: zero → ERROR; non-zero → WARNING.
- Include the migration playbook (or a pointer to a skill) in the rule's `message:` field — that's what reviewers and authors see when the rule fires.
- Scope with `paths.include:` rather than relying only on `paths.exclude:` — narrower scope means faster scans and clearer intent.
- For legitimate exceptions, prefer `paths.exclude:` for categorical cases (whole dirs/files) and `# nosemgrep: <rule-id>` for case-by-case exemptions at the call site.

## Per-file baseline ratchets

A WARNING rule grandfathers its backlog through `--baseline-commit`, so the backlog has no count that a migration can lower, and a moved file looks new.
For a migration that runs over many PRs, use a per-file baseline instead:

1. Give the rule `severity: INFO`. The three passes above select WARNING and ERROR only, so they do not run it.
2. Check in a baseline file that lists `<path> <count>` for each file with findings. `bin/semgrep_ratchet.py --update` writes it from `semgrep --json` output.
3. Add a step to the `semgrep-devex` job that runs the rule with `--json` and then `bin/semgrep_ratchet.py --findings <json> --baseline <file>`.

The ratchet fails when a file has more findings than its baseline count, and also when it has fewer. So each migration PR lowers the count or removes the line.

| Rule                            | Baseline                                         |
| ------------------------------- | ------------------------------------------------ |
| `integration-model-through-sdk` | `posthog/integrations/model_access_baseline.txt` |

A ratchet rule that has to reach `nodejs/` or `rust/`, which the devex passes do not scan, goes in `.semgrep/rules/ratchet/` instead.
Put the rule at `<rule>.yaml`, its fixture next to it, and its baseline at `baselines/<rule>.txt`.
The `semgrep-ratchet` job runs every rule in that folder over the whole tree.
Add the rule's `paths.include` to the `ratchet` paths filter in `ci-security.yaml` in the same PR, or a PR that changes only those files skips the job.

| Rule                      | Guards                                                                                      |
| ------------------------- | ------------------------------------------------------------------------------------------- |
| `log-url-not-scrubbed-ts` | A URL logged in `nodejs/src` without `scrubUrlForLogs`, which keeps credentials out of logs |

## Manifest-wide rules

The devex passes above do not scan `rust/`, `nodejs/`, `cli/`, or the root manifests.
A rule that has to see every dependency manifest runs in its own job over the whole tree.

| Rule                    | Job                | What it guards                                                                                                |
| ----------------------- | ------------------ | ------------------------------------------------------------------------------------------------------------- |
| `posthog-sdk-major-pin` | `semgrep-sdk-pins` | Every PostHog SDK dependency (JS, Python, Rust) has an upper bound, so a new major cannot install by accident |
