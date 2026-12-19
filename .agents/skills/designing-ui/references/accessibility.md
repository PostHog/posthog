# Accessibility

What you build around LemonUI and quill components, in either library.
Quill popups have more rules in [design.md](../../../../frontend/src/design.md) §8.

## Keyboard

- Every action works from the keyboard alone. Focus order follows [layout.md](layout.md) "Reading order".
- A control is a real `<button>` or `<a>` ([frontend/src/AGENTS.md](../../../../frontend/src/AGENTS.md) Rule 5) `[lint: ui-click-handler-needs-a-button]`.
- A drag has another way to do the same thing.
  With dnd-kit, add `useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates })` next to the mouse sensors.
  For a list people reorder, also give each row "Move up" and "Move down" actions. `scenes/feature-flags/FeatureFlagRulesV2Editor.tsx` does both.

## Names

- Every control has an accessible name, a drag handle included `[lint: ui-icon-button-needs-a-name]`.
  What the name says follows [content-design.md](content-design.md) "Actions": a repeated "Remove" names its object.
- A control's accessible name contains the text people see on it. A button that shows "Added" is not named "Remove from dashboard".
- Field labels follow [content-design.md](content-design.md) "Forms".

## Color

- Color is never the only signal. A status also has a word or an icon.
- No text is below 3:1 against its background, in light or in dark mode. A disabled control is exempt.
  Every quill text token clears 3:1 on the surfaces it is made for, so a lower number means the surface dimmed the text, set its own color, or put a token on the wrong surface.
  3:1 is a floor, not the WCAG AA target of 4.5:1, which some quill tokens do not meet yet.

## Focus

- After an add or a remove, focus lands on a control next to the change. It never falls back to the page body.

## Check

- Do the main task with the keyboard only, including every drag, add and remove.
