# CI rules

Three semgrep rules in `.semgrep/rules/devex/` block UI code that is broken for some people, whatever the design.
They are not taste. Each one catches a defect a reviewer would never accept without a written reason.

- They run on `frontend/src` and `products/*/frontend`, and skip stories and tests.
- A PR fails only on a finding it adds. Findings already on `master` do not fail it.
- The pre-push preflight (`hogli ci:preflight`) runs them before CI does.

Run one locally:

```sh
semgrep --config .semgrep/rules/devex/<rule-id>.yaml <paths>
```

## When a rule fails

Work down this list and stop at the first step that fits.

1. **Fix it.** Each rule below has the fix. This is the answer almost every time.
2. **Suppress a listed exception.** When the code matches an exception the rule lists below, suppress that one finding at the call site, with the rule id and the reason:

   ```tsx
   {
     /* nosemgrep: ui-click-handler-needs-a-button -- canvas hit area; the toolbar handles the keyboard */
   }
   ;<div className="hit-area" onClick={select} />
   ```

   Put the comment on the line directly above the line the finding starts on. Outside JSX, use `// nosemgrep: <rule-id> -- <reason>`.
   Name each suppression in the PR description.

3. **Ask.** When you think the rule is wrong for your case and the case is not a listed exception, ask in `#team-platform-ux` before you suppress it. Link the finding.
   An agent stops here and tells the person it works for. An agent never suppresses a finding that is not a listed exception.
4. **Never silence the rule.** Do not edit the rule, lower its severity, add a path exclude, or add a `nosemgrep` with no reason to make a PR pass.

A moved or renamed file makes its old findings look new to CI.
Fix them in the move when the fix is small. Otherwise suppress each one with the reason "existing finding, moved from `<old path>`".

## `ui-color-must-use-a-token`

**Fails on:** a raw hex, `rgb()`, `hsl()`, `oklch()` or `oklab()` color in a Tailwind arbitrary value (`text-[#f0a009]`) or in an inline style (`style={{ color: '#9aa1a9' }}`).

**Why:** a raw color does not change with dark mode or the theme. It looks right in the mode it was written in and wrong in the other.

**Fix:** use a token.

- LemonUI: a utility such as `text-danger`, `text-muted` or `bg-surface-primary`, or a `--color-*` variable. See "Hardcoded colors" in [anti-patterns.md](../../writing-ui-components/references/anti-patterns.md).
- Quill: a quill token inside `[data-quill]`, from [design.md](../../../../frontend/src/design.md) §2.
- A color read from a token with `rgb(var(--token))` passes.

**Listed exceptions:** a third-party brand color with no token, such as a logo color.

**Not an exception:** a color "close to" a token, a one-off accent, or a color picked to match a mockup. Use the nearest token, or ask for a new one in `#team-platform-ux`.

## `ui-click-handler-needs-a-button`

**Fails on:** `onClick` on a `<div>` or a `<span>`.

**Why:** the element gets no keyboard focus, no Enter or Space activation, and no role, so keyboard and screen reader users cannot use it. Autocapture does not see it as a control either.

**Fix:** use a real control.

- An action: `LemonButton`, or a quill `Button`.
- Navigation: `Link`.
- A clickable table row: `onRow` on `LemonTable`.
- A clickable card: wrap or extend the system component. See "`onClick` on a `<div>`" in [anti-patterns.md](../../writing-ui-components/references/anti-patterns.md).

**Passes without a change:** a wrapper whose only handler stops a click from reaching its parent (`onClick={(e) => e.stopPropagation()}`), and an element that also handles keys with `onKeyDown`.

**Listed exceptions:**

- A larger mouse target for something a keyboard user already reaches another way, such as a hit area on a chart or a canvas.
- A backdrop that closes an overlay, when Escape and a close button also close it.

**Not an exception:** "it looks like a button already", or a row where the click is the only way to open the item.

## `ui-icon-button-needs-a-name`

**Fails on:** a `LemonButton` with an `icon` and no text, `tooltip`, `aria-label`, `title` or `disabledReason`, or a quill `Button` with an `icon*` size and no text, `aria-label` or `title`.

**Why:** a screen reader announces it as "button" with no name, and a sighted person has nothing to hover to learn what it does.

**Fix:**

- `LemonButton`: add `tooltip="Delete filter"`. A string tooltip also becomes the `aria-label`.
- Quill `Button`: add `aria-label="Delete filter"`, and wrap the button in a `Tooltip` with the same words.
- The name says what a click does, per [content-design.md](content-design.md) "Actions".

**Listed exceptions:** none. Every icon-only button can have a name.

## Changing a rule

- The platform UX team owns these rules, with devex review. Ask in `#team-platform-ux` before you change one.
- A rule earns a place here only if a reviewer would never accept the pattern without a written reason. A rule that needs taste or context to apply belongs in a [critique](critique.md) instead.
- Every change to a rule updates its `.test.tsx` file, and the listed exceptions in this file.
- Measure the findings on `master` before you widen a rule. Each new finding there is one more for the next person who moves that file.
