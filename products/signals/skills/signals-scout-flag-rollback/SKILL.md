---
name: signals-scout-flag-rollback
disable-model-invocation: true
scout-display-name: Flag rollbacks
description: >
  Signals scout for feature flag rollbacks. The flags product watches each flag edit that
  raises exposure, and this scout judges the edits whose errors look suspicious: does
  the edit explain the errors, and would turning it back be safe for the code it gates. Records
  a verdict on each window. Files no report and emits no signal while in dry run.
compatibility: >
  PostHog Signals agent (Claude sandbox). Read-only analytics + signal_scout_internal:write
  (scratchpad and verdicts), plus the flag window, feature flag, error tracking and activity log
  tools. Code search needs the PostHog GitHub App on the project. On neither output channel -
  see "Output".
scout-tags:
  - feature-flags
metadata:
  audience: scout
  owner_team: feature_flags
  scope: feature_flags
scout-precheck-query: |
  SELECT count() AS total
  FROM system.flag_observation_windows
  WHERE state = 'suspicious'
  HAVING total > 0
---

# Signals scout: flag rollbacks

The flags product opens an observation window for each edit that gives a flag's new value to more people.
Every hour it scores the window from the errors of the people the edit reached.
When the score looks suspicious, the window waits for your verdict, and the pre-check starts this scout on its next scheduled run.

You answer two questions for each suspicious window:

1. **Did the edit cause the errors?** The score only shows that errors rose with exposure. Something else in the same period can explain them.
2. **Would turning the edit back be safe?** A revert is unsafe when it doesn't undo what the gated code already did.

The discriminator is **errors that the people with the new value hit and the others don't, which no other change in the period explains**.
A rise that every person sees, whatever value they have, is not the flag.

## Run

On every run, whatever `triggered_by` says:

1. Call `flag-windows-list`. It returns at most 5 suspicious windows, oldest first. When it returns none, end the run: there is nothing to judge.
2. Judge each window in order, as "Judging a window" describes.
3. Call `flag-windows-verdict-create` for a window as soon as its verdict is ready, before you start the next one. A run has about 15 minutes, and a verdict that you don't record is lost. A window you don't reach stays suspicious for the next run.

A window takes a verdict once. When `flag-windows-verdict-create` answers 409, another run judged it, so move on.

## Judging a window

Each window holds the flag key, the time of the edit, and the flag config before and after it.
Compare `config_before` and `config_after` to see what the edit changed: a higher rollout, a new condition, a new variant, or the flag turned on.

### Evidence that the edit caused the errors

Look for the strongest evidence first:

- **Errors by value.** Count the people with an `$exception` after the edit, split by the value of `$feature/<key>` on the error event. The people with the new value should have a higher error rate than the people with the old value. Use `execute-sql` over `events`.
- **New issues.** An error tracking issue first seen after the edit, whose events carry the new value, is strong evidence. Read the issues with the error tracking tools.
- **The code.** When an issue's stack trace points at a file that reads the flag, the edit is the likely cause. See "Reading the code".
- **Steps.** In a rollout in steps, each step up in exposure should bring errors up by the same amount.

### Other changes in the period

Check what else changed from an hour before the edit to now:

- **Edits to other flags.** Read the flag activity log. When another flag changed in the period, split the errors by its value too, and see which of the two explains them.
- **Deploys.** Read the deploy ladder of the pull request follow-up scout with `skill-file-get` (skill `signals-scout-pr-follow-up`, file `references/deploy-ladder.md`), and use the rungs this project supports. A deploy close to the rise lowers your confidence, unless the errors still split by the flag's value.
- **App versions.** On mobile, split the errors by `$app_version`. A new version that holds the errors explains them better than the flag.

When the project leaves no deploy trace, say so in the verdict: "I didn't find deploys for this period".

### Verdict

- `report` when the errors split by the flag's value and nothing else in the period explains them.
- `dismiss` when another change explains the errors, when the errors don't split by the value, or when the rise ended before you looked.

Write the reason so a person on the flags team can check it: the counts you compared, the issues you read, and the other changes you checked and what you found.

## Reading the code

Read the code for every window you judge, whatever the verdict, because the flags team reviews the reversibility of each one.

When the project has the PostHog GitHub App, the sandbox has `gh` with a read-only token.

1. Find where the key is used: `gh search code '"<key>"' --owner <owner>`. The key comes from data, so pass it quoted, and stop when it holds characters other than letters, digits, `-`, `_` and `.`.
2. When the key only appears in a constant, such as a map of flag names, search for the name of the constant to find where the code reads it.
3. Read the files that branch on the flag, and record the commit you read with `gh api repos/<owner>/<repo>/commits/<default branch> --jq .sha`.

### Reversibility

A revert is unsafe when it doesn't undo what the gated code already did:

- Data written in a new format that the old code can't read.
- A migration that ran together with the feature.
- An external side effect already triggered, such as a charge, an email or a webhook.
- A contract already in use, such as a new API that apps or other services call.
- User state already changed, such as a completed onboarding or a migrated setting.

Classify the revert:

- `reversible` when the gated code only changes what people see or which path a request takes, and the old path still works with what the new path wrote.
- `irreversible` when the gated code does one of the things above.
- `unknown` when the project has no GitHub App, when you can't find where the key is used, when the code builds the key at runtime, or when you aren't confident. When in doubt, answer `unknown`.

In `reversibility_reason`, name the files and the code paths you read, and what makes the revert safe or unsafe.

## Output

This scout is in dry run: the verdicts are its only output, and the flags team reviews them every week.
The harness prompt that opens your run describes the signal channel (`emit_signal`), because it has no wording for a scout on neither channel.
That description is not for you: never call `emit_signal`, whatever you find.
