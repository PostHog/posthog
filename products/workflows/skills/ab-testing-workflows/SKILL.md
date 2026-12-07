---
name: ab-testing-workflows
metadata:
  audience: customer
  feature_flag: workflows-ab-tests
description: 'Run an A/B test or a holdout inside a PostHog workflow over MCP: add an `ab_test` step that splits people between two branches, pick the metric it is judged on, publish it, read its results from the experiment it creates, and ship or stop it. Use when asked to A/B test, split test or compare two versions of an email, message or branch in a workflow, to test whether an email matters at all with a holdout, to check how a workflow test is doing or why it has no winner yet, or to pick a winner. Needs the workflows-ab-tests feature flag.'
---

# A/B testing workflows

An **A/B test step** (`ab_test`) splits the people who reach it between two branches, **control** and one **challenger**, and keeps each person on their branch for good.
Publishing the workflow starts an **experiment** in PostHog Experiments that holds the split, the metric and the results.
Every hour PostHog judges the test, and once one branch wins with confidence it ships the winner: new people get the winning branch, and people already in the test finish their own.

Build and edit the rest of the workflow with the `building-workflows` skill. Its graph rules apply to every step here.
This skill covers the parts that are easy to get wrong: when a test is the right tool, a setup that can go live, the metric, and reading and acting on results.

## Before you start

- **The flag.** The step needs the `workflows-ab-tests` feature flag on the project. Without it, saving the step fails with "A/B test steps aren't available for this project." Tell the user it is a preview, and stop there.
- **The access.** Publishing a test creates an experiment, so the user needs edit access to Experiments, and an API key needs the `experiment:write` scope.
- **Engagement events.** The test is judged on captured events. Read `capture_workflows_engagement_events` with `workflows-sending-rules-get`. When it is off, explain that turning it on records email activity for every workflow in the project, not only this test, and ask the user for that separately. Then call `workflows-sending-rules-update` with only that setting and `expected_project_id` set to the `project_id` the read returned.

## Pick the right step

| The user wants to                                                                | Use                                                                                   |
| -------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------- |
| Find out which of two versions works better, and roll out the winner             | `ab_test` with two branches                                                           |
| Find out whether a message matters at all                                        | `ab_test` with a **holdout** challenger: a branch that sends nothing                  |
| Spread people over branches without judging anything, such as load or a rotation | `random_cohort_branch`. It draws again on every run, is not sticky and has no results |
| Test more than two versions                                                      | Not possible in one step: a test has exactly two branches. Test two at a time         |

A holdout answers a different question from a two-email test. When the user asks "is this email worth sending?", offer the holdout.

## Set it up

1. **Read the workflow** with `workflows-get`, and find the point where the two versions should split. The step's position decides who is in the test: everyone who reaches it.
2. **Add the step and one branch edge per arm** with `workflows-patch-graph` (`add_action`, `add_edge`), or in the graph of `workflows-create` for a new workflow. The shape is in [references/step-config.md](references/step-config.md).
   - `arms` holds exactly two: `control` first, then the challenger. Weights are whole percents that add up to 100. Use 50/50 unless the user wants less exposure for the challenger.
   - Edge `index` 0 goes to control's first step and `index` 1 to the challenger's. Each branch needs its own edge to a step, even an exit.
   - Only the challenger can be a holdout, and a holdout branch sends nothing: no email, SMS, push or webhook. It can wait or exit.
3. **Check the trigger.** Every run must have a person to keep them on one branch: an event trigger, a cohort, or a batch of persons. Any other trigger, such as a webhook or a batch of groups, can't carry a test.
4. **Test-run both branches with made-up data.** Give `workflows-test-run` sample `globals` that match the trigger, keep `mock_async_functions` on, and pass `use_draft=true` when a live workflow has a staged draft. Don't copy a past run for this check. A test run always takes control, so walk the challenger by starting at its first step with `current_action_id`. Note the draft's `draft_updated_at` from `workflows-get` when you test it.
5. **Publish.** For a draft workflow, enable it with `workflows-enable`. For a live workflow, `workflows-patch-graph` stages a draft, and `workflows-publish` previews and then confirms it. Both need the user's go-ahead: publishing starts the test for real people. A live workflow's draft can hold other staged changes, and publishing puts all of them live, so show the user every change in the draft first. Before you confirm, check that the preview's `draft_updated_at` matches the draft you tested and showed: if a teammate changed it since, test-run both branches again and show it again.
6. **Confirm it started.** Read the workflow again with `workflows-get`. A started step's `config` holds an `experiment_id` in place of its arms and metric.

When publishing refuses, the message names the fix. [references/step-config.md](references/step-config.md) lists each refusal and what to change.

## Pick the metric

The test is judged on one metric, set in the step's `metric`.

- **`conversion`, the default to recommend.** A product action within a window after the person enters, such as "upgraded within 7 days". It measures what the email is for. The goal is one event or action, or a set of person properties, never both. The window defaults to 7 days.
- **`clicks`.** A click on any link in the workflow's emails, within 24 hours plus the longer branch's waits. Use it only when the user has no product action to measure, or for a quick read on copy. Every email in both branches needs click tracking on, and none can use the PostHog test sender.
- **Never opens.** Mail privacy features and security scanners open email without a person, so opens don't measure interest. The step has no opens metric. Explain this when the user asks for one.

Bounces and spam complaints are guardrails on every two-email test: a winner isn't shipped while the experiment detects that either got worse. One complaint against none isn't detected harm.

## Running it

- **A running test is locked.** Its split, metric and goal live in its experiment, and the step refuses changes with "This test is running." To change the test, stop it and add a new `ab_test` step. Editing the experiment's metrics in Experiments also stops auto-ship, so don't do that either.
- **The rest of the workflow stays editable.** Changing an email in one branch mid-test mixes two versions into one branch's results. Warn the user before you do it.
- **Both branches share one window.** It is the longer branch's waits plus the goal window, rounded up to whole days, counted from when a person enters the step. A 3-day delay on one branch and a 7-day goal give both branches a 10-day window, and a person counts once theirs has passed. Report the metric with that window, which the experiment's metric shows, not the goal's.

## When a winner can ship

The hourly check ships a winner only when all of these hold:

- The result is significant at 95% confidence.
- Either 7 days have passed with at least 100 people per branch, or 1 day with at least 1,000 per branch, and the judging time above has passed.
- The experiment detects no rise in bounces or spam complaints on the winning branch. A holdout skips this check.

So a test on a workflow that 50 people a week enter can't finish in a month. Before you publish, estimate how long the test takes from the workflow's weekly entries (`workflows-stats`; for a batch workflow, the size of its audience), and tell the user. When it is months, suggest a broader trigger or a `clicks` metric, or say plainly that the test can't reach a result.

## Read the results

1. Take the `experiment_id` from the step's config in `workflows-get`.
2. Read the results with `experiment-metrics-recalculation-latest-retrieve`. Read the experiment itself (status, start date, conclusion, split) with `experiment-get`.
   "No completed recalculation found", or a result whose `query_to` is old, means no fresh results are stored. Run `experiment-metrics-recalculation-create`, wait for it to finish, and read again. For a test that has ended, a completed run whose primary metric has a result and whose `query_to` reaches the experiment's `end_date` is final, so don't refresh it. A test with no entries yet has no results: say so.
3. Report, in this order:
   - Whether it has a winner, or "no winner yet" and which condition above is still missing.
   - People per branch, and the metric per branch as `numerator / denominator` with its unit ("people who upgraded within 10 days / people who entered").
   - The difference and its interval, in plain words. "Not significant yet" means the test can't yet tell the branches apart, not that they perform the same.
   - Bounces and spam complaints per branch.
   - How long the test has run, and roughly how long it still needs at its current entry rate.

The experiment's name is the workflow's name and the step's name. Its variants are `control` and `test`: `test` is the challenger, or the holdout.

## Ship or stop it

There is no workflow tool to promote or stop a test. Use the experiment tools, and ask the user first: each one changes who gets which branch.

- **Ship a branch now:** `experiment-ship-variant` with `variant_key` `control` or `test`. Ask the user whether the branch goes to everyone who reaches the step (`release_to_everyone` true, as the hourly check does) or only to people the flag already targets. New people get that branch, and people already in the test finish theirs. Use it when the user wants to pick before the hourly check does, or after an auto-ship was refused.
- **Don't ship a paused test from here.** Shipping ends it with its flag off, so everyone keeps getting control and it can't be resumed. Resuming it first brings the old split back. Tell the user to decide in the app, and that ending it there with `test` while paused leaves the flag off too.
- **Stop the test:** ship `control` with `experiment-ship-variant`. That ends the test and keeps the current version for everyone.
- **Don't stop it with `experiment-end` alone.** It ends the experiment but leaves people split between the branches, and the test never ships.
- **Check guardrails before a manual ship.** Shipping by hand skips the bounce and complaint check. Compare both branches' rates and tell the user about any rise or missing result before they confirm.
- **Pause it:** `experiment-pause` sends every new person down control until it resumes, and the hourly check skips it.

After a winner ships, the step keeps routing every new person to the winning branch. Leave the step and both branches in place.

When the hourly check finds a winner it can't ship, such as when the experiment needs approval or its creator left the project, it notifies the workflow's creator. The hourly check also refuses a test whose metrics or guardrails someone edited after launch, and the step keeps only a hash of the originals, so you can't compare them from here. Before you offer to ship it, ask the user to check in the app that nobody changed the experiment's metrics. When someone did, the result is on the edited metrics: don't ship it from here. Otherwise ship it with `experiment-ship-variant` once the user agrees. When the ship waits on an approval, it returns a change request: tell the user it hasn't shipped. Once it is approved, check with `experiment-get` that the flag serves the branch, then close the test with `experiment-end` instead of shipping again.
