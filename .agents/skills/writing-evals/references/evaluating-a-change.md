# Evaluating a change against a baseline

Use this when a change alters what an agent reads or does: a skill, a tool description, the MCP server instructions, or a tool hook.
Unit tests show that the code works. Only an eval run shows whether agents behave differently because of it.

## Pick a baseline

- The baseline is the ref you compare the change with. Master is the default. Any other ref works too, such as the base of a stack, the PR below the one under test, or an earlier run you kept.
- Run the baseline with the same cases, scorers and trial count as the change. Scores from different scorer versions don't compare, and an earlier run only serves as a baseline when both of those match.
- Each run records its `git_sha` and `git_dirty`, so note the run ID next to the commit it measured.
- When the change also edits the suite or its scorers, run the baseline with those eval files applied on top. Both sides then run the same cases with the same scorers.

## Run the change on and off

- For a change behind a feature flag, run two arms with `EVAL_MCP_FLAG_OVERRIDES`: one with the flag on, one with it off.
  The eval MCP server reads every flag it isn't given as false, so set the other flags the run needs in the same object.
- The off arm should match the baseline. A difference there means part of the change reaches users with the flag off.
- A skill behind a flag needs `--skill-delivery exec`. The default bundled delivery copies every skill in the checkout into the sandbox, whatever its flag says.

```bash
EVAL_MCP_FLAG_OVERRIDES='{"my-launch-flag": true}' hogli evals '<suite>' --skill-delivery exec --trials 3
EVAL_MCP_FLAG_OVERRIDES='{"my-launch-flag": false}' hogli evals '<suite>' --skill-delivery exec --trials 3
```

## Choose cases and trials

Pick one trial count for a comparison, and run the baseline and every arm at that count.

- For a quick read on one PR, run the cases the change can affect at 3 trials per case.
- Before a rollout, or before the last PR of a stack merges, run the whole suite at 5 trials per case, with the flag on and off.
- pass^N and pass@N depend on N. At 80% success per trial, pass^3 is about 51% and pass^5 about 33%, with no change in the agent. Compare them only between runs with the same N.

## Stacked PRs

Put the eval suite in the last PR of the stack. It lands with the code it measures, and every layer below runs the same suite with the same scorers.

- To score a layer, check out that layer in a scratch checkout, copy in every eval file the stack adds or changes from its top branch, run, then reset.
- The baseline is the base of the stack, usually master, with the same eval files copied in.
- When the suite already sits lower in the stack, or your eval checkout carries local setup you don't want to repeat, keep each PR's diff as a patch instead. Apply the patches up to the PR under test, run, then revert them in reverse order. Rebuild a PR's patch whenever the PR changes.

Either way, check before each run that the tree matches its clean state: `git status`, plus a byte comparison of any eval files you keep modified on purpose. Stop when it doesn't match, because a file left behind silently changes the next run.
To run several layers at the same time, give each run its own devbox, as [running evals](running-evals.md#running-on-a-devbox) describes. One machine runs one harness.

## Read the results

- Each scorer line prints the mean with a 95% interval clustered by case, and with `--trials N` it adds pass^N, pass@N and the flaky case count. These describe one run.
- To compare two runs, judge the difference between them, not whether their intervals overlap. Two intervals can overlap while the difference between them is clear, because the same cases ran on both sides.
- The harness doesn't compute that difference, and `--compare` lists model arms side by side without it. Pair the runs by case yourself. Set `EXPORT_EVAL_RESULTS=1`, which writes `case_results.jsonl` with one row per case and trial into each run's log directory. Take each case's mean in both runs and look at the per-case differences, such as their mean and how far they spread across cases. With only a handful of cases, treat a small difference as unresolved.
- The same setting writes one summary per experiment to `eval_results.jsonl`. Build PR tables from those files instead of parsing summary text.
- Split the scorers into two groups before you look at the numbers:
  - Must pass: what the agent must never get wrong, such as creating what it was asked for, or changing nothing without asking. Hold the change on any drop against the baseline here.
  - Guidance: what the change sets out to improve. Track these against a target, such as 80% over 5 trials per case.
- Read the transcript of every miss and give it one label:
  - Scorer: the scorer read the wrong message, turn or tool call. Fix the scorer.
  - Skill: the same gap shows up in 2 or more runs. Fix the skill or the description.
  - Fair call: the agent made a reasonable choice the scorer doesn't allow. Say so in the PR.
- Count the runs where the agent never loaded the skill on their own. Those runs behave like the baseline, so their misses point at skill discovery, not at the skill's text.

## Change a scorer

- Any change to how a scorer scores publishes a new version of it and pins the new version ID in the suite's `offline_config.py`. That includes a judge prompt, which message a judge reads, and when a scorer skips. Earlier results keep their version, so old and new scores never mix. The [reporting guide](../../../../docs/internal/ai-offline-evaluation-reporting.md) covers how versions work.
- To update numbers from earlier runs, rescore their saved logs instead of running the agents again.
- Rescore only the scorers and trials the change affects. A judge gives different answers on repeated calls, so calling it again on an unchanged input moves the score for no reason. Keep the stored score wherever the new rule reads the same input.
- Say in the PR which rows were rescored, and with which version.

## Multi-turn cases

A case with `followups` runs several turns in one agent session. Set `MULTI_TURN_CASES = True` in the module. Selecting it triples the case timeout for every case in the run, not only its own. Scorers get `output["turn_logs"]`, one log slice per turn, and `output["turn_prompts"]`.

- Decide which turn each judge reads. An agent can act earlier than the case expects, for example creating something while it asks its setup questions. A judge that reads only the turn with the action then misses a closing question that came one turn later.
- When a follow-up is an instruction, such as "turn it on tomorrow at 9:00", the reply reports what the user asked for. A judge that grades what the agent offered should not read that reply.
- A judge that grades whether the agent asked before it acted needs only what came before the action. Cut the turn at the first successful call that performs the action, or pass the ordered tool chain from `products.posthog_ai.eval_harness.tool_chain`. Otherwise "acted, then asked" reads as "asked".
- Keep one judge call per score. Choose or combine the messages in `_prepare`. Calling the judge a second time after a fail grades the best of two and raises pass rates.
