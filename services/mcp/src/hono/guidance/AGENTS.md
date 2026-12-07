# MCP guidance

A guidance rule adds one short notice to a tool result when a call matches the rule.
The engine in `engine.ts` evaluates the rules in `rules/` after each tool call.

## Where a fact goes

A fact about a tool has one home.
Decide the home before you write a rule, a description, or a response field.

| Home             | Holds                                     | Test                                                                                                                                              |
| ---------------- | ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| Tool description | How to form the call                      | You can write it without the arguments, the result, or the project. Defaults and match rules go here.                                             |
| Tool response    | What this result covers, as data          | It is true on every call, empty or not, and it holds no advice and names no other tool. The date range that a call searched goes here.            |
| Guidance rule    | What to check next in one specific state | It needs something the tool handler does not have: the session's earlier calls, project state from another endpoint, or the caller's tool roster. |

- **A guidance rule must not restate a tool description.**
  When agents ignore a description, change the description or the tool.
- **A guidance rule must not carry result data.**
  Add the field to the response in the product's API, also when another team owns that API.
- **A tool response must not hold advice.**
  "0 of 140 flags matched" is data. "Try `search`" is advice.

## What a notice says

- A notice states facts that the engine observed: the arguments of the call, the result, and project state that a lookup returned.
- A notice must not tell the agent to retry, and it must not guess a cause.
- A notice names a tool only when `requiresTool` lists it, so it never points at a tool the caller lacks.
  `requiresTool` takes tool names only: the engine checks each entry against the caller's tools, so a skill name there turns the rule off.
- A notice that names a skill also says what to do without it, because the engine cannot tell whether the caller has the skill.

## Pointing at another product

A notice that points the agent at a product the user did not ask for is a cross-sell.
The user gave their agent a task and trusted PostHog to help with it.
A notice that serves PostHog and not that task reads as an ad inside their agent.
It costs the user's trust, and it teaches agents to skip every notice, the useful ones too.
So a cross-sell rule must clear a higher bar than other rules:

- **It fires on evidence that the current task needs the other product**, such as the user's intent or an earlier call in the session.
  The use of a nearby tool alone is not evidence: a new cohort does not mean that the user wants to message it.
- **Its measurement shows that the trigger often leads to the promoted product**, from `$mcp_tool_call` events, before the rule ships.
- **It states what the other product does with this result.** It does not sell: no "try", no pricing, no praise.
- **It shows once per session**, with `maxPerSession: 1`, and `suppressIfCalled` lists the tools of the promoted product.
- **It ships as an experiment with a holdout and a guardrail.** Turn it off when the result is not clearly positive.

## How a rule runs

- Rules run in the order of `rules/index.ts`, and the first rule that matches takes the call.
- The feature flag in `flag` decides only whether the text is sent. A rule without `flag` always sends it.
  A matching call is stamped either way, with `mcp_guidance_rule` and `mcp_guidance_outcome` (`shown`, `flag_off`, `holdout`, `suppressed`, `no_consent`, or `already_shown`) on the `$mcp_tool_call` event.
  `flag_off` calls are the control group, and `holdout` calls are the control of an experiment rule.
- A rule with `oncePerUserDays` shows its notice once per user, across sessions, for that many days.
  A later call that would show it is stamped `already_shown` and gets no text.
- `condition` runs for every outcome, so it must not depend on the flag.
- All lookups of one evaluation in `product-state.ts` share one time budget, because the tool result waits for them.
  A lookup returns `undefined` when the answer is unknown, and a rule must stay silent then.
- `emptyResultRule` in `empty-result-rule.ts` builds a rule for a successful call with no rows.
  It skips later pages and, by default, projects with no events.
  `lib/empty-tool-result.ts` decides what counts as no rows.

## Adding a rule

This process is young. Change this section when the practice changes.

1. **Measure the case first**, from `$mcp_tool_call` events: how often it happens, and what agents do next.
   When agents take the result as the answer and move on, the result is expected and needs no rule.
2. **Decide the home of each fact** with the table above.
   Often the result is a description change or a response field, and no rule.
   When a description changes, put the evidence in the pull request: the call that agents make first, and the call that they correct it to.
   Use shares, not counts, because the repository is public.
3. **Put the rule in the file of the product that its notice points to**, `rules/<product>.ts`, also when another product's tool triggers it.
   Name it `<product>-<state>-to-<target>`, such as `replay-empty-to-range` or `replay-sql-to-vision`.
   A new product gets a new file, registered in `rules/index.ts`.
   Write the rules out, and share a helper only when it is obvious.
4. **Pick the flag.**
   A rule for an empty result uses `emptyResultRule`, which sets the shared flag `mcp-guidance-empty-states`.
   A rule with `experiment` is one arm of a placement experiment, and the schema makes it use its placement's area flag.
   Any other rule gets its own flag, so that it can roll out and be measured alone.
   Every rule starts behind a flag, so the `flag_off` callers give it a control group.
   `flag` is optional only so that a rule can become permanent: remove the flag after the rule's rollout has shown a clear result over time and the flag is at 100%.
   A rule without a flag is shown to every eligible caller and has no control group.
5. **Add a project-state lookup to `product-state.ts`** when the rule needs one, such as whether the project has sent any logs.
6. **Test each call shape** with a row in `tests/hono/guidance-<product>.test.ts`, including the shapes that must get no notice.
7. **Add the rule to the "MCP guidance rules" dashboard** in PostHog's own project, in a section for the product: calls stamped per day, calls by rule, one outcome that the notice can change, and one guardrail.
   Each tile compares `shown` with `flag_off`.
