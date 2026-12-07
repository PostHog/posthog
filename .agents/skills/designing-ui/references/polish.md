# Polish

The fix pass before a surface ships.
Polish refines the design that is there.
It does not swap in a new one: when the concept itself is wrong, say so and stop, and let the owner decide on a redesign.

## 1. Get the findings

- Use the findings of a [critique](critique.md) or an [audit](audit.md) from this conversation.
- When there are none, run an audit first, and a critique if the task is about how the surface works for people.
  Show the findings before you change code.

## 2. Find the cause of each finding

Fix each finding at the narrowest level that removes its cause.

| Cause                                                     | Fix                                                                  |
| --------------------------------------------------------- | -------------------------------------------------------------------- |
| A component or token exists, and the code does not use it | Replace the hand-built markup or the raw value with it               |
| A one-off that a shared PostHog pattern already covers    | Model it on the compliant precedent                                  |
| A local defect                                            | Fix it in place                                                      |
| The design system lacks something the surface needs       | Stop and report it. A change to quill or LemonUI needs design review |
| The flow or hierarchy differs from comparable surfaces    | Stop and report it. That is a redesign question for the owner        |

When long or missing data breaks a layout, the cause is usually one of these:

| What you see                                                       | Fix                                                         |
| ------------------------------------------------------------------ | ----------------------------------------------------------- |
| A long value pushes its neighbor off the row, or will not truncate | `min-w-0` on the element that holds the text                |
| An icon, an avatar or a badge is squashed                          | `shrink-0` on it                                            |
| An email or a URL runs past the edge                               | `wrap-anywhere` on it, because it has no spaces to break at |
| A badge or a button label wraps onto two lines                     | `whitespace-nowrap` and `shrink-0` on it                    |
| Numbers shift sideways as they change, or columns misalign         | `tabular-nums`                                              |

## 3. Fix in this order

1. Broken or blocked tasks, misleading state, and paths a keyboard or screen reader user cannot finish.
2. Missing states: loading, empty, error, disabled with a reason, no permission.
3. What the surface shows, and its hierarchy and layout.
4. Copy.
5. Visual details and motion.
6. Cleanup: dead classes, duplicated class strings, scratch stories.

Bring the whole surface to the same level. Do not perfect one corner and leave the rest.

## 4. Stay inside the lines

- Behavior stays the same unless a finding says it is wrong.
- `data-attr` values, event names and other wire strings stay frozen ([writing-ui-components](../../writing-ui-components/SKILL.md) "Naming and vocabulary").
- On a quill branch behind `today-rail-nav`, the flag-off LemonUI branch stays unchanged ([design.md](../../../../frontend/src/design.md) §7).
- Touch only the files in scope, per "Scope" in [SKILL.md](../SKILL.md). In a `changes` scope, fix the fails, not the "Already there" list.
  When a neighbor breaks a rule, note it for the PR description instead of fixing it ([platform-ux.md](../../../../frontend/src/platform-ux.md), "When to read this").
- A copy change follows [writing-user-facing-copy](../../writing-user-facing-copy/SKILL.md).
  Ask before you change a factual claim or a term the product uses elsewhere.

## 5. Verify

- Render the surface again, per "Look at the result" in [SKILL.md](../SKILL.md), in every state you changed.
- Rerun the mechanical scan from [audit.md](audit.md) on the files you touched.
- Run lint and types at the cadence in [frontend/src/AGENTS.md](../../../../frontend/src/AGENTS.md).

## 6. Report

List each finding as fixed, partly fixed or left, with the reason for anything left.
Attach a before and after screenshot for each visual change.
