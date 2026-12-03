---
name: creating-feature-flags
metadata:
  audience: customer
  feature_flag: feature-flags-mcp-launch
description: "Guides agents through creating a PostHog feature flag: reading whether the person is new to flags, picking the flag type and where it evaluates, creating it off with the rollout they want, checking it with test evaluation, and reporting what is set and what comes next. Also covers remote config values the app reads without a deploy, kill switches and \"is my flag live?\".\nTRIGGER when: the user asks to create a feature flag, a kill switch, a percentage rollout or a remote config value in PostHog, or asks how to change a value in their app without deploying, OR when you are about to call create-feature-flag.\nDO NOT TRIGGER when: the user asks to add flag checks to their code (use instrument-feature-flags), to clean up stale flags, or to change an existing flag."
---

# Creating feature flags

This skill covers the PostHog side of a new flag: its type, who it targets, where it evaluates, checking it works, and what comes next.
Adding the flag to the person's code is a separate job. `instrument-feature-flags` does it.

## Flag or experiment?

An experiment answers which version works better. A feature flag on its own controls who gets a change.
Create an experiment when the person is unsure which version works better, or wants to see a change move a metric.
When they have already decided what to ship and only want to control who gets it, such as a gradual release, a beta for some users or a kill switch, a feature flag fits. Say why in one line.
Load `creating-experiments` for an experiment.

## Step 1: Read who you're working with

Find out whether the person has made flags before, without asking them.

1. Get their user id with `user-get`.
2. Count their flags with `execute-sql`: `SELECT count() FROM system.feature_flags WHERE created_by_id = <id> AND deleted = 0`.

No flags means they're new to feature flags in this project.
What the person says overrides the count, for example "I've never used flags".

For someone new, define each term in one short line the first time it comes up: an on/off flag, a variant, a rollout, a release condition, and where a flag evaluates.
Put each definition where the term first appears, not in a block up front.

## Questions before creating

A clear request goes straight to creation, for example "only show the new greeting to 50% of iOS users".
Ask only when the request leaves open something that changes the flag:

- Is the feature new, or already live for some people? A new feature's flag starts off. An already-live feature's flag starts on for the people who have it today.
- For a kill switch on a live feature, should the flag start on or off? Always ask this one, even when the request is clear. Recommend on, with a key named for the feature, such as `file-preview-panel`. Turning it off hides the feature, and the key reads clearly in code. The other way is a `disable-` flag that starts off and hides the feature when turned on.
- What should people without the flag see?
- Who should get it first?

Give every question the answer you recommend and a short reason, so the person can just accept it.
For example: "I'd start with 10% of users, so a problem reaches few people."
Before you create the flag, show who the condition reaches with `feature-flags-user-blast-radius-create`.

## Step 2: Pick the flag type

Say why you picked it, in one line.

- On/off, to turn a feature on for some people.
- Multivariate, to serve two or more versions.
- Remote config, to deliver a value the app reads without a deploy, like a color or a model name. People who don't know it exists won't ask for it, so name it when a request fits.
- An experiment instead of a flag, when the person sounds unsure which version works better. See "Flag or experiment?" above.

## Step 3: Pick where the flag evaluates

Pick from where the code checks the flag, and say why in one line:

- `server` when only backend code checks it.
- `client` when only the app or the browser does.
- `all` when both do.

When you can't see the code, read which of the project's SDKs send flag calls from `experiment-setup-context`.
Use that tool only if it's in your tool list or `search setup-context` returns it. Don't `info` or `call` it to check.
Don't mention the tool, or that it's missing, to the person.
Without it, pick `all`.

## Step 4: Create the flag off

Check the key is free with `feature-flag-get-all` and a `search` for it.
Then create the flag with `active: false` and the conditions and rollout the person wants already set.
A flag that's off serves nobody, whatever its rollout, so turning it on is the launch and the person decides when.

The exception is a feature that's already live.
Its flag starts on for the people who have the feature today, usually everyone, so wrapping the code in it takes nothing away.

Follow the [feature flag best practices](https://posthog.com/docs/feature-flags/best-practices):

- Name the key for what it does, add a suffix for its purpose like `-release` or `-experiment`, and word an on/off flag positively.
- Start a new release at 5 to 10%, check it, then raise it.
- Warn before targeting a "Latest" person property, like the latest current URL. Its value changes with every event, so people move in and out of the flag.
- Persist a flag across login only when the person needs it. It's a stopgap for identity problems, not a default.

## Remote config

Create the flag with `is_remote_configuration: true`, and put the value in `filters.payloads.true` as a JSON-encoded string.
Start with a value that changes nothing, such as `{"backgroundColor": null}`, so creating the flag doesn't change the app.
Tell the person how their app reads the value:

- In the browser: `posthog.getFeatureFlagResult('<key>')?.payload`.
- On a server: `getRemoteConfigPayload('<key>')` in Node, or `get_remote_config_payload('<key>')` in Python and Ruby. The server SDK needs a project secret API key with the `feature_flag:read` scope.

Reading a remote config value doesn't count as evaluating the flag, so `feature-flags-status-retrieve` can show it as never called while the app reads it.

## Step 5: Check it works

- Use `feature-flags-test-evaluation-create` to see what one person gets, with the reason and the matched condition.
- Use `feature-flags-user-blast-radius-create` to count how many people a condition reaches.

Never call the live `/flags` API to check a flag.
Those requests count toward the person's usage, and they add test traffic to the flag.

## Step 6: Report

Report in three groups, so the person can review it quickly:

- **Set with confidence**: the choice and the fact behind it.
- **Best guess, please check**: the choice, the fact, and what would change it.
- **Not decided**: what is missing and how to decide it.

Always show the flag's link. The `create-feature-flag` response includes it in `_posthogUrl`.
Say the flag is off and serves nobody until it's turned on, and what else has to happen first, for example "once this code ships".
Recommend turning it on as the next step, and wait for the person to confirm before you do.
If you turned flags on in the app's PostHog setup, say this adds one flag request per page load or app launch.

## Step 7: Close with one question

End with one question about the next step, with one option marked as recommended.
Offer the options that fit this flag:

- Turning the flag on. This is the recommended option for a flag created off: now, once its code is live, or at a set time with `scheduled-changes-create`. Turn it on or schedule it only after the person confirms.
- A rollout plan: the starting percentage, when to raise it, and what to check before each step.
- Scheduling the next change with `scheduled-changes-create`: turning the flag on, adding a condition such as a wider rollout, or updating its variants. PostHog makes the change itself at that time, so offer a schedule, not a reminder.
- The flag's code:
  - With the person's repo open and code you didn't write, offer to add it with `instrument-feature-flags`.
  - Without a repo, give the snippet, or a prompt to paste into a coding agent.
  - When you wrote the code, offer to open the PR, so the code and the flag land together.
- An experiment, only when the person sounds unsure which version works better. "Turn the background green" gets no offer. "I'm trying to work out which layout converts best" does.

Offer the code rather than writing it unasked, because code is a bigger step than a flag.

When the person picks a time, call `scheduled-changes-create` with the flag's id, the operation, and the time they asked for, in UTC unless they named a time zone.
To turn the flag on, the payload is `{"operation": "update_status", "value": true}`.

## After creation

- When someone asks how to do something the MCP can do, offer to do it instead of listing steps for the PostHog app.
- When someone asks whether a flag is live, call `feature-flags-status-retrieve`. Right after creation, no evaluations prove nothing, because the code may not have shipped.
- A flag at 100% with no targeting has done its job. `cleaning-up-stale-feature-flags` finds it and removes it.

## Related skills

- **`instrument-feature-flags`**: adds the flag to the person's code.
- **`creating-experiments`**: when the person wants to know which version works better.
- **`cleaning-up-stale-feature-flags`**: removes flags that have done their job.
