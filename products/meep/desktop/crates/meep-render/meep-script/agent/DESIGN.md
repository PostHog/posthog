# Native View design system

Start with the native elements and semantic theme tokens in the script guide. Fetch it with `design_system(topic="script")`. The tracker example is available with `design_system(topic="example")`.

## Foundations

One voice for the title, one for the work, one for facts.

| Role                    | Type                          |
| ----------------------- | ----------------------------- |
| View title (`Header`)   | New York 26/32                |
| Display / title heading | New York 34/40 / 26/32        |
| Report masthead         | New York 40/46                |
| Heading                 | System 15/20 semibold         |
| Reading                 | System 15/24                  |
| Body (`Text`)           | System 13.5/20                |
| Caption                 | System 12/16 `secondary`      |
| Overline (`Label`)      | System 10.5/14 semibold, caps |
| Mono                    | Mono 12/16                    |

New York is the macOS serif. It is a system font and needs no bundling.
Set only the one most important title of a view in it; everything you operate stays in the system font.
Facts you copy or compare (IDs, times, amounts) are mono.

Use native component defaults and semantic theme colors: `ink` for main text, `secondary` for metadata, `tertiary` for decorative/disabled details, `canvas` for the reading surface, `inset` for recessed regions, and `rule` for separators. The user controls these colors; never assume white surfaces, dark text, or grayscale chrome. Use status colors sparingly and always pair color with a label or icon.

Spacing 4, 8, 12, 16, 20, 24, 32, 40, 48, 64 px.
`Page` has 40 px side insets (24 px in narrow panels).
Reading text measures 640 px; a `Report` 680 px; a `Form` 440 px.
Controls are 32 px everywhere, icon buttons too; small controls are 26 px.
Two-line data rows are 56 px.
Radii come in four steps: 6 (small marks), 10 (fields, rows, tiles), 16 (surfaces) and pill (buttons, tabs, badges, toggles).
Use explicit pixels: they keep the host and views aligned.
Glass belongs to navigation; reading surfaces remain opaque.

No decorative gradients.
Use containers only when the content needs them: a grid of cards is right for parallel items such as numbers to watch or visual items, and wrong for a few rows of text.
Allow one tinted `Card` per section for a highlight, and bordered cards (`border: true`) for a chart or table inside reading text.
Choose the page structure from the request: a document, a split, a board, a glance grid, a focus page, a workspace, a timeline, a planner, an editor, a gallery or a canvas.
`SCRIPT.md` maps each kind of request to one of these.
Every view is responsive from 420 px to full screen: grids take their column count from the measured width, and splits become list then detail under 720 px.
While data loads, show the page's shape with `Loading({ shape })` and keep the known title and controls real; never a lone "Loading" word over an empty page.

Shadows mark floating layers only.
There are two: `thumb` (the selected tab and the toggle knob) and `lift` (popovers, menus, hover cards).
Focus is an accent ring, not a shadow.

## Theme contract: roles, not literal colors

| Purpose                          | Token / component                                                    |
| -------------------------------- | -------------------------------------------------------------------- |
| Main reading surface and text    | `canvas` + `ink`; prefer `Page`, `Reading`, `Text`                   |
| Supporting text                  | `secondary`; prefer `Caption`                                        |
| Recessed surface or selected row | `inset` / `selected`, with `ink` text                                |
| Border or divider                | `rule`                                                               |
| Primary action                   | `Button({ variant: "primary" })`: an ink pill with `canvas` text     |
| Highlight                        | `Card({ tone })`, `Notice(..., { tone })`, `Badge(..., { tone })`    |
| Error / success                  | `danger` / `positive`, with explicit wording or an icon              |

Primary and checked states are ink.
The accent is for focus, live state, progress and one highlighted data point.
Custom accent fills require `accentForeground` text.
`tone` props derive a tint from a role (9% over `canvas`, 12% in dark), so they follow the theme without new colors.

Pass token names directly as style props. Never resolve a token to today's hex value or cache a palette in view state. Native elements resolve their defaults at paint time, including already-installed views. Literal brand/content/chart colors are deliberate exceptions, not a way to style the surrounding UI. Explain an intentional exception when validation warns about it.

When improving an existing view, inspect its current source first. Replace presentation literals by their role, not by a global hex substitution: the same white may be a reading surface, text on a colored action, or part of an image. Preserve the view identity, data, commands, selection and drafts. Do not rewrite unrelated views or migrate live user data just to change appearance. Verify the affected loading, error, selected and populated states. Check both light and dark appearances when the user has made them available; do not change the user's global theme for verification. Say which appearances were actually checked.

Theme compatibility and visual quality are separate checks. Before adding styling, identify the main task, primary content, and primary action. Give the content the most space. Use one clear heading, align labels and content on shared axes, and vary spacing to distinguish groups. Avoid repeating the same framed miniatures, adding a label to an already obvious region, or using tiny text to squeeze an overloaded composition into the window. A theme changes color; a design pass must still fix hierarchy, density, and layout.

## Elements

`Page`, `Reading`, `Header`, `Report`, `Stat`, `Row`, `Column`, `Box`, `Scroll`, `Card`, `Heading`, `Text`, `Caption`, `Mono`, `Label`, `Badge`, `Link`, `ListRow`, `List`, `Button`, `IconButton`, `Notice`, `Empty`, `Loading`, `ErrorMessage`, and the form elements in `SCRIPT.md`. `SCRIPT.md` lists every prop.

Every element accepts style props for spacing, size, color and type. IDs must be stable, unique within their parent, and meaningful (`queue-title`, `pr-42`, `note-editor`), so selection references can point back to source. Put full truncated data in a tooltip or detail view. Trailing controls never shrink (`shrink: false`); text columns that should truncate use `truncate` or `grow`. Variable reading text wraps; list metadata truncates. Never truncate numeric comparisons. Fixed row heights must match the virtualized list.

## Behavior

Give inputs stable IDs. Keep drafts, filters, local selection and bounded cached rows in script state. The embedding host determines its lifetime. In Topics, load durable data through the source bridge when the script mounts. Keep the last good data while refreshing or showing errors. Never call the host or do heavy work from `render`. Use `List` for long collections, bounded requests and real MCP/CLI JSON. Keyboard focus and accessible names are required. No animation for frequent keyboard operations. Native hover/press feedback is immediate. Generated views are embedded; never draw host window chrome or a second sidebar of application navigation.

## Quality check before returning

Apply bundled Emil design guidance, Apple interaction guidance, and break-ui catalog. Verify empty, one item, 1,000 items (virtualized), realistic long names/URLs, Unicode, missing data, loading, denied access and errors. Check at narrow canvas width beside the agent. Preserve full values in detail/tooltips, keep actions reachable and focus visible. Report actual checks, never claim screenshot testing you did not perform. Add dev fixtures through data boundaries, never alter production data for a demo.

Shared sizes: 32 px controls, 10 px field radius, 16 px surface radius, 12 px mono, 12 px caption.

Use `Tabs` for tab sets. View adds roving focus, Left/Right, Home/End and Enter/Space activation.

## Hierarchy and density

Borrow Dia’s calm: serif titles, quiet pill controls, one accent.
Inherit shell colors from the active theme.
No extra header above a generated view.
Regions separate by space and soft fills, not boxes and hairlines.
A border appears only where a control must look editable or two regions touch.
Do not nest framed panels inside framed panels.

Keep one leading axis per column: headings, form labels and collection rows share it.
Use whitespace between sections.
Lists use fills, not hairlines: a hover wash, a `selected` fill, and 12 px radius rows that bleed 12 px outside the column.
Keep hairlines for form setting rows and table headers.
Main content has the strongest contrast; metadata uses the secondary token. Use `Tabs({ underline: true })` for page navigation and default segmented tabs for a local mode. Both keep native roving keyboard focus.

Keep row actions on the selected row or in its detail, rather than revealing them on hover. Reserve their width so labels never jump. Do not hide primary actions, pending approvals, or running-state controls.

Chat uses one continuous reading surface, a compact inset composer, subdued user messages, and unboxed assistant responses. Tool output expands along a single vertical guide. Permission decisions keep their explicit action buttons and scope. Avoid animation on hover, keyboard navigation, streaming text and live source updates.

Record editors use `Form` and `Field` (440 px), which provide a complete consistent pattern aligned to the page axis. Long exact values (paths, IDs) use `ReadOnly`, which keeps a Copy action. Never silently clamp operational values. Use `Header` to group a serif title, useful data context and a trailing refresh action.
An optional `overline` replaces decorative taglines.
Actions are centered on the title block. A selected-record detail must be bounded and scrollable so it cannot consume the whole collection. Empty saved sessions and an empty workspace need an explanatory state and a clear next action.

## Reports and briefs

Use `Report` for anything the agent produces as a finished document.
Give it one masthead, at most one figures row of `Stat`s, and overline-plus-serif sections.
Use at most one tinted highlight card.

## Forms: use the complete pattern

Read the form section of `design_system(topic="script")` before building an editor. The form kit supplies native 32 px inputs, a bounded scrolling textarea, labeled fields with optional hints/validation, a dropdown trigger, compact immutable metadata, and a save/discard row. Constrain the **whole form** to 440 px; do not stretch individual controls across a wide window. Keep a 6 px label gap and 18 px between fields. Sections provide hierarchy, not additional cards.

Field labels are 12.5 px medium; hints are `tertiary`.
`Section` titles are overlines.
Native controls must look editable: a visible neutral border, readable text, adequate vertical padding, and visible keyboard focus. Inputs have a fixed native height. Size a `Textarea` with `rows`.

A field label belongs immediately above its control. Show Optional beside the label only when it helps; do not add a separate Required/Optional paragraph below every field. Hints explain format or consequences. Show a specific error when validation fails, focus the first invalid field, and retain the user's input. Immutable IDs belong in a compact metadata row with Copy, not a large form section. Use a dropdown for a short named category and a content-sized segmented control for three mutually exclusive statuses. Keep Save and Discard within the same form measure; ensure they remain reachable at short heights.

The `record` example saves locally and says so. For remote writes, add explicit saving/success/failure state around the permitted source request. Local draft persistence must never be described as a successful remote save. Preserve unknown record fields and edits typed during an in-flight request.
