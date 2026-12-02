# Critique

A UX check of one surface: can a person do the task, and does it look and behave like the rest of PostHog?
Each check below passes or fails. A surface passes when every check passes.
Checking the code against each written rule is an [audit](audit.md), not a critique.

## Steps

1. **Pick the target.** One scene, panel, dialog, menu or flow. Name the main task a person comes to it for. If you cannot tell, ask once.
2. **Render it**, per "Look at the result" in [SKILL.md](../SKILL.md): default, loading, empty and error, a narrow scene of about 520px, and dark mode.
   A state with no story goes under "Not checked". Do not commit a story you wrote only to look.
3. **Use it.** Do the main task with the mouse, then with the keyboard only. Click a row, hover each tooltip and open each menu once.
4. **Run the checks.** Each one passes or fails. A fail needs evidence: a screenshot or a `file:line`.
5. **Report.**

## Checks

| #   | Check      | Passes when                                                                                                                                  | Rule                                                                                                                 |
| --- | ---------- | -------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| 1   | Clear      | A first-time user finds the main action without opening "More", a tooltip or an info icon. Menus and toolbars stay within the limits.        | [platform-ux.md](../../../../frontend/src/platform-ux.md)                                                            |
| 2   | Consistent | It uses LemonUI or quill components and existing PostHog patterns, and the same words the rest of PostHog uses.                              | [design.md](../../../../frontend/src/design.md), [frontend/src/AGENTS.md](../../../../frontend/src/AGENTS.md) Rule 1 |
| 3   | States     | Loading, empty, error, disabled (with a reason) and no-permission each show the right thing.                                                 | design.md §4                                                                                                         |
| 4   | Copy       | Every string says what happens or what to do next, and nothing is explained that the UI already makes clear.                                 | [content-design.md](content-design.md)                                                                               |
| 5   | Safe       | No click changes data by surprise. A destructive action asks to confirm, or can be undone.                                                   | content-design.md "Actions"                                                                                          |
| 6   | Holds up   | At about 520px nothing clips or scrolls sideways and the main action stays visible. Dark mode reads well. The keyboard reaches every action. | frontend/src/AGENTS.md Rule 6, design.md §8                                                                          |

## Report

1. **Result.** Pass or fail, and one sentence on why.
2. **Checks.** The six checks, each marked pass or fail.
3. **Fails.** For each one: where it is, what is wrong, the fix, and the rule it breaks. Mark a fail that stops someone from doing the main task as **blocking**, and list those first.
4. **Not checked.** States or widths you could not render, and why.
5. **Standards gaps.** Where a rule was missing or unclear for this surface, and the file it belongs in. Write "None" when there are none.

Keep the report in the conversation. Do not commit it.
A critique changes no code. When it fails, offer a [polish](polish.md).

## Handoff mode

Root `AGENTS.md` asks for a critique of every visible UI change before you report the work done.
For that check, critique your own change:

- The target is the surface your diff changed.
- Fix every fail in your diff, then render again.
- When you cannot fix a fail, put it in the PR description with the reason.
