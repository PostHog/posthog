---
name: designing-ui
description: >
  Critiques, audits and polishes PostHog UI against the platform UX standards,
  scoped to the current changeset, one screen, or one component.
  Use when asked to critique, audit, polish or review the design or UX of a PostHog screen, panel, dialog or component;
  before reporting a visible UI change done;
  or when unsure which standard covers layout, motion, accessibility, or what a surface should show.
  Holds the index of those standards, for LemonUI and quill alike.
  For wording use /writing-user-facing-copy; for file structure and component extraction use /writing-ui-components.
argument-hint: '[critique|audit|polish] [changes | screen <story or scene file> | component <file or folder>]'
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
- Add no helper text, intro line or tooltip by default. Generated UI over-explains, and people then have to remove it ([content-design.md](references/content-design.md) "Say less").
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
| Page structure              | You build a scene, add a section to one, or reach for a page-level grid or a custom layout                        | [references/page-structure.md](references/page-structure.md)                                                                                                                          |
| Layout and spacing          | You place, group or space elements, or a surface looks cluttered, flat or unbalanced                              | [references/layout.md](references/layout.md)                                                                                                                                          |
| Narrow scenes               | Always, for a surface a person reads                                                                              | [frontend/src/AGENTS.md](../../../frontend/src/AGENTS.md) Rule 6                                                                                                                      |
| Quill components and tokens | You pick a quill component or token, or migrate a Lemon call site                                                 | [design.md](../../../frontend/src/design.md) §2, §3, §5 and §7; [primitives/AGENTS.md](../../../packages/quill/packages/primitives/AGENTS.md) for depth                               |
| LemonUI                     | You build or change web app UI outside the flag                                                                   | [frontend/src/AGENTS.md](../../../frontend/src/AGENTS.md) Rule 1                                                                                                                      |
| States                      | A surface loads data, can fail, can be empty, or has a control some people cannot use                             | [design.md](../../../frontend/src/design.md) §4; [writing-ui-components](../writing-ui-components/SKILL.md) "Resolution states"                                                       |
| Visual craft                | You style anything a component does not style for you, or a surface looks generated                               | [anti-patterns.md](../writing-ui-components/references/anti-patterns.md) "The AI-slop component"                                                                                      |
| Motion                      | You add a transition, an animation or a loading indicator                                                         | [references/motion.md](references/motion.md)                                                                                                                                          |
| Accessibility               | You build a control, a form, a list people add to, or anything draggable                                          | [references/accessibility.md](references/accessibility.md); [design.md](../../../frontend/src/design.md) §8 for quill popups                                                          |
| First-run empty states      | A product scene has no data yet                                                                                   | [building-product-empty-states](../building-product-empty-states/SKILL.md)                                                                                                            |
| Scene actions               | You add a button or toggle to a scene header or panel                                                             | [scene-menu-bar](../scene-menu-bar/SKILL.md)                                                                                                                                          |
| Charts                      | You use `@posthog/quill-charts`                                                                                   | [working-with-charts](../working-with-charts/SKILL.md)                                                                                                                                |

## Tasks

Run a task with a scope: `/designing-ui critique screen frontend/src/scenes/cohorts/Cohorts.stories.tsx`.
When the user names no task, ask which one, because a critique and an audit only report while a polish changes code.

### Scope

Every task starts by running the scope script from the repository root, and works only from what it prints:

```sh
python3 .agents/skills/designing-ui/scripts/ui_scope.py changes
python3 .agents/skills/designing-ui/scripts/ui_scope.py screen <story or scene file>
python3 .agents/skills/designing-ui/scripts/ui_scope.py component <file or folder>
```

| Scope       | Covers                                                                    | Reports                                                                            |
| ----------- | ------------------------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| `changes`   | The UI files the branch changed against `master`, and their changed lines | Fails on changed lines. Problems elsewhere on the surface go under "Already there" |
| `screen`    | One page: a story or scene file, and what it imports from its own folder  | Every fail in the files in scope                                                   |
| `component` | One component or a folder of them, such as one section of a page          | Every fail in the files in scope                                                   |

- When the user names no scope and `changes` lists files, use `changes`. When it lists none, ask which screen or component.
- When the user names a surface in words, such as "the insight header", find its story or component file, and pass that file.
- Copy the script's "Files in scope" list into the report. Report on and change only those files.
  A file under "Used by the files above, outside the scope" is not reviewed. Name it only when a fail in scope comes from it.
- Render the stories the script lists. When it lists none, render the running app, or put the state under "Not checked".
- The script also runs the [CI rules](references/ci-rules.md) on the files in scope, and says "skipped" when semgrep is not available. Each of its lint findings is a fail.
- The script only reads files. It never changes the checkout.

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
- A scene or a flow: the running app, per [run-posthog](../run-posthog/SKILL.md).
- How much to render for a small change: [verifying-changes](../verifying-changes/SKILL.md).
- Check light and dark, and a narrow scene of about 520px.
- Batch the checks. Fix everything one look shows before you look again.
- Stop every Storybook or dev server you started for the check once you are done, and confirm its port is free. Remove any temporary launch config you added. Leave a server running only when the user asks to look at it.

## What CI blocks

Three semgrep rules block new UI defects in CI: raw colors, clickable `<div>`s and unnamed icon buttons. The pre-push preflight reports them as an advisory.
When one fails, read [ci-rules.md](references/ci-rules.md) for its fix, its listed exceptions, and when to ask instead of suppressing it.
Everything else in this skill is checked by a critique or a review, not by CI.

## Adding or changing a standard

- A rule lives in the one file its category row names. Never state it in two files; link instead.
- A critique ends with "Standards gaps". Each gap is a candidate rule for the file it names.
- A new category gets its own file in `references/` and a new row in the Standards table. Keep each file to one category, short enough to read in one pass.
- A rule a matcher can see belongs in a linter first, per [agent-automation.md](../../agent-automation.md). The category file then names the rule id.
- The platform UX team owns this skill. Ask in `#team-platform-ux` before you change a rule.
