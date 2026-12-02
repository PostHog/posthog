# Accessibility

What you build around LemonUI and quill components, in either library.
The components already handle roles, focus and keys inside themselves.
Quill popups have more rules in [design.md](../../../../frontend/src/design.md) §8.

## Keyboard

- Every action works from the keyboard alone. Focus order follows [layout.md](layout.md) "Reading order".
- A control is a real `<button>` or `<a>` ([frontend/src/AGENTS.md](../../../../frontend/src/AGENTS.md) Rule 5) `[lint: ui-click-handler-needs-a-button]`.
- A drag has a keyboard path. With dnd-kit, add `useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates })` next to the mouse sensors, as `scenes/feature-flags/FeatureFlagRulesV2Editor.tsx` does.

## Names

- Every control has an accessible name, a drag handle included `[lint: ui-icon-button-needs-a-name]`.
  What the name says follows [content-design.md](content-design.md) "Actions": a repeated "Remove" names its object.
- Field labels follow [content-design.md](content-design.md) "Forms".

## Focus in lists

- After a person adds a row, focus moves into the new row.
- After a person removes a row, focus moves to the next row, or to the previous row when it was the last one, or to the add button when the list is empty.

## Check

- Do the main task with the keyboard only, including every drag, add and remove.
