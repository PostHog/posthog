---
name: designing-ui
description: >
  Index of PostHog's UI design standards, plus the procedures to critique, audit and polish a surface.
  Use when deciding how a screen, panel, menu, form or component should look, read or behave;
  when asked to critique, audit, polish, clean up or review the design or UX of PostHog UI;
  or when unsure which standard covers a design question.
  Routes to one small file per category: content design (labels, tooltips, errors, empty states),
  what a surface shows (progressive disclosure), layout and spacing, quill components and tokens, LemonUI,
  states, visual craft and AI-slop tells, motion, and accessibility.
  Applies to LemonUI and quill alike.
  For file structure and component extraction use /writing-ui-components; for voice and word choice use /writing-user-facing-copy.
argument-hint: '[critique|audit|polish] [target]'
---

# Designing UI

This skill is the index for PostHog's UI design standards.
Each standard has one home.
The tables below say which file holds it and when to read it.
Read only the rows your task touches.

## Before you start

- Find the surface's library.
  UI behind the `today-rail-nav` flag, MCP apps and PostHog Desktop use quill.
  The rest of the web app uses LemonUI.
  The rule is in [.agents/code-style.md](../../code-style.md) ("Frontend").
- PostHog is a tool people work in.
  Every surface serves a task: scan, compare, configure, decide.
  Clarity and consistency outrank expression, and a surface that looks like the rest of PostHog is right by default.
- When two standards disagree:
  [platform-ux.md](../../../frontend/src/platform-ux.md) decides what a surface shows and when,
  [design.md](../../../frontend/src/design.md) decides how quill renders it,
  and a quill package guide comes after design.md.
  design.md §1 gives the priority order inside one surface.

## Standards

| Category                    | Read when                                                                                                         | Home                                                                                                                                                                                  |
| --------------------------- | ----------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Content design              | You write or change any visible string: a label, button, tooltip, helper text, error, empty state or confirmation | [references/content-design.md](references/content-design.md) for what each string must do; [writing-user-facing-copy](../writing-user-facing-copy/SKILL.md) for voice and word choice |
| What a surface shows        | You add an action, menu item, field, filter or column, or a task asks you to simplify a surface                   | [platform-ux.md](../../../frontend/src/platform-ux.md)                                                                                                                                |
| Layout and spacing          | You place, group or space elements, or a surface looks cluttered, flat or unbalanced                              | [references/layout.md](references/layout.md)                                                                                                                                          |
| Narrow scenes               | Always, for a surface a person reads                                                                              | [frontend/src/AGENTS.md](../../../frontend/src/AGENTS.md) Rule 6                                                                                                                      |
| Quill components and tokens | You pick a quill component or token, or migrate a Lemon call site                                                 | [design.md](../../../frontend/src/design.md) §2, §3, §5 and §7; [primitives/AGENTS.md](../../../packages/quill/packages/primitives/AGENTS.md) for depth                               |
| LemonUI                     | You build or change web app UI outside the flag                                                                   | [frontend/src/AGENTS.md](../../../frontend/src/AGENTS.md) Rule 1                                                                                                                      |
| States                      | A surface loads data, can fail, can be empty, or has a control some people cannot use                             | [design.md](../../../frontend/src/design.md) §4; [writing-ui-components](../writing-ui-components/SKILL.md) "Resolution states"                                                       |
| Visual craft                | You style anything a component does not style for you, or a surface looks generated                               | [anti-patterns.md](../writing-ui-components/references/anti-patterns.md) "The AI-slop component"                                                                                      |
| Motion                      | You add a transition, an animation or a loading indicator                                                         | [references/motion.md](references/motion.md)                                                                                                                                          |
| Accessibility               | You build a control, a popup or a form                                                                            | [design.md](../../../frontend/src/design.md) §8; [writing-ui-components](../writing-ui-components/SKILL.md) "Visual discipline"                                                       |
| First-run empty states      | A product scene has no data yet                                                                                   | [building-product-empty-states](../building-product-empty-states/SKILL.md)                                                                                                            |
| Scene actions               | You add a button or toggle to a scene header or panel                                                             | [scene-menu-bar](../scene-menu-bar/SKILL.md)                                                                                                                                          |
| Charts                      | You use `@posthog/quill-charts`                                                                                   | [working-with-charts](../working-with-charts/SKILL.md)                                                                                                                                |

## Tasks

Run a task with a target: `/designing-ui critique the insight header`.
A narrow target, such as one panel or one dialog, gets a closer review than a whole scene.
When the user names no task, ask which one. Do not pick one for them.

| Task               | The user asks to …                                               | Procedure                                                                                                         |
| ------------------ | ---------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| Build or change UI | add, build, change or redesign a surface                         | Read the rows above that apply, then [Look at the result](#look-at-the-result) and run a critique in handoff mode |
| Critique           | critique a surface, review its UX, say what is wrong with it     | [references/critique.md](references/critique.md). Reports only, except in handoff mode                            |
| Audit              | audit a surface or a UI diff, check it against PostHog standards | [references/audit.md](references/audit.md). Reports only, edits nothing                                           |
| Polish             | polish, clean up or tighten a surface before it ships            | [references/polish.md](references/polish.md). Fixes findings inside the incumbent design                          |

## Look at the result

Reading the code does not confirm a visual change.
Render the surface before you report on it or call it done.

- A component or a state: a Storybook story, per [working-with-storybook](../working-with-storybook/SKILL.md).
- A scene or a flow: the running app, per [qa-frontend](../qa-frontend/SKILL.md).
- Check light and dark, and a narrow scene of about 520px.
- Batch the checks. Fix everything one look shows before you look again.
- Stop every Storybook or dev server you started for the check once you are done, and confirm its port is free. Remove any temporary launch config you added. Leave a server running only when the user asks to look at it.

## What CI blocks

Three semgrep rules in `.semgrep/rules/devex/` fail a PR that adds a new finding. Findings already on `master` do not fail it.

| Rule id                           | Blocks                                             |
| --------------------------------- | -------------------------------------------------- |
| `ui-color-must-use-a-token`       | A raw color in a class name or an inline style     |
| `ui-click-handler-needs-a-button` | `onClick` on a `<div>` or `<span>`                 |
| `ui-icon-button-needs-a-name`     | An icon-only button with no tooltip, label or text |

The pre-push preflight runs them too. Everything else in this skill is checked by a critique or a review, not by CI.

When one fails, read [ci-rules.md](references/ci-rules.md): why each rule exists, its fix, its listed exceptions, and when to ask instead of suppressing it.

## Adding or changing a standard

- A rule lives in the one file its category row names. Never state it in two files; link instead.
- A critique ends with "Standards gaps". Each gap is a candidate rule for the file it names.
- A new category gets its own file in `references/` and a new row in the Standards table. Keep each file to one category, short enough to read in one pass.
- A rule a matcher can see belongs in a linter first, per [agent-automation.md](../../agent-automation.md). The category file then names the rule id.
- The platform UX team owns this skill. Ask in `#team-platform-ux` before you change a rule.
