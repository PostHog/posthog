---
name: debugging-feature-flags
metadata:
  audience: customer
  feature_flag: feature-flags-mcp-launch
description: "Diagnoses a PostHog feature flag that doesn't do what the user expects: it stopped working, returns the wrong value or nothing for someone, serves an empty payload, or behaves differently locally and in production. Reads the flag's history, versions and scheduled changes before the code, reproduces the evaluation for the affected person with the match reason, and offers the fix.\nTRIGGER when: the user says a flag stopped working, returns the wrong value or nothing for someone, or behaves differently than expected, OR debugging-experiments hands over a flag problem.\nDO NOT TRIGGER when: creating a flag (use creating-feature-flags), cleaning up stale flags (use cleaning-up-stale-feature-flags), or the flag evaluates correctly and the question is about experiment results (use debugging-experiments)."
---

# Debugging feature flags

A flag that "stopped working" usually changed, or the inputs it reads changed.
The [feature flag best practices](https://posthog.com/docs/feature-flags/best-practices) say unexpected results are almost always input problems.
So check what changed in PostHog, and the person's distinct ID and properties, before you suspect PostHog or read the code.

## Step 1: Find what changed

1. Find the flag with a `search` in `feature-flag-get-all`, then read it with `feature-flag-get-definition`.
2. Read its history with `feature-flags-activity-retrieve`: who changed what, and when. Compare it with when the person says the flag stopped working.
3. When a change lines up, read the version before it with `feature-flag-get-version` and compare the two.
4. List the flag's schedules with `scheduled-changes-list`, `model_name=FeatureFlag` and the flag's id as `record_id`. A scheduled change may have run.
5. When a condition depends on another flag, check that flag too. `feature-flags-dependent-flags-retrieve` lists the flags that depend on this one.

## Step 2: Reproduce it for the person

Ask for the affected person's distinct ID when you don't have it.

- `feature-flags-test-evaluation-create` returns what one person gets now, the condition that matched, and the person properties it used.
  Pass `timestamp` to see how the flag evaluated for them when it last worked.
- `feature-flags-evaluation-reasons-retrieve` returns every flag's value and reason for one person, such as `condition_match`, `no_condition_match` or `disabled`. Pass `flag_keys` to keep the answer short.

Common causes:

- The flag is off, or a scheduled change turned it off.
- A condition reads a person property the person doesn't have yet, for example one set after `identify()`.
- The person had a different distinct ID before and after login, so they moved between buckets.
- The flag evaluates only on the server or only on the client, and the code checks it on the other side.
- A variant has no payload, so the app gets an empty value.
- Local evaluation on a server runs without a project secret API key with the `feature_flag:read` scope.

Never call the live `/flags` API to check a flag.
Those requests count toward the person's usage, and they add test traffic to the flag.

## Step 3: Read the code last

Only then read where the code checks the flag:

- The key in the code matches the flag's key.
- The SDK is set up before the check runs.
- `identify()` runs before the app evaluates flags.

## Step 4: Fix it with the person

Explain the cause in one or two sentences, with the change or the input behind it.

When an earlier version worked, offer to restore it with `feature-flag-restore-version`.
Read that version with `feature-flag-get-version` first, show the person what would change, and restore only after they confirm.
Use the restore tool only if it's in your tool list or `search restore-version` returns it. Don't `info` or `call` it to check, and don't mention it to the person when it's missing.

Otherwise offer the specific edit, and make it only after the person confirms.
Always show the flag's link.

## Related skills

- **`creating-feature-flags`**: creates a new flag.
- **`debugging-experiments`**: when the flag evaluates correctly and the question is about experiment results.
- **`cleaning-up-stale-feature-flags`**: removes flags that have done their job.
