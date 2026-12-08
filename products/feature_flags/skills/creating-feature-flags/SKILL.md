---
name: creating-feature-flags
metadata:
  audience: customer
  feature_flag: feature-flags-mcp-launch
description: "Guides agents through creating a PostHog feature flag: reading whether the person is new to flags, picking the flag type and where it evaluates, creating it off with the rollout they want, checking who it reaches, and reporting what is set and what comes next. Also covers remote config values the app reads without a deploy, and kill switches.\nTRIGGER when: the user asks to create a feature flag, a kill switch, a percentage rollout or a remote config value in PostHog, or asks how to change a value in their app without deploying (offer to set it up for them), OR when you are about to call create-feature-flag.\nDO NOT TRIGGER when: the user asks to add checks for a flag that already exists (use instrument-feature-flags), to clean up stale flags, or to change an existing flag, or when the flag is for an experiment (use creating-experiments, and configuring-experiment-rollout for its rollout). When instrument-feature-flags needs a new flag, use this skill for that step."
---

# Creating feature flags

This skill covers the PostHog side of a new flag. `instrument-feature-flags` adds it to the person's code.

## Flag or experiment?

Create the flag the person asked for, and say in one line why a flag fits.
When they sound unsure which version works better, or want to see a change move a metric, still create the flag, and offer an experiment as a next step.
For example, "turn the background green" gets a flag, and "I'm trying to work out which layout converts best" gets a flag plus the offer of an experiment.
Load `creating-experiments` only when they ask for an experiment or an A/B test, or take that offer.
This replaces the experiment question in the `create-feature-flag` description, so don't ask it before you create the flag.

## Step 1: Read who you're working with

Find out whether the person has made flags before, without asking them.

1. Call `user-get` with `@me` and take the integer `id`.
2. Count their flags with `execute-sql`: `SELECT count() FROM system.feature_flags WHERE created_by_id = <id> AND deleted = 0`.

No flags means they're new to flags in this project. What they say overrides the count, for example "I've never used flags".
For someone new, define each term in a few words where it first comes up, in your questions and again in the report, such as "10% of users (the rollout: the share of matching people who get the flag)". Don't collect the definitions in a block up front.
The terms are an on/off flag, a variant, a rollout, a release condition, and where a flag evaluates.

## Questions before creating

A clear request goes straight to creation, for example "only show the new greeting to 50% of iOS users".
The one exception is a kill switch on a live feature. Ask whether its flag starts on or off, and don't create it until the person answers, even when the request sounds clear.
Recommend on, with the key the person named or the feature's name with no purpose suffix, such as `file-preview-panel`. Turning it off hides the feature, and the key reads clearly in code.
The other way is a `disable-` flag that starts off and hides the feature when turned on.
Mention flag loading in the question: until flags load, the app reads the flag as off and hides the feature, unless the code passes a default of on. A `disable-` flag keeps the feature showing if flags fail to load.
For a switch that has to stop something in a security incident, recommend the on flag checked on the server with no default of on, so the operation runs only when the flag is on.
Give the flag a name that says it's a kill switch, such as "Kill switch: file preview panel".

Ask only when the request leaves open something that changes the flag:

- Is the feature new, or already live for some people?
- Who should get it first?

Give every question the answer you recommend and a short reason, so the person can just accept it, for example "I'd start with 10% of users, so a problem reaches few people".
A question only the person can answer, such as what the flag is for, needs no recommendation.
If the person said they are away, or asked for a draft without questions, decide with your recommended answers and list the open points in the report.
Create that flag off, even for a live feature, so nothing goes live before the person reviews it. If the flag hides the feature while it's off, say in the report that it has to be on before the code that checks it ships.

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

Without the code, pick with [references/runtime-without-code.md](references/runtime-without-code.md), and list your pick under "Best guess, please check".

## Step 4: Create the flag off

Check the key is free with `feature-flag-get-definition-by-key`. `found: false` means no current flag has it, archived flags included.
If a flag already has the key, tell the person and suggest another key, or ask whether they meant that flag.
A deleted flag keeps its key while an experiment or early access feature uses it, so `create-feature-flag` can refuse a key the check found free. Then tell the person and suggest another key.
Follow [references/best-practices.md](references/best-practices.md) for the key name, the conditions and persistence.
Show who each release condition reaches with `feature-flags-user-blast-radius-create`. It reads the condition, not the flag, so it works before the flag exists.
Run blast radius on the exact condition you'll create, with the same operator and value.
It ignores the rollout percentage, so multiply the count by it, for example "1,200 people match, so about 120 get it at 10%".
Show the reach for a condition that covers everyone too. A flag that starts on serves those people right away, and for a `client` flag the count is the only check you can run.
Then create the flag with `active: false` and the conditions and rollout the person asked for.
When they named no rollout for a new release, start at 5 to 10% and list it under "Best guess, please check". When they asked for everyone, set that and mention the 5 to 10% practice in the report.
A flag that's off serves nobody, whatever its rollout, so turning it on is the launch, and the person decides when.

There are two exceptions:

- A feature that's already live, such as a kill switch. Its flag starts on for the people who have the feature today, usually everyone, so wrapping the code in it takes nothing away. A `disable-` kill switch is not an exception: it starts off, because off keeps the feature showing.
- A person who asks for the flag to be on. Create it on, and say in the report who it serves now.

## Remote config

Create the flag with `is_remote_configuration: true`, and put the value in `filters.payloads.true` as a JSON-encoded string.
Read [references/remote-config.md](references/remote-config.md) for an example body and the SDK calls that read the value.

- When the person asked how to do this, offer to set it up for them instead of listing steps in the PostHog app.
- Start with a value that changes nothing, such as `{"backgroundColor": null}`, so turning the flag on doesn't change the app.
- The flag starts on or off like any other flag. An off remote config flag serves null, whatever its value.
- Give it one release condition for everyone at 100%, as in the example body. The API rejects a body without one. Skip the rollout question and the blast radius check, because remote config serves one value to everyone.
- If the person asked for a smaller audience, such as internal users, ask before you give the flag a condition for everyone. Offer an on/off flag with a payload for that audience as the other option. Neither keeps the value private, so keep a value only some people may see out of flags, and have the app's backend serve it after an access check.
- Anyone with the project token can read the value, even when only a server reads it. Never put an API key, password or other secret in it. Point the person to their own secret store instead.
- Tell the person how their app reads the value.
- In the report, say that setting the real value, such as `{"backgroundColor": "#1d4aff"}`, is what changes the app.
- In the closing question, offer setting it with at least one other option, for example "Should I turn the flag on and set the color to #1d4aff now (recommended), or schedule that for when your code ships?".

## Step 5: Check it works

For a flag that's off or set to `client`, the reach you showed in Step 4 is the check.
`feature-flags-test-evaluation-create` shows what one person gets and why, with that person's properties.
Run it only for a test identity the person gave you, such as their own account in the app, never for a customer you picked. Without one, skip it.
Use it right away for a flag that starts on, or once the person turns the flag on. It returns `flag_not_found` for a flag that's off, and for a `client` flag, because it runs from PostHog's servers.
Right after a flag is created or turned on, it can also return `flag_not_found` until PostHog's flag cache catches up. For a flag that's on and not `client`, try once more a few seconds later before you report it.

Never call the live `/flags` or `/decide` API yourself, with curl, a script or a test, even to check the app's code. Those requests count toward the person's usage and add test traffic to the flag.

## Step 6: Report

Report in three groups, so the person can review it quickly:

- **Set with confidence**: the choice and the fact behind it.
- **Best guess, please check**: the choice, the fact, and what would change it.
- **Not decided**: what is missing and how to decide it.

Put the one-line reasons from Steps 2 and 3 in these groups, so the person reads each one once.
Always show the flag's link, from `_posthogUrl` in the `create-feature-flag` response. Then say what the flag does now:

- Created off to release something: it serves nobody until it's turned on, and what else has to happen first, for example "once this code ships".
- Created on: who it serves now, and that turning it off pulls the feature back.
- A `disable-` kill switch: the feature stays as it is while the flag is off, and turning the flag on hides it.

If you also changed the app's PostHog SDK setup so it requests flags, say this adds one flag request per page load or app launch.

## Step 7: Close with one question

End with one question that offers two or more next steps inside it, and mark one as recommended, for example "Should I schedule the flag to turn on the day your code ships (recommended), turn it on now, or add the flag check to your code first?".
Every report ends with this question, whatever kind of flag you created, including a flag created on or a `disable-` kill switch.
Don't add options or questions after it.
Offer the options that fit this flag:

- Turning the flag on, recommended for a flag created off to release something: now, at a set time such as the day its code ships, or when the person comes back once the code is live.
- A rollout plan: the starting percentage, when to raise it, and what to check before each step.
- A scheduled change, such as a wider rollout or new variants. PostHog makes the change itself, so offer a schedule, not a reminder.
- The flag's code. Offer it rather than writing it unasked, because code is a bigger step than a flag:
  - With the person's repo open, offer to add it with `instrument-feature-flags`.
  - Without a repo, offer the snippet, or a prompt to paste into a coding agent.
  - When you already wrote the code, offer to open the PR, so the code and the flag land together.
- An experiment, only when the person sounds unsure which version works better.

For a flag created off, always include turning it on at a set time. PostHog makes that change itself as a scheduled change.
It can schedule a rollout step the same way, but only a step that doesn't wait on a check, because a schedule runs whether or not the check passed.
For a flag created on, or a `disable-` kill switch, recommend the flag's code, and still offer two or more options, such as adding the check, opening the PR when you already wrote the code, or adding the check wherever else the feature shows. Never offer to turn on a `disable-` flag.

Turn the flag on or schedule a change only after the person picks that option, and for a schedule, a date and time.
A plain "yes" to a question with several options picks none of them, so ask which one they meant.
Before you call `scheduled-changes-create`, read [references/scheduled-changes.md](references/scheduled-changes.md) for its payloads.
When the person names no time zone, use the project's, the `timezone` field from `project-get`, and say which zone you used.

## After creation

- When someone asks how to do something the MCP can do, offer to do it instead of listing steps in the PostHog app.
- When someone asks whether a flag is live, read its `active` field with `feature-flag-get-definition-by-key` first. `feature-flags-status-retrieve` reports `status: "active"` for a flag that's off, so use its `reason` only to see whether a flag that's on has been called. Right after creation, no calls prove nothing, because the code may not have shipped.
- A release flag at 100% with no targeting has usually done its job. A kill switch, or a flag for a feature that was already live, has not. `cleaning-up-stale-feature-flags` removes a finished flag's checks from the code.
