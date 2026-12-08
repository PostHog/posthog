---
name: ab-testing-broadcasts
metadata:
  audience: customer
  feature_flag: workflows-ab-tests
description: 'Sets up an A/B test on a PostHog broadcast email and reads its results over MCP: two versions of the email, the metric (link clicks or a goal), the deadline, and the choice between a 50/50 split and a pilot that sends the winner to the rest of the audience. Use when asked to test two subject lines, two versions of a broadcast or a campaign email, to send the better version to most of a list, or how a broadcast A/B test is doing and which version won.'
---

# A/B testing broadcasts

A broadcast A/B test sends variant A and variant B of one email to parts of the audience and compares them.
Most bad test reports call a winner from too little data, so this skill sets the test up to match the audience size and reports the plain verdict the API returns.

## Pick the mode before you write anything

- **split** (the default): each variant goes to half the audience. Nothing is held back, and nobody picks a winner for the user. Use it for any audience size.
- **pilot**: each variant goes to 10% of the audience. At the deadline the other 80% get variant B when it has a 90% or better chance to beat variant A, and variant A otherwise.

A pilot only works when each 10% group can reach about 100 link clicks or goal conversions by the deadline.
Most broadcast audiences are too small for that, so suggest split unless the estimate says otherwise.

## Set it up

1. Draft the broadcast with `posthog:broadcasts-create` in the A/B test shape. Start both emails from the same copy, then change only what the user wants to test, so the result says something about that one change.
2. Choose the metric with the user. Link clicks need link click tracking on in both variants. A goal needs an event or action that happens after the email, in the shape of the broadcast's conversion goal. Either way, the send needs email engagement capture on in the project's workflows settings.
3. Leave `deadline_hours` at its default (4 for clicks, 24 for a goal) unless the user has a reason. The clock starts when the pilot finishes sending, and most clicks arrive later than people expect.
4. For a pilot, call `posthog:broadcasts-ab-test-estimate` on the saved broadcast. Below `required_outcomes_per_arm`, tell the user the numbers and offer split or a later deadline. The send refuses a pilot under the bar anyway.
5. Refine each variant with `posthog:workflows-patch-action-email`, by the step id of that variant's email.

The A/B test shape has five nodes:

- the trigger, joined to the ab_test step by a `continue` edge
- an `ab_test` step with id `ab_test_node` and config `{arms: [{key: 'control', weight: 50}, {key: 'test', weight: 50}], metric, mode, deadline_hours}`, where metric is `clicks` or `conversion` with a `goal`
- variant A as the `function_email` step `email_1`, on the ab_test step's `branch` edge with index 0
- variant B as the `function_email` step `email_2`, on its `branch` edge with index 1
- the exit, joined from each email by a `continue` edge

The broadcast stays a draft. The user reviews it and sends or schedules it from the broadcast editor. A test can only be scheduled to send once, not on a repeat.

## Read the results

1. List the broadcast's sends with `posthog:workflows-list-batch-jobs` and take the send's `id`.
2. Call `posthog:broadcasts-ab-test-results` with the broadcast id and that send id.
3. Report each variant's people and rate, variant B's lift, its chance to win, and the `verdict` sentence as given. For a pilot, also give the deadline and, once decided, which variant the rest of the audience gets and why. Say it went out only when `released_at` is set.

Rules for the report:

- Quote the verdict. Don't call a variant the winner when the verdict doesn't.
- When `control` and `test` are null, the results couldn't be read. Quote the verdict and give no numbers.
- A rate is a share of the people in that variant who clicked or converted. Say which metric it is.
- Results build for hours after a send. For a send that is minutes old, say it is too early and give the deadline or a time to check back.
- A pilot's results freeze at the deadline. Later clicks don't change the decision.
- To read clicks per link or opens per variant, use the `measuring-email-performance` skill.
