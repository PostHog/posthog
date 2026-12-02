# Audit

A check of a UI diff, or of one surface, against PostHog's written standards.
Each finding cites the rule it breaks.
Judging whether the design works for the task is a [critique](critique.md), not an audit.
An audit reports and edits nothing.

## 1. Collect the target

- Run the scope script, per "Scope" in [SKILL.md](../SKILL.md). Check only the files it lists. In a `changes` scope, check only the changed lines.
- Note the library of each file (quill or LemonUI) before you check it.
  The quill-only rules in design.md do not apply to LemonUI code.

## 2. Run the mechanical scan

These searches find candidates, not verdicts.
Read each hit in context before you report it.
Run them on the changed lines of a diff, or on the surface's files.
A row tagged `[lint: <id>]` is a semgrep rule that blocks new findings in CI. Run it with `semgrep --config .semgrep/rules/devex/<id>.yaml <paths>`.

| Look for                                      | Search                                                                        | Rule                                                                           |
| --------------------------------------------- | ----------------------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| Raw colors                                    | `[lint: ui-color-must-use-a-token]`                                           | design.md §2 "Never"; anti-patterns.md "Hardcoded colors"                      |
| Arbitrary Tailwind values                     | `-\[[0-9.]+(px\|rem)\]`                                                       | design.md §2 "Never"; anti-patterns.md "Unjustified arbitrary Tailwind values" |
| Em-dashes or en-dashes in visible strings     | `—`, `–`                                                                      | writing-user-facing-copy "No em-dashes"                                        |
| An icon-only button with no name              | `[lint: ui-icon-button-needs-a-name]`                                         | content-design.md "Say less"                                                   |
| Title Case labels                             | read every new string                                                         | writing-user-facing-copy "Voice"                                               |
| New tooltips, help text and intro lines       | `tooltip=`, `<Tooltip`, `FieldDescription`, `help=`, a `Text` under a heading | content-design.md "Say less"                                                   |
| Clickable non-buttons                         | `[lint: ui-click-handler-needs-a-button]`                                     | anti-patterns.md "`onClick` on a `<div>`"                                      |
| Motion without a reduced-motion variant       | `animate-`, `transition`, `@keyframes`                                        | [motion.md](motion.md)                                                         |
| A disabled control without a reason           | `disabled=` without `disabledReason`                                          | design.md §3 "Buttons"                                                         |
| Gradient, glow or blur decoration             | `bg-gradient`, `bg-clip-text`, `backdrop-blur`, `shadow-[`                    | anti-patterns.md "The AI-slop component"                                       |
| `IconPlusSmall` in quill code                 | `IconPlusSmall`                                                               | design.md §5                                                                   |
| Lemon and quill mixed inside one component    | imports from both `lib/lemon-ui` and `@posthog/quill`                         | frontend/src/AGENTS.md Rule 1                                                  |
| A raw date or time                            | `.fromNow(`, `.format(` on a date value                                       | frontend/src/AGENTS.md Rule 1 (`TZLabel`)                                      |
| A new interactive element without `data-attr` | new `<Button`, `<LemonButton` without `data-attr`                             | writing-ui-components "Visual discipline"                                      |

## 3. Walk the standards

For each row in the Standards table of [SKILL.md](../SKILL.md) that the target touches, open its home and check the target against each rule in it.
Also read the "Review before handoff" lists in [design.md](../../../../frontend/src/design.md) §9 and [platform-ux.md](../../../../frontend/src/platform-ux.md), and check each item.
Render what a rule can only show at runtime, such as a menu's chosen state or a dialog at 390px, per "Look at the result" in SKILL.md.

## 4. Report

1. **Scope.** The scope and target, the "Files in scope" list the script printed, and the library of each file.
2. **Fails.** A table, with fails that block the main task first: `file:line`, what is wrong, the fix, and the rule it breaks as a link.
3. **Checked and clean.** The standards rows you checked and found no problem in, so the reader knows what the audit covered.
4. **Not checked.** What you could not verify, and why: for example, the story would not render.

When the same mechanical finding shows up in many audits, propose a semgrep rule for it in the report, per [agent-automation.md](../../../agent-automation.md).
