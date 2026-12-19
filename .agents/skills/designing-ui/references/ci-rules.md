# CI rules

Three semgrep rules in `.semgrep/rules/devex/` block UI code that is broken for some people, whatever the design.
They are not taste. Each one catches a defect a reviewer would never accept without a written reason.

- They run on `frontend/src` and `products/*/frontend`, and skip stories and tests.
- CI fails a PR on a finding it adds, or on a flagged line it edits. Findings already on `master` that the PR leaves alone do not fail it.
- The pre-push preflight (`hogli ci:preflight`) reports new findings as an advisory. Only CI blocks.
- Each rule matches the shapes its "Fails on" line names, not every form of the defect. A pass is not proof the code is right.

To see the findings in a file or a folder, run the scope script. It runs the semgrep version CI pins from the local cache and never downloads it. When it says semgrep is not cached, run `hogli ci:preflight --prepare-semgrep` once:

```sh
python3 .agents/skills/designing-ui/scripts/ui_scope.py component <file or folder>
```

## When a rule fails

Work down this list and stop at the first step that fits.

1. **Fix it.** Each rule below has the fix. This is the answer almost every time.
2. **Suppress a listed exception.** When the code matches an exception the rule lists below, suppress that one finding with the rule id and the reason.
   The comment goes on the line directly above the line semgrep reports, and it stays on one line.
   Between elements, use a JSX comment. Between a tag's attributes, use `//`:

   ```text
   {/* nosemgrep: ui-click-handler-needs-a-button -- chart hit area */}
   <div className="hit-area" onClick={select} />

   <div
       className="hit-area"
       // nosemgrep: ui-click-handler-needs-a-button -- chart hit area
       onClick={select}
   />
   ```

   Name each suppression in the PR description.

3. **Ask.** When you think the rule is wrong for your case and the case is not a listed exception, ask in `#team-platform-ux` before you suppress it. Link the finding.
   An agent stops here and tells the person it works for. An agent never suppresses a finding that is not a listed exception.
4. **Never silence the rule.** Do not edit the rule, lower its severity, add a path exclude, or add a `nosemgrep` with no reason to make a PR pass.

Code moved into a new file makes its old findings look new to CI. A plain rename does not.
Fix them in the move when the fix is small. Otherwise suppress each one with the reason "existing finding, moved from `<old path>`".

## `ui-color-must-use-a-token`

**Fails on:** a raw hex, `rgb()`, `hsl()`, `oklch()` or `oklab()` color in a Tailwind arbitrary value (`text-[#f0a009]`), or as the whole value of an inline style property (`style={{ color: '#9aa1a9' }}`).

**Why:** a raw color does not change with dark mode or the theme. It looks right in the mode it was written in and wrong in the other.

**Fix:** use a token.

- LemonUI: a utility such as `text-danger`, `text-muted` or `bg-surface-primary`, or a `--color-*` variable. See "Hardcoded colors" in [anti-patterns.md](../../writing-ui-components/references/anti-patterns.md).
- Quill: a quill token inside `[data-quill]`, from [design.md](../../../../frontend/src/design.md) §2.
- A color read from a token with `rgb(var(--token))` passes.

**Listed exceptions:** a third-party brand color with no token, such as a logo color.

**Not an exception:** a color "close to" a token, a one-off accent, or a color picked to match a mockup. Use the nearest token, or ask for a new one in `#team-platform-ux`.

## `ui-click-handler-needs-a-button`

**Fails on:** `onClick` on a `<div>` or a `<span>`.

**Why:** the element gets no keyboard focus, no Enter or Space activation, and no role, so keyboard and screen reader users cannot use it.

**Fix:** use a real control.

- An action: `LemonButton`, or a quill `Button`.
- Navigation: `Link`.
- A clickable table row: put a `Link` in the row's name cell. `onRow` on `LemonTable` puts the handler on a `<tr>`, which the keyboard cannot reach, so it only adds a mouse target.

**Passes without a change:**

- A wrapper whose only handler stops a click from reaching its parent (`onClick={(e) => e.stopPropagation()}`).
- An element with both a `role` and a `tabIndex`. The author made it a control on purpose, and a reviewer checks that its keys work.

**Listed exceptions:**

- A larger mouse target for something a keyboard user already reaches another way, such as a hit area on a chart or a row whose name cell holds the link.
- A backdrop that closes an overlay, when Escape and a close button also close it.

**Not an exception:** "it looks like a button already", or a row where the click is the only way to open the item.

## `ui-icon-button-needs-a-name`

**Fails on:**

- A `LemonButton` with an `icon` and no text, `tooltip`, `aria-label` or `title`.
- A quill `Button` with an `icon*` size and no `aria-label` or `title`. Its children do not count, because an icon size shows no text.

**Why:** a screen reader announces it as "button" with no name.

**Fix:**

- `LemonButton`: add `tooltip="Delete filter"`. LemonButton copies a string tooltip to `aria-label` on a button, but not on a link (`to`), so a link needs `aria-label` too.
- Quill `Button`: add `aria-label="Delete filter"`. Its `tooltip` prop shows the same words to sighted people, but it does not name the button ([design.md](../../../../frontend/src/design.md) §3 "Buttons").
- The name says what a click does, per [content-design.md](content-design.md) "Actions".

**Listed exceptions:** none. Every icon-only button can have a name.

## Changing a rule

- The platform UX team owns these rules, with devex review. Ask in `#team-platform-ux` before you change one.
- A rule earns a place here only if a reviewer would never accept the pattern without a written reason. A rule that needs taste or context to apply belongs in a [critique](critique.md) instead.
- Every change to a rule updates its `.test.tsx` file, and the listed exceptions in this file.
- Measure the findings on `master` before you widen a rule. Each new finding there is one more for the next person who edits that line.
