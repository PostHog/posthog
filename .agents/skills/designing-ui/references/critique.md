# Critique

A UX check of one surface: can a person do the task, and does it look and behave like the rest of PostHog?
Each check below passes or fails. A surface passes when every check passes.
Checking the code against each written rule is an [audit](audit.md), not a critique.

## Steps

1. **Get the scope.** Run the scope script, per "Scope" in [SKILL.md](../SKILL.md). Name the main task a person comes to the surface for. If you cannot tell, ask once.
2. **Render it**, from the stories the script lists, per "Look at the result" in SKILL.md, in the default, loading, empty and error states.
   For a `component` scope, look only at that part of the page, but judge it in the page around it.
   A state with no story goes under "Not checked", unless you judge it from the code (step 5).
3. **Give it worst-case data.** Tidy demo data hides most breaks. Render the surface again with the hardest values a real person could produce:
   the longest name the field accepts, an email or a URL with no spaces, a count of 0 and of 1, a missing optional field, and every status the list can show.
   Use plausible values, never random characters. Put them in through the story's mock or args, not by editing the component. Do not commit a story you wrote only for this.
4. **Use it.** Do the main task with the mouse, then with the keyboard only. Click a row, hover each tooltip and open each menu once.
5. **Run the checks.** Each one passes or fails. A fail needs a `file:line` in scope, and a screenshot when it shows on screen.
   A state no story reaches, such as a failed load, can fail from the code alone. Mark that fail "from code".
6. **Report.**

## Checks

| #   | Check      | Passes when                                                                                                                                                                                                                                             | Rule                                                                                                                                                         |
| --- | ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 1   | Clear      | A first-time user finds the main action without opening "More", a tooltip or an info icon. Menus and toolbars stay within the limits. What people use most comes first, and secondary content such as metrics or help does not push the main task down. | [platform-ux.md](../../../../frontend/src/platform-ux.md), [layout.md](layout.md) "Reading order"                                                            |
| 2   | Consistent | It uses LemonUI or quill components and existing PostHog patterns, and the same words the rest of PostHog uses. A scene uses the page skeleton, and its structure matches a comparable scene.                                                           | [design.md](../../../../frontend/src/design.md), [frontend/src/AGENTS.md](../../../../frontend/src/AGENTS.md) Rule 1, [page-structure.md](page-structure.md) |
| 3   | States     | Loading, empty, error, disabled (with a reason) and no-permission each show the right thing.                                                                                                                                                            | design.md §4                                                                                                                                                 |
| 4   | Copy       | Every string says what happens or what to do next, and nothing is explained that the UI already makes clear.                                                                                                                                            | [content-design.md](content-design.md)                                                                                                                       |
| 5   | Safe       | No click changes data by surprise. A destructive action asks to confirm, or can be undone.                                                                                                                                                              | content-design.md "Actions"                                                                                                                                  |
| 6   | Holds up   | At about 520px, and with worst-case data, nothing clips or scrolls sideways and the main action stays visible. In light and in dark mode, no text is below 3:1 against its background. The keyboard reaches every action.                               | frontend/src/AGENTS.md Rule 6, [accessibility.md](accessibility.md)                                                                                          |

## Report

1. **Scope.** The scope and target, and the "Files in scope" list the script printed.
2. **Result.** Pass or fail, and one sentence on why.
3. **Checks.** The six checks, each marked pass or fail.
4. **Fails.** For each one: where it is, what is wrong, the fix, and the rule it breaks. Mark a fail that stops someone from doing the main task as **blocking**, and list those first.
5. **Already there.** In a `changes` scope only: problems on the surface that the diff did not cause, one line each. They do not make the result fail.
6. **Not checked.** States or widths you could not render, and why.
7. **Standards gaps.** Where a rule was missing or unclear for this surface, and the file it belongs in. Write "None" when there are none.

Keep the report in the conversation. Do not commit it.
A critique changes no code. When it fails, offer a [polish](polish.md).

## Handoff mode

The "Build or change UI" task in [SKILL.md](../SKILL.md) ends with a critique of your own change:

- The scope is `changes`.
- Scale the check to the diff, per [verifying-changes](../../verifying-changes/SKILL.md). A label change needs the Copy check on the rendered string, not every state and width.
- Fix every fail in your diff, then render again.
- When you cannot fix a fail, put it in the PR description with the reason.
