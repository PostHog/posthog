# Layout and spacing

How the elements on a surface are arranged, grouped and spaced.
What the surface shows at all is decided first, in [platform-ux.md](../../../../frontend/src/platform-ux.md).
Narrow scenes are covered in [frontend/src/AGENTS.md](../../../../frontend/src/AGENTS.md) Rule 6, and quill's spacing specifics in [design.md](../../../../frontend/src/design.md) §5.

## Reading order

- A surface leads with what people come to it for.
  Secondary content, such as metrics, help or settings, comes after it and does not push it down the page.
- The visual order, the DOM order and the keyboard focus order agree.

## Grouping and rhythm

- Group by distance first.
  Add a container, such as a card or a border, only when spacing alone cannot separate two groups.
- Space inside a group is tighter than space between groups.
  One spacing value repeated everywhere gives every element the same weight, and the surface reads as a flat list.
- A heading sits closer to the content it introduces than to the content above it.
- Siblings take their spacing from the parent's `gap-*`, not from margins on each child.
- Spacing values come from the Tailwind scale. Arbitrary values follow "Unjustified arbitrary Tailwind values" in [anti-patterns.md](../../writing-ui-components/references/anti-patterns.md).

## Containers

- Default to layout and spacing with no container.
  When to use a card, and the ban on nested cards, are in design.md §3 ("Card vs plain layout").
- A divider goes between groups only when spacing does not separate them already.

## Density

- PostHog people scan many rows, values and controls at once.
  Keep the density of the surrounding scene. Do not pad a table, a list or a form to make it look airy.
- A control matches the size of its neighbors (design.md §3, "Buttons").

## Alignment

- Elements in a group share an edge.
  Labels line up with labels, and values line up with values.
- A numeric table cell takes `align="right"` and `tabular-nums`, as the quill Table stories do (`packages/quill/packages/primitives/src/table.stories.tsx`).

## Overflow and overlays

- Nothing clips and nothing scrolls sideways (frontend/src/AGENTS.md Rule 6).
- In a narrow scene, a table keeps its name column and its row action visible. Rule 6 cuts decoration before content and the primary action.
- A popup renders in a portal, as quill and LemonUI popups do.
  Never position a custom dropdown absolutely inside a container that clips or scrolls.
- The choice between Credenza, Dialog and AlertDialog is in design.md §3 ("Overlays").

## Check

- What people come to the surface for is visible without scrolling past secondary content, at full width and in a scene about 520px wide.
- In every group, the inner spacing is tighter than the space around the group.
- No arbitrary spacing values and no nested containers.
- Tab through the surface. Focus moves in the same order as the eye.
