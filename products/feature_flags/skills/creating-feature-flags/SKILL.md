---
name: creating-feature-flags
metadata:
  audience: customer
  feature_flag: feature-flags-mcp-launch
description: "Guides agents through creating a PostHog feature flag: reading whether the person is new to flags, picking the flag type and where it evaluates, creating it off with the rollout they want, checking who it reaches, and reporting what is set and what comes next. Also covers remote config values the app reads without a deploy, and kill switches.\nTRIGGER when: the user asks to create a feature flag, a kill switch, a percentage rollout or a remote config value in PostHog, or asks how to change a value in their app without deploying, OR when you are about to call create-feature-flag.\nDO NOT TRIGGER when: the user asks to add checks for a flag that already exists (use instrument-feature-flags), to clean up stale flags, or to change an existing flag. When instrument-feature-flags needs a new flag, use this skill for that step."
---

# Creating feature flags

This skill covers the PostHog side of a new flag: its type, who it targets, where it evaluates, checking it works, and what comes next.
Adding the flag to the person's code is a separate job. `instrument-feature-flags` does it.

## Flag or experiment?

An experiment answers which version works better. A feature flag on its own controls who gets a change.
Create an experiment when the person is unsure which version works better, or wants to see a change move a metric.
For example, "turn the background green" needs a flag, and "I'm trying to work out which layout converts best" needs an experiment.
When they have already decided what to ship and only want to control who gets it, such as a gradual release, a beta for some users or a kill switch, a feature flag fits. Say why in one line.
This replaces the experiment question in the `create-feature-flag` description. Don't ask it when the person has already decided.
Load `creating-experiments` for an experiment.

## Step 1: Read who you're working with

Find out whether the person has made flags before, without asking them.

1. Call `user-get` with `@me` and take the integer `id`.
2. Count their flags with `execute-sql`: `SELECT count() FROM system.feature_flags WHERE created_by_id = <id> AND deleted = 0`.

No flags means they're new to feature flags in this project.
What the person says overrides the count, for example "I've never used flags".

For someone new, define each term in one short line the first time it comes up: an on/off flag, a variant, a rollout, a release condition, and where a flag evaluates.
Put each definition where the term first appears, not in a block up front.

## Questions before creating

A clear request goes straight to creation, for example "only show the new greeting to 50% of iOS users".
The one exception is a kill switch on a live feature. Always ask whether its flag starts on or off.
Recommend on, with the key the person named, or else a key named for the feature with no purpose suffix, such as `file-preview-panel`. Turning it off hides the feature, and the key reads clearly in code.
Give it a flag name that says it's a kill switch, such as "Kill switch: file preview panel".
The other way is a `disable-` flag that starts off and hides the feature when turned on.

Ask only when the request leaves open something that changes the flag:

- Is the feature new, or already live for some people? A new feature's flag starts off. An already-live feature's flag starts on for the people who have it today.
- What should people without the flag see?
- Who should get it first?

Give every question the answer you recommend and a short reason, so the person can just accept it.
For example: "I'd start with 10% of users, so a problem reaches few people."
If the person said they're away, or asked you not to ask, take your recommended answers and list them under "Best guess, please check".

## Step 2: Pick the flag type

Say why you picked it, in one line.

- On/off, to turn a feature on for some people.
- Multivariate, to serve two or more versions.
- Remote config, to deliver a value the app reads without a deploy, like a color or a model name. People who don't know it exists won't ask for it, so name it when a request fits. See "Remote config" below.

## Step 3: Pick where the flag evaluates

Pick from where the code checks the flag, and say why in one line:

- `server` when only backend code checks it.
- `client` when only the app or the browser does.
- `all` when both do.

When you can't see the code, read which of the project's SDKs send flag calls from `experiment-setup-context`.
Use that tool only if it's in your tool list or `search setup-context` returns it. Don't `info` or `call` it to check.
Don't mention the tool, or that it's missing, to the person.
It counts multivariate flag calls only, so an empty `libs` list says nothing about where this flag gets checked.
Without the tool, or with no SDKs in `libs`, pick `all`.
Without the code, the runtime is a guess, so list it under "Best guess, please check".

## Step 4: Create the flag off

Check the key is free with `feature-flag-get-definition-by-key`. `found: false` means it's free, archived flags included.
If a flag already has the key, tell the person and suggest another key, or ask whether they meant that flag.
Show who each release condition reaches with `feature-flags-user-blast-radius-create`. It reads the condition, not the flag, so it works before the flag exists.
It ignores the rollout percentage, so apply it to the count yourself, for example "1,200 people match, so about 120 get it at 10%".
Then create the flag with `active: false` and the conditions and rollout the person asked for.
When they named no rollout for a new release, start at 5 to 10% and list it under "Best guess, please check".
When they asked for everyone on a new release, set that and mention the 5 to 10% practice in the report.
A flag that's off serves nobody, whatever its rollout, so turning it on is the launch and the person decides when.

The exception is a feature that's already live, such as a kill switch around existing code.
Its flag starts on for the people who have the feature today, usually everyone, so wrapping the code in it takes nothing away.

Follow the [feature flag best practices](https://posthog.com/docs/feature-flags/best-practices):

- Name the key for what it does, add a suffix for its purpose like `-release` or `-experiment`, and word an on/off flag positively.
- Start a new release at 5 to 10%, check it, then raise it.
- Warn before targeting a "Latest" person property, like the latest current URL. Its value changes with every event, so people move in and out of the flag.
- Persist a flag across login only when the person needs it. It's a stopgap for identity problems, not a default.

## Remote config

Create the flag with `is_remote_configuration: true`, and put the value in `filters.payloads.true` as a JSON-encoded string.
Start with a value that changes nothing, such as `{"backgroundColor": null}`, so turning the flag on doesn't change the app.
For that value, send `"filters": {"payloads": {"true": "{\"backgroundColor\": null}"}}`.
The flag starts on or off like any other flag. An off remote config flag serves null, whatever its value.
Leave out release conditions, the rollout question and the blast radius check. Remote config serves one value to everyone.
Anyone with the project token can read the value, even when only a server reads it. Never put an API key, password or other secret in it. Point the person to their own secret store instead.

Tell the person how their app reads the value:

- In the browser: `posthog.getFeatureFlagResult('<key>')?.payload`.
- On a server: `getRemoteConfigPayload('<key>')` in Node, `get_remote_config_payload('<key>')` in Ruby, or `get_remote_config_payload('<key>')` in Python, which returns a JSON string to parse with `json.loads`. The server SDK needs a project secret API key with the `feature_flag:read` scope.

A server read with `getRemoteConfigPayload` or `get_remote_config_payload` doesn't count as a flag call, so `feature-flags-status-retrieve` can show the flag as never called while a server reads it. A browser read with `getFeatureFlagResult` does count.

In the report and the closing question, say that setting the real value, such as `{"backgroundColor": "#1d4aff"}`, is what changes the app. Offer it as the next step, after turning the flag on if it's off.

## Step 5: Check it works

- For a flag that's off, the reach you showed in Step 4 is the check.
- `feature-flags-test-evaluation-create` shows what one person gets, with the reason and the matched condition, but only on a flag that's on. On a flag that's off it returns `flag_not_found`. Use it right away for a flag that starts on, or once the person turns the flag on.
- Test evaluation runs from PostHog's servers, so it also returns `flag_not_found` for a flag set to `client`. For one of those, rely on the reach from Step 4.

Never call the live `/flags` API to check a flag.
Those requests count toward the person's usage, and they add test traffic to the flag.

## Step 6: Report

Report in three groups, so the person can review it quickly:

- **Set with confidence**: the choice and the fact behind it.
- **Best guess, please check**: the choice, the fact, and what would change it.
- **Not decided**: what is missing and how to decide it.

The one-line reasons from Steps 2 and 3 go in these groups, so the person reads each one once.
Always show the flag's link. The `create-feature-flag` response includes it in `_posthogUrl`.
For a flag you created off to release something, say it serves nobody until it's turned on, and what else has to happen first, for example "once this code ships".
For a flag you created on, say who it serves now, and that turning it off is how they pull the feature back.
For a `disable-` kill switch, say the feature stays as it is while the flag is off, and that turning the flag on hides it.
If you also changed the app's PostHog SDK setup so it requests flags, say this adds one flag request per page load or app launch.

## Step 7: Close with one question

End with one question about the next step, with one option marked as recommended.
Offer the options that fit this flag:

- Turning the flag on, for a flag created off to release something. This is the recommended option: now, at a set time with `scheduled-changes-create`, such as the day its code ships, or when the person comes back once the code is live. Turn it on or schedule it only after the person confirms.
- A rollout plan: the starting percentage, when to raise it, and what to check before each step.
- Scheduling a later change with `scheduled-changes-create`, such as a wider rollout or new variants. PostHog makes the change itself at that time, so offer a schedule, not a reminder.
- The flag's code. Offer it rather than writing it unasked, because code is a bigger step than a flag:
  - With the person's repo open and the flag's code not written yet, offer to add it with `instrument-feature-flags`.
  - Without a repo, offer the snippet, or a prompt to paste into a coding agent.
  - When you wrote the code, offer to open the PR, so the code and the flag land together.
- An experiment, only when the person sounds unsure which version works better. See "Flag or experiment?" above.

For a flag created on, or a `disable-` kill switch, recommend the flag's code instead.
Never offer turning on a `disable-` flag as a next step, because that hides the feature.

When the person picks a time, call `scheduled-changes-create` with `record_id` set to the flag's id, `model_name: "FeatureFlag"`, the payload, and `scheduled_at` set to the time they asked for.
When they don't name a time zone, use the project's, the `timezone` field from `project-get`, and say which zone you used. Send `scheduled_at` with its offset.
If the response's `change_request` isn't null, say the change needs approval before that time, or it won't happen.

- To turn the flag on, the payload is `{"operation": "update_status", "value": true}`.
- To widen a rollout, the payload is `{"operation": "add_release_condition", "value": {"groups": [...]}}`. The new group sits next to the current ones, so copy the current condition's properties into it and set the new percentage.
- To change variants, the payload is `{"operation": "update_variants", "value": {"variants": [...], "payloads": {...}}}` with the flag's current payloads, because the change replaces them.

Before you schedule a new condition or variants, show them, and who a condition reaches with `feature-flags-user-blast-radius-create`, and wait for the person to confirm.

## After creation

- When someone asks how to do something the MCP can do, offer to do it instead of listing steps for the PostHog app.
- When someone asks whether a flag is live, read its `active` field with `feature-flag-get-definition-by-key` first. `feature-flags-status-retrieve` reports `status: "active"` for a flag that's off, so use its `reason` only to see whether a flag that's on has been called. Right after creation, no calls prove nothing, because the code may not have shipped.
- A release flag at 100% with no targeting has usually done its job. A kill switch, or a flag for a feature that was already live, has not. `cleaning-up-stale-feature-flags` removes a finished flag's checks from the code.

## Related skills

- **`instrument-feature-flags`**: adds the flag to the person's code.
- **`creating-experiments`**: when the person wants to know which version works better.
- **`cleaning-up-stale-feature-flags`**: removes the code for a release flag that has done its job.
