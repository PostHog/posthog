# Evaluating a change against master

Use this when a change alters what an agent reads or does: a skill, a tool description, the MCP server instructions, or a tool hook.
Unit tests show that the code works. Only an eval run shows whether agents behave differently because of it.

## Start with a baseline on master

- Run the suite on master with the same cases and scorers you will use for the change. Scores from different scorer versions don't compare.
- Give the baseline 5 trials per case. Each run records its `git_sha` and `git_dirty`, so note the run ID next to the commit it measured.
- When the change also edits the suite or its scorers, apply only those eval files to master for the baseline. Both sides then run the same cases with the same scorers.

## Run the change on and off

- For a change behind a feature flag, run two arms with `EVAL_MCP_FLAG_OVERRIDES`: one with the flag on, one with it off.
  The eval MCP server reads every flag it isn't given as false, so set the other flags the run needs in the same object.
- The off arm should match the master baseline. A difference there means part of the change reaches users with the flag off.
- A skill behind a flag needs `--skill-delivery exec`. The default bundled delivery copies every skill in the checkout into the sandbox, whatever its flag says.

```bash
EVAL_MCP_FLAG_OVERRIDES='{"my-launch-flag": true}' hogli evals '<suite>' --skill-delivery exec --trials 3
EVAL_MCP_FLAG_OVERRIDES='{"my-launch-flag": false}' hogli evals '<suite>' --skill-delivery exec --trials 3
```

## Choose cases and trials

- For each PR, run the cases the change can affect, at 3 trials per case.
- Before a rollout, or before the last PR of a stack merges, run the whole suite at 5 trials per case, with the flag on and off.
- 3 trials can't tell 2 of 3 from 3 of 3. Read the intervals described below before you call a change.

## Stacked PRs

- One checkout can serve a whole stack. Keep each PR's diff as a patch, apply the patches up to the PR under test, run, then revert them in reverse order.
- Before each run, check that the tree matches its clean state: `git status`, plus a byte comparison of any eval files you keep modified on purpose. Stop when it doesn't match. A patch left applied silently changes the next run.
- Rebuild a PR's patch whenever the PR changes.
- To run several PRs at the same time, give each run its own devbox, as [running evals](running-evals.md#running-on-a-devbox) describes. One machine runs one harness.

## Read the results

- Each scorer line prints a 95% confidence interval clustered by case, and with `--trials N` it adds pass^N, pass@N and the flaky case count. Compare arms with those, not with raw pass counts. Overlapping intervals mean the run can't tell the arms apart.
- `EXPORT_EVAL_RESULTS=1` writes one JSON summary per experiment to `eval_results.jsonl`. Build PR tables from it instead of parsing summary files.
- Split the scorers into two groups before you look at the numbers:
  - Must pass: what the agent must never get wrong, such as creating what it was asked for, or changing nothing without asking. Hold the change on any drop against master here.
  - Guidance: what the change sets out to improve. Track these against a target, such as 80% over 5 trials per case.
- Read the transcript of every miss and give it one label:
  - Scorer: the scorer read the wrong message, turn or tool call. Fix the scorer.
  - Skill: the same gap shows up in 2 or more runs. Fix the skill or the description.
  - Fair call: the agent made a reasonable choice the scorer doesn't allow. Say so in the PR.
- Count the runs where the agent never loaded the skill on their own. Those runs behave like master, so their misses point at skill discovery, not at the skill's text.

## Change a scorer

- Any change to how a scorer scores publishes a new version of it and pins the new version ID in the suite's `offline_config.py`. That includes a judge prompt, which message a judge reads, and when a scorer skips. Earlier results keep their version, so old and new scores never mix. The [reporting guide](../../../../docs/internal/ai-offline-evaluation-reporting.md) covers how versions work.
- To update numbers from earlier runs, rescore their saved logs instead of running the agents again.
- Rescore only the scorers and trials the change affects. A judge gives different answers on repeated calls, so calling it again on an unchanged input moves the score for no reason. Keep the stored score wherever the new rule reads the same input.
- Say in the PR which rows were rescored, and with which version.

## Multi-turn cases

A case with `followups` runs several turns in one agent session. Set `MULTI_TURN_CASES = True` in the module, which triples the case timeout. Scorers get `output["turn_logs"]`, one log slice per turn, and `output["turn_prompts"]`.

- Decide which turn each judge reads. An agent can act earlier than the case expects, for example creating something while it asks its setup questions. A judge that reads only the turn with the action then misses a closing question that came one turn later.
- When a follow-up is an instruction, such as "turn it on tomorrow at 9:00", the reply reports what the user asked for. A judge that grades what the agent offered should not read that reply.
- A judge that grades whether the agent asked before it acted needs only what came before the action. Cut the turn at the first successful call that performs the action, or pass the ordered tool chain from `products.posthog_ai.eval_harness.tool_chain`. Otherwise "acted, then asked" reads as "asked".
- Keep one judge call per score. Choose or combine the messages in `_prepare`. Calling the judge a second time after a fail grades the best of two and raises pass rates.
