# The `ab_test` step

The step's node and its edges follow the graph contract in the `building-workflows` skill's `references/graph-schema.md`.
This page adds what is specific to the A/B test step.

## A two-email test judged on a product goal

Add the step and its two branch edges in one `workflows-patch-graph` call.
Point the step before it at the new step with `replace_action_edges` (`{id, edges}`), and give each branch its own first step.
The graph the patch echoes back can leave out step inputs, so read the result with `workflows-get`.
The email nodes are ordinary `function_email` steps, built as `building-workflows` describes.

```json
{
  "id": "ab_subject",
  "name": "Subject line test",
  "type": "ab_test",
  "config": {
    "arms": [
      { "key": "control", "weight": 50 },
      { "key": "challenger", "weight": 50 }
    ],
    "metric": "conversion",
    "goal": {
      "events": [{ "filters": { "events": [{ "id": "upgraded_plan", "name": "upgraded_plan", "type": "events" }] } }],
      "filters": [],
      "window": "7d"
    }
  }
}
```

```json
[
  { "from": "ab_subject", "to": "email_current", "type": "branch", "index": 0 },
  { "from": "ab_subject", "to": "email_new", "type": "branch", "index": 1 }
]
```

- `index` 0 is control and `index` 1 the challenger, in the order of `arms`.
- The challenger's `key` is lowercase letters, digits, `-` and `_`. Its name shows nowhere once the test runs: the experiment calls it `test`.
- Check the goal event exists with `read-data-schema` before you use it.

## A holdout

The challenger gets `"holdout": true`, and its branch goes straight to an exit (or a wait, then an exit).

```json
{
  "arms": [
    { "key": "control", "weight": 90 },
    { "key": "holdout", "weight": 10, "holdout": true }
  ],
  "metric": "conversion",
  "goal": {
    "events": [{ "filters": { "events": [{ "id": "upgraded_plan", "name": "upgraded_plan", "type": "events" }] } }],
    "filters": [],
    "window": "14d"
  }
}
```

A small holdout keeps most people on the email, but takes longer to reach the 100 or 1,000 people a branch needs.
The experiment still lists bounces and complaints as secondary metrics, but the hourly check ignores them for a holdout, because it sends nothing.

## The goal

- One event or action, or a set of person properties. Not both, and not more than one event.
- A goal that matches every event is refused.
- `window` is how long after entering a person can still convert: `7d`, `12h`. At most `365d`. It defaults to `7d` here, not to the workflow conversion's 90 days. The experiment adds the longer branch's waits to it.
- A `clicks` test takes no goal.

## Refusals and their fixes

Saving checks the config. Publishing checks everything else, and refuses the whole publish when one step fails.

| Message starts with                                                                                   | Fix                                                                                                                   |
| ----------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| "A/B test steps aren't available for this project."                                                   | The project lacks the `workflows-ab-tests` flag. Nothing to fix over MCP.                                             |
| "An A/B test has exactly two arms" / "The first arm is 'control'" / "Arm weights must add up to 100." | Fix `arms` as above.                                                                                                  |
| "A workflow can have at most 5 A/B test steps."                                                       | Remove a test step.                                                                                                   |
| "A/B test '…' needs one 'branch' edge per arm"                                                        | Add the missing `branch` edge for the index it names, to a step.                                                      |
| "An A/B test step needs a trigger whose runs always have a person"                                    | Use an event trigger, a cohort, or a batch of persons.                                                                |
| "A conversion metric needs a goal" / "This goal matches every event."                                 | Give the goal an event, an action, or a property to match.                                                            |
| "An A/B test goal can have one event or action" / "…not both."                                        | Keep one event, or only properties.                                                                                   |
| "The holdout arm of '…' sends messages."                                                              | Remove every message and webhook step from the holdout branch.                                                        |
| "'…' measures link clicks, so one of its arms needs an email."                                        | Add an email to a branch, or switch to `conversion`.                                                                  |
| "An email in an arm of '…' has click tracking off."                                                   | Switch to `conversion`. Turn click tracking on only when the user approves that separately: it may be off on purpose. |
| "An A/B test is judged on engagement events."                                                         | Ask the user, then turn on `capture_workflows_engagement_events` as the skill's "Before you start" says.              |
| "Publishing an A/B test starts an experiment. Ask for edit access to experiments."                    | The user needs edit access to Experiments.                                                                            |
| "This test is running."                                                                               | The step is locked. Stop the test and add a new step to change it.                                                    |
