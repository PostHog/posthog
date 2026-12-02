# Content design

What each piece of interface text must do, and where it sits.
Voice and word choice (sentence case, no em-dashes, no hype, feature names) live in [writing-user-facing-copy](../../writing-user-facing-copy/SKILL.md).
Read both before you write a visible string.

## Say less

A clear UI does not need a paragraph to explain how it works.
Agents tend to over-explain: an intro line under every heading, help text under every field, a tooltip on every control.
Each one adds reading and hides the text that matters.

- Add no explanation by default. A label, a heading and the control itself are usually enough.
- When something seems to need an explanation, fix the UI first: a clearer label, a unit, a better default, a different grouping.
- Add a tooltip only to name an icon-only control, or to give a disabled reason through `disabledReason` (design.md §3 "Buttons"). Never use one to explain what a labelled control does.
  An icon-only button with no name fails CI `[lint: ui-icon-button-needs-a-name]`.
- After you draft a surface, delete every intro line, help text and tooltip, then add back only what a first-time user cannot work out without it.

## Where text sits

- When a surface needs explaining, use its layout first: a clear label, a unit, or an empty state that says what goes there.
  A visible line of help text comes next, and an info icon last.
  Where an info icon is allowed, and where it is not, is decided in [platform-ux.md](../../../../frontend/src/platform-ux.md).
- A tooltip never holds something a person needs to finish the task, because touch users cannot open it.
  The rules for tooltips and overlays are in [design.md](../../../../frontend/src/design.md) §3 ("Overlays").
- Say each idea once.
  When the heading already says it, cut the intro line under it.
- Help text answers the question the label leaves open: the format, the limit, or the effect.
  It never repeats the label.

## Actions

- A button says what happens.
  Use a verb, and add the object when the surface does not make it obvious: "Save insight", "Invite member".
  Never "Submit", "OK", "Yes" or "Click here".
- A button whose label shows a state, such as "Added", still says what a click does.
  Its accessible name names the action ("Remove Weekly signups from dashboard"), and the action shows on hover and on keyboard focus, not only in a tooltip.
- One concept, one word, everywhere.
  When one screen says "Delete" and another says "Remove" for the same action, one of them is wrong.
- A destructive action names the object and the consequence in the confirmation title, and repeats the verb on the button: "Delete 3 dashboards?" with a "Delete dashboards" button.
  When the action can be undone safely, offer undo instead of a confirmation.
  Removing something not saved yet, such as a row in an unsaved form, needs neither.
- Icons and the ellipsis on a labelled action follow the icon rule in [design.md](../../../../frontend/src/design.md) §5.
- Link text makes sense on its own: "Read the filters docs", not "here".

## Forms

- Every field has a visible label.
  A placeholder shows an example value, never the label.
- State the format and the limits next to the field, before the person submits.
- A validation message says what to fix: "Enter a URL that starts with https://".
  It sits inline under the field, never in a toast.
- Mark required and optional fields the same way across one form.

## Errors, empty, loading and success

- An error says what failed, why when that is known and useful, and what to do next.
  Lead with the message. An error code, when there is one, comes after it for support.
  Never guess a cause the system does not know.
- A missing permission names who can grant it (design.md §4).
- Tell the empty states apart: first use, no results for a search or filter, and no access.
  Each gets its own message and its own next action.
  "No results for these filters" with "Clear filters", not "Nothing here".
- Loading text names the operation only when the wait is long enough to read it.
  Never show progress the system did not measure.
- Status text describes what is saved.
  While a change is unsaved, it says what happens after saving: "Live after you save", not "Filter is active".
- Success text is short and confirms the outcome.
  Small confirmations next to the trigger, such as "Copied", use an anchored toast.

## Dynamic text

- Build whole sentences, never fragments joined in code.
  This keeps text correct in translation and when a count changes.
- Handle 0, 1 and many for every count.
- A long name truncates, and the full value stays reachable.
  Check with the longest real value you can find, not a short sample.
- Dates and times shown to a person go through `TZLabel` ([frontend/src/AGENTS.md](../../../../frontend/src/AGENTS.md) Rule 1).
- A value that changes, next to static text, sits in its own element (frontend/src/AGENTS.md Rule 7).

## Check

- Read every string on the surface in order, in the rendered UI, as someone who has not used the feature.
- Every error and every empty state has a next action.
- Every term matches what the rest of PostHog calls the same thing.
