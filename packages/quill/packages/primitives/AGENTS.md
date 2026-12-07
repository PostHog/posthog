# Primitives — Agent Reference

Quick-reference for AI agents using `@posthog/quill-primitives`. Show composition, not API docs.

## Setup

```tsx
import { ThemeProvider, ToastProvider, TooltipProvider } from '@posthog/quill-primitives'

function App() {
  return (
    <ThemeProvider defaultTheme="system">
      <ToastProvider>
        <TooltipProvider>
          <YourApp />
        </TooltipProvider>
      </ToastProvider>
    </ThemeProvider>
  )
}
```

For RTL apps, wrap with `DirectionProvider` (re-exported from Base UI) — directional pieces (Collapsible chevrons, menu alignment) read it via `useDirection`.

Every workspace package that imports a quill package lists that exact package in its own `package.json` `dependencies`, for example `"@posthog/quill": "workspace:*"` in `products/<name>/package.json`.
pnpm links only the packages a workspace declares, so an undeclared import fails in Vite with `Failed to resolve import`, even when another quill package is declared there.
Run `pnpm install` after you add one, and commit the `pnpm-lock.yaml` change with it.

---

## The `render` prop

Quill uses Base UI's `render` prop (not Radix's `asChild`) to change the rendered element. Pass a template element via `render` and put children on the wrapper:

```tsx
// Correct — render is the element template, children on the wrapper
<DialogTrigger render={<Button />}>Open</DialogTrigger>

// Also correct — pass props to the template
<PopoverTrigger render={<Button variant="outline" />}>Open</PopoverTrigger>
```

Only use the self-closing pattern when you need full control over the element and its children:

```tsx
// Rare — bypasses Base UI's children merging
<PopoverTrigger render={<Button onClick={() => custom()}>Fixed text</Button>} />
```

Base UI automatically merges event handlers, aria attributes, and `data-*` state onto the rendered element.

Every primitive that renders an element forwards its ref, so any of them can be a `render` target and triggers nest in either order: `<TooltipTrigger render={<DropdownMenuTrigger render={<Button />} />}>`.

---

## Choosing a component

Pick by intent, not appearance. Each cluster below lists the discriminating question first.

### Menus and pickers

**Is the user performing an action, or choosing a value?** Actions → menu family. Values → picker family.

| Component    | Use when                                                                                                  | Not for                                     |
| ------------ | --------------------------------------------------------------------------------------------------------- | ------------------------------------------- |
| DropdownMenu | Click-triggered list of actions (edit, duplicate, delete, export). Checkbox/radio items for view options. | Choosing a form value — use Select/Combobox |
| ContextMenu  | Same as DropdownMenu but right-click triggered, no visible trigger                                        | Primary navigation (undiscoverable)         |
| Menubar      | Persistent horizontal bar of dropdown menus (scene menu bars, File/Edit/View)                             | A single one-off menu — use DropdownMenu    |
| Select       | Pick one value from a short, static list (< ~15 options), no search needed                                | Long or async lists — use Combobox          |
| Combobox     | Pick one or many values from a long/dynamic list, with search. Multi-select renders chips                 | Action menus                                |
| Autocomplete | Search-first text input with suggestions where the typed text itself is the value                         | Constrained choices — use Select/Combobox   |

To search a menu's rows, wrap `DropdownMenu` or `DropdownMenuSub` in `DropdownMenuFilterProvider`, then add `DropdownMenuInput` and `DropdownMenuEmpty`, and put the rows in `DropdownMenuList`. Base UI marks this API as a preview.

For a custom menu-like list inside a Popover (when DropdownMenu's open/close semantics don't fit), use `Item variant="menuItem"` with `ItemMenuItem`/`ItemCheckbox`/`ItemRadio` — don't restyle Buttons into menu rows. Inside quill, a primitive that renders a Button as a list row passes `size="row"` rather than pinning width, weight and text size per caller. `MenuLabel` is the shared section-label primitive the menu families render internally (DropdownMenuLabel, ComboboxLabel); it's exported for these custom menu-like lists.

Every menu-like list marks its active row the same way: the row that keyboard input or a filter would act on (`data-highlighted`) gets a ring, and a row under the pointer gets the plain hover fill. Don't override this per component. A custom list built from `ItemMenuItem`, such as a type-ahead whose keys stay in an editor, sets `data-highlighted` on its active row itself.

### Disclosure

**One section or a coordinated set? Hiding content or switching between views?**

| Component   | Use when                                                                                                                                                                                                                                       |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Accordion   | A coordinated set of sections (`type="single" collapsible` or `type="multiple"`) — FAQs, grouped settings                                                                                                                                      |
| Collapsible | One standalone disclosure — "show more", advanced options, tree nodes (`variant="folder"`). For rows where only the chevron should toggle (label is a link, trailing count/actions), use `CollapsibleHeader` + `<CollapsibleTrigger iconOnly>` |
| Tabs        | Exactly one of N views visible at all times; content never fully hidden — `variant="line"` for page-level sections                                                                                                                             |

### Overlays

**Does it block the page? Does it contain interactive content? Is it anchored to a trigger?**

| Component   | Use when                                                                                                                                |
| ----------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| Dialog      | Modal, blocking flow — focused forms, multi-step content. `size="wide"`/`"full"` for big content                                        |
| AlertDialog | Confirmation that must be resolved — destructive/irreversible actions. Backdrop clicks never dismiss, no X button, `role="alertdialog"` |
| Drawer      | Mobile-first slide-up sheet; touch contexts                                                                                             |
| Credenza    | A Dialog on a wide viewport and a bottom Drawer on a phone, from one set of parts. Lives in `@posthog/quill-components`                 |
| Popover     | Non-modal panel anchored to a trigger, with interactive content (filters, pickers)                                                      |
| Tooltip     | Hover-only text hint; never interactive content, never essential information                                                            |
| Toast       | Async outcome notification (`toast.success({ title })`) — fire and forget                                                               |

Toast vs Callout: a toast reports an outcome and goes away; a Callout stays in the layout next to the content it is about.

### Status and labels

| Component | Use when                                                                                                     |
| --------- | ------------------------------------------------------------------------------------------------------------ |
| Badge     | Semantic status text — variants info/warning/success/completed/destructive                                   |
| Callout   | Static inline message on the page (warning above a form, error after a failed load) — replaces `LemonBanner` |
| Chip      | Removable token (selected tags, active filters) — pair with ChipClose                                        |
| Dot       | Tiny presence/status indicator next to text; `pulse` for live state                                          |
| Kbd       | Keyboard shortcut display, with KbdGroup for combos                                                          |

### Form controls

| Component   | Use when                                                                                                                          |
| ----------- | --------------------------------------------------------------------------------------------------------------------------------- |
| Checkbox    | Independent on/off choices submitted with a form                                                                                  |
| Switch      | Setting that takes effect immediately (no submit)                                                                                 |
| RadioGroup  | One-of-few where all options should be visible (≤ ~5)                                                                             |
| Select      | One-of-many where options can hide behind a trigger                                                                               |
| Toggle      | Pressed/unpressed tool state (e.g. bold); ToggleGroup for exclusive or multi sets. In a row of tools, use `ToolbarButton pressed` |
| NumberField | Numeric input with increment/decrement; Slider when the range matters visually                                                    |
| Textarea    | Multi-line free text — a styled `<textarea>`, same conventions as Input                                                           |

Always wrap form controls in `Field` (see Composition Patterns below).

To disable a control, pass `disabledReason`, not `disabled`. It disables the control and shows the reason in a tooltip that a keyboard user can also reach. These take it: `Button`, every menu item, `ComboboxItem`, `Checkbox`, `Switch`, `RadioGroupItem`, `ToggleGroupItem`, `SelectTrigger`, `SelectItem`, `NumberFieldRoot`, `Slider`, `ComboboxInput`, `ComboboxChips`, `Input`, `InputGroupInput` and `Textarea`. Never hand-wrap a disabled control in a Tooltip.

- `Checkbox`, `Switch` and `RadioGroupItem` also describe themselves with the reason (`aria-describedby` on hidden text), because screen readers and touch never see a tooltip.
- A choice card (a `FieldLabel` wrapping a `Field` with the control) takes `disabledReason` on the `FieldLabel`, not the control. The whole card shows the tooltip and joins the tab order, and the control inside disables itself and takes the same description. Write the reason once.
- `SelectTrigger` passes the reason to its Button, which stays focusable. A `render` that replaces that Button takes its own `disabledReason`.
- `NumberFieldRoot`, `Slider`, `ComboboxInput` (its input group) and `ComboboxChips` show the tooltip on the whole field, which joins the tab order while the reason is set.
- `ComboboxChips` also disables its `ComboboxChipsInput` and each chip's remove button.
- `Input`, `InputGroupInput` and `Textarea` turn read-only with `aria-disabled` instead of natively disabled, so they keep the pointer and their place in the tab order. A read-only field is still submitted with its form.
- `InputGroupInput` dims its whole `InputGroup`.
- `SelectItem` opens its reason beside the row. Arrow keys skip a disabled item, so the reason is hover-only.

For a run of questions asked one at a time — an agent needing a few decisions before it can carry on — use `Questionnaire` rather than stacking Fields yourself; it owns the ordering, progress, validation, and navigation. See its section below.

### Text

| Component | Use when                                                                                                |
| --------- | ------------------------------------------------------------------------------------------------------- |
| Heading   | Section/page titles — sizes 2xl/xl/lg/base/sm, semantic level via `render={<h1 />}` decoupled from size |
| Text      | Body copy — sizes lg/base/sm/xs/xxs, variants default/muted/destructive, weights normal/medium/semibold |
| Label     | `<label>` bound to a control; inside forms prefer FieldLabel                                            |
| Highlight | A marker-pen tint on a few words of a heading or sentence, for emphasis; `animate` draws it in          |

Don't hand-roll `<p className="text-xs text-muted-foreground">` when `<Text size="xs" variant="muted">` exists.

### Lists and containers

**Card vs Item** — see the dedicated section below. Third option: **Table** when data is columnar and comparable across rows (sorting, sticky columns); **ItemGroup** when rows are entities with a title/description/actions shape; **Card** when each entry is a rich standalone tile.

**Is the data hierarchical, and does the user browse it?** Schemas, files, folders, nested resources → **Tree**: one tab stop, arrow-key navigation, lazy children, and virtualization for thousands of rows. A flat list of clickable rows → `CardGroup` (see Card). One or two disclosure rows in a sidebar → `Collapsible variant="folder"`; reach for Tree once the nesting is data-driven or deeper than a level.

---

## Component Catalog

| Component    | Variants                                                                                                  | Sizes                                                             | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| ------------ | --------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Button       | default, primary, secondary, outline, destructive, destructive-outline, link, link-foreground, link-muted | default, xs, sm, lg, icon, icon-xs, icon-sm, icon-lg, row, inline | `loading` overlays a centered spinner and disables the button (width stays stable). `row` is the full-width, regular-weight list row that menu, combobox and autocomplete items render. `inline` is a link inside a sentence: no height or padding, and it inherits the sentence's font size and line height. `tooltip` adds a hover and focus tooltip. `indicator="default"` puts a dot on the top-right corner for something waiting behind the button (`"warning"` or `"destructive"` for a problem); say what it means in the `aria-label`, and set `--quill-button-indicator-ring` when the button sits off the app background. `disabledReason` disables the button and shows the reason in that tooltip. A `render` that carries a link destination (`to`, `href`) or is a non-button element turns off `nativeButton` by itself; a disabled button drops that destination. |
| Badge        | default, info, destructive, warning, success, completed                                                   | —                                                                 | Semantic status                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| Toggle       | default, outline                                                                                          | default, sm, lg, icon                                             | The selected `ToggleGroupItem` sits on a brand-color (`--primary`) shelf, so a column of groups shows which item is on at a glance. `ToggleGroupItem` takes `disabledReason`, which disables the item and shows the reason in a tooltip on hover. Arrow keys in a `ToggleGroup` skip disabled items, so the reason is hover-only.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| Chip         | outline                                                                                                   | sm                                                                | Use with ChipClose                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| Separator    | —                                                                                                         | —                                                                 | orientation: horizontal/vertical                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| Spinner      | —                                                                                                         | —                                                                 | SVG, accepts svg props                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| Skeleton     | —                                                                                                         | —                                                                 | Pulsing placeholder div                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| SkeletonText | —                                                                                                         | —                                                                 | lines, minWidth, maxWidth                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| Progress     | —                                                                                                         | —                                                                 | value: 0-100                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| Slider       | —                                                                                                         | —                                                                 | value, min, max                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| Avatar       | —                                                                                                         | lg, default, sm, xs                                               | Compose `Avatar > AvatarImage + AvatarFallback`; image errors fall back to initials/icon                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| ChatGlobe    | —                                                                                                         | —                                                                 | Sweeping globe for "browsing the web"; sizes from its container. Still globe under reduced motion                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| AvatarGroup  | —                                                                                                         | default, sm, xs                                                   | Row of Avatars; `stacked` overlaps + spreads on hover (no reflow), `reverse` spreads left; `size` forwards to children                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| IconStack    | —                                                                                                         | —                                                                 | Fanned colored icon tiles (`IconStackItem`, `color` per product, grey default); spreads on hover. The Empty icon, or a trailing set of items after text                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Tree         | —                                                                                                         | —                                                                 | Hierarchical, browsable data (schemas, files, folders): WAI-ARIA tree with roving focus, arrow/Home/End/`*`/type-ahead keys, controlled `expandedIds`, lazy `onLoadChildren`, `virtualized` fixed-height rows (`rowHeight`, default 28). Compose rows in `renderItem` from `TreeItemIcon`, `TreeItemLabel` (`highlight`), `TreeItemMeta`, `TreeItemActions`; `renderContextMenu` adds a right-click menu                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |

---

## Card vs Item — when to use which

|                     | Card                        | Item                        |
| ------------------- | --------------------------- | --------------------------- |
| **Focus**           | Visual impact, rich data    | Structure, efficiency       |
| **Structure**       | Header, Content, Footer     | Title, Description, Actions |
| **Layout**          | Tiles/grid                  | Vertical/horizontal lists   |
| **Content density** | High (media, buttons, text) | Low/medium (text, icon)     |

**Use Card** for rich, grouped content that needs a distinct visual border or shadow — product grids, dashboard widgets, user profile cards, settings panels with multiple controls.

**Use Item** for compact, scannable lists where space efficiency matters — file lists, notification items, navigation menus, settings entries.

Cards can contain Items — use `ItemGroup` inside `CardContent` for a card with a list inside it.

```tsx
{
  /* Card with an item list inside */
}
;<Card>
  <CardHeader>
    <CardTitle>Team members</CardTitle>
  </CardHeader>
  <CardContent>
    <Field>
      <FieldLabel>Members</FieldLabel>
      <ItemGroup combined>
        <Item
          variant="outline"
          render={
            // eslint-disable-next-line react/forbid-elements
            <a href="#">
              <ItemMedia variant="icon">
                <UserIcon />
              </ItemMedia>
              <ItemContent>
                <ItemTitle>Alice</ItemTitle>
                <ItemDescription>Admin</ItemDescription>
              </ItemContent>
            </a>
          }
        />
        <Item
          variant="outline"
          render={
            // eslint-disable-next-line react/forbid-elements
            <a href="#">
              <ItemMedia variant="icon">
                <UserIcon />
              </ItemMedia>
              <ItemContent>
                <ItemTitle>Bob</ItemTitle>
                <ItemDescription>Member</ItemDescription>
              </ItemContent>
            </a>
          }
        />
      </ItemGroup>
    </Field>
  </CardContent>
</Card>
```

---

## Composition Patterns

### Card

```tsx
<Card>
  <CardHeader>
    <CardTitle>Title</CardTitle>
    <CardDescription>Description</CardDescription>
  </CardHeader>
  <CardContent>{/* content */}</CardContent>
  <CardFooter>
    <Button>Action</Button>
  </CardFooter>
</Card>
```

Stack cards with merged borders:

```tsx
<CardGroup>
  <Card>...</Card>
  <Card>...</Card>
</CardGroup>
```

A list of clickable rows is a `CardGroup` of `Card size="sm"`, each holding one full-width `<button>` or `<a>` (Item has no clickable variant). Put `p-0` on the Card and the padding, `hover:bg-fill-hover` and an inset focus ring on the button, so the whole row is the target. Give the text column `min-w-0 flex-1` so long titles truncate instead of pushing trailing badges onto a new line. See the `ClickableRows` story in `card-group.stories.tsx`.

`size="sm"` tightens the card's gap + block padding (`0.75rem`). `flush` lets a full-bleed child (a `Table`, a chart) run corner to corner: it drops the card's section gap + bottom padding and the `CardContent`'s inline padding, while the header keeps its own padding + divider. Use it instead of hand-writing `gap-0 pb-0` on the Card and `p-0` on the CardContent.

```tsx
<Card flush>
  <CardHeader>
    <CardTitle>Revenue</CardTitle>
  </CardHeader>
  <CardContent>{/* Table / chart runs to the card edges */}</CardContent>
</Card>
```

For a stat tile (headline number + change pill + sparkline), don't hand-build one in a `Card` — wrap `Metric` (from `@posthog/quill-components/metric`) in `<Card flush>`. See its section in `../components/AGENTS.md`.

### Field (forms)

Always use Field for form controls, not raw Label + Input:

```tsx
<Field>
  <FieldLabel htmlFor="name">Name</FieldLabel>
  <Input id="name" placeholder="Enter name" />
  <FieldDescription>Helper text</FieldDescription>
  <FieldError>Error message</FieldError>
</Field>
```

Horizontal layout:

```tsx
<Field orientation="horizontal">
  <FieldLabel htmlFor="name">Name</FieldLabel>
  <FieldContent>
    <Input id="name" />
    <FieldDescription>Helper text</FieldDescription>
  </FieldContent>
</Field>
```

Grouped fields with fieldset:

```tsx
<FieldSet>
  <FieldLegend>Account details</FieldLegend>
  <FieldGroup>
    <Field>
      <FieldLabel htmlFor="email">Email</FieldLabel>
      <Input id="email" type="email" />
    </Field>
    <Field>
      <FieldLabel htmlFor="password">Password</FieldLabel>
      <Input id="password" type="password" />
    </Field>
  </FieldGroup>
</FieldSet>
```

### Input Group (input with addons)

```tsx
<InputGroup>
  <InputGroupAddon align="inline-start">
    <InputGroupText>
      <SearchIcon />
    </InputGroupText>
  </InputGroupAddon>
  <InputGroupInput placeholder="Search..." />
  <InputGroupAddon align="inline-end">
    <InputGroupButton>
      <XIcon />
    </InputGroupButton>
  </InputGroupAddon>
</InputGroup>
```

`InputGroupInput`'s `placeholder` also takes a node, for a hint with markup or motion that a native placeholder can't hold.
The node covers the input's own box with the input's padding, so it starts where the caret sits whatever the addons do, and hides once the input has a value.
It is visual only, so give the input an `aria-label`.

A rich text editor works as the control too: put its `contenteditable` element (TipTap's `EditorContent`, for example) where the input would go.
The group draws its focus ring around it, and a click on an addon's empty space focuses it, the same as for an input.
The editor's own padding and height are the caller's, because the group's control padding only reaches `InputGroupInput` and `InputGroupTextarea`.

```tsx
<InputGroupInput
  aria-label="Search"
  placeholder={
    <>
      Search… try <span className="font-medium">is:dashboard</span>
    </>
  }
/>
```

### Checkbox / Switch

```tsx
<div className="flex items-center gap-2">
  <Checkbox id="terms" checked={checked} onCheckedChange={setChecked} />
  <Label htmlFor="terms">Accept terms</Label>
</div>

<div className="flex items-center gap-2">
  <Switch id="notifications" checked={on} onCheckedChange={setOn} />
  <Label htmlFor="notifications">Enable notifications</Label>
</div>
```

For a select-all over a partly selected list, pass `indeterminate`: the box fills like a checked one and shows a minus instead of a check.

Switch has sizes: `<Switch size="sm" />` or `<Switch size="default" />`

`disabledReason` on a Checkbox, Switch or `RadioGroupItem` disables it and shows the reason in a tooltip.
When the control has a disabled reason, pass its label as `children` rather than as a sibling `Label`. For a choice card, put `disabledReason` on the card's `FieldLabel` instead (see Form controls). The label then wraps the control and opens the tooltip too, so hovering the text explains why it is off. A sibling `Label` stays outside the tooltip.

```tsx
<Checkbox disabledReason="Add a phone number to get SMS alerts">Text me when an alert fires</Checkbox>
<Switch disabledReason="Only admins can change this">Autocapture</Switch>
```

### Select

```tsx
<Select>
  <SelectTrigger>
    <SelectValue placeholder="Choose..." />
  </SelectTrigger>
  <SelectContent>
    <SelectGroup>
      <SelectGroupLabel>Fruits</SelectGroupLabel>
      <SelectItem value="apple">Apple</SelectItem>
      <SelectItem value="banana">Banana</SelectItem>
    </SelectGroup>
    <SelectSeparator />
    <SelectItem value="other">Other</SelectItem>
  </SelectContent>
</Select>
```

Small trigger: `<SelectTrigger size="sm">`

Disabled with a reason: `<SelectTrigger disabledReason="Only admins can change this">`

A disabled option with a reason: `<SelectItem value="daily" disabledReason="Upgrade to sync daily">`

Attached panel outside the popup: pass `popupSibling` on `SelectContent` — rendered in a wrapper that covers the popup's box, outside its overflow and scroll mask; position it absolute against that box.

### Combobox (searchable select)

```tsx
<Combobox>
  <ComboboxInput placeholder="Search..." />
  <ComboboxContent>
    <ComboboxList>
      <ComboboxEmpty>No results</ComboboxEmpty>
      <ComboboxGroup>
        <ComboboxLabel>Options</ComboboxLabel>
        <ComboboxItem value="one">One</ComboboxItem>
        <ComboboxItem value="two">Two</ComboboxItem>
      </ComboboxGroup>
    </ComboboxList>
  </ComboboxContent>
</Combobox>
```

A Combobox in a `DropdownMenuSubContent` takes `inline` and no `ComboboxContent`: the submenu is its popup, and its items keep the check mark's gutter. `ComboboxItem` takes `tooltip` and `disabledReason` like the menu items. Never hand-wrap a disabled `ComboboxItem` in a Tooltip. Pass `action` on a row that runs an action instead of picking a value, such as "New project": it is never selected, so it drops the check mark's gutter. The selection check in `Combobox` and `Select` takes lucide's stroke of 2. An app whose row icons draw thinner lines sets `--quill-indicator-stroke-width` to match them.

A button that opens the popup, with `ComboboxInput` inside `ComboboxContent`: render the button through `ComboboxTrigger` and anchor the popup to it. Never open the popup from the button's `onClick`, because the Combobox then does not know the button is its trigger: the button gets no `aria-expanded` and does not stay pressed while the popup is open. `ComboboxTrigger` appends the chevron, so never add `SelectTriggerIcon` to the button. Pass `showChevron={false}` only for a button that shows no chevron, such as an "Add" button.

```tsx
<Combobox items={items} open={open} onOpenChange={setOpen}>
  <ComboboxTrigger ref={triggerRef} render={<Button variant="outline" />}>
    {value ?? 'Select framework'}
  </ComboboxTrigger>
  <ComboboxContent anchor={triggerRef}>
    <ComboboxInput placeholder="Search..." showTrigger={false} />
    <ComboboxList>
      {(item: string) => (
        <ComboboxItem key={item} value={item}>
          {item}
        </ComboboxItem>
      )}
    </ComboboxList>
  </ComboboxContent>
</Combobox>
```

Something attached to the popup's edge, such as a resize handle: pass `popupSibling` on `ComboboxContent`, as on `SelectContent`. It renders in a wrapper that covers the popup's box, outside the popup's overflow, so it can sit across the edge. Position it absolute against that box.

The sibling's wrapper fades it in after the popup opens and hides it on the first frame of the close. Never add open or close timing classes to a sibling.

A `ComboboxItem` takes `description` for a muted second line, laid out like a described `DropdownMenuItem`. A highlighted Combobox or Autocomplete item paints its content in the foreground color. Put `data-keep-color` on a child that must keep its own color, such as a colored product icon.

Multi-select with chips:

```tsx
<Combobox>
  <ComboboxChips>
    <ComboboxChip value="a">Tag A</ComboboxChip>
    <ComboboxChip value="b">Tag B</ComboboxChip>
    <ComboboxChipsInput placeholder="Add..." />
  </ComboboxChips>
  <ComboboxContent>
    <ComboboxList>
      <ComboboxItem value="c">Tag C</ComboboxItem>
    </ComboboxList>
  </ComboboxContent>
</Combobox>
```

### Autocomplete (search-first input)

The typed text is the value; items are suggestions. Pass `items` to the root and render via function-as-children so Base UI owns the filter pipeline. For a sticky-footer "Create new" action, use Combobox (`ComboboxListFooter`) instead.

```tsx
<Autocomplete items={FRAMEWORKS} value={value} onValueChange={setValue}>
  <AutocompleteInput placeholder="Search…" />
  <AutocompleteContent>
    <AutocompleteEmpty>No matches</AutocompleteEmpty>
    <AutocompleteList>
      {(item: string) => (
        <AutocompleteItem key={item} value={item}>
          {item}
        </AutocompleteItem>
      )}
    </AutocompleteList>
  </AutocompleteContent>
</Autocomplete>
```

Grouped items: pass `items={[{ label, items }]}` shapes, render `AutocompleteGroup items={group.items}` > `AutocompleteLabel` + `AutocompleteCollection` inside `AutocompleteList`. To open the popup from a button, render the button through `AutocompleteTrigger` (`render={<Button />}`) and pass its ref as `anchor` to `AutocompleteContent`, as with Combobox.

A grid of choices, such as an emoji picker: set `grid` on `Autocomplete` and put each row of items in an `AutocompleteRow`. The arrow keys then move across a row and up and down between rows. Items in a row size to their content, so give each one a fixed-size `render`, such as `render={<Button size="icon-lg" />}`. To show the list without a popup, inside a Popover, pass `inline` and `open`, and render `AutocompleteInput` and `AutocompleteList` with no `AutocompleteContent`. The input then takes the same padded search header it has in a popup. A list that filters on its own data passes `filter={null}` and the filtered rows as `items`.

### Dialog

```tsx
<Dialog>
  <DialogTrigger render={<Button />}>Open</DialogTrigger>
  <DialogContent>
    <DialogHeader>
      <DialogTitle>Title</DialogTitle>
      <DialogDescription>Description</DialogDescription>
    </DialogHeader>
    {/* content */}
    <DialogFooter>
      <DialogClose render={<Button variant="outline" />}>Cancel</DialogClose>
      <Button>Confirm</Button>
    </DialogFooter>
  </DialogContent>
</Dialog>
```

Hide close button: `<DialogContent showCloseButton={false}>`

Style the backdrop of one dialog with `overlayClassName`, for example a darker backdrop for a one-off announcement. Keep the backdrop's `[data-starting-style]` and `[data-ending-style]` opacity at 0 so it still fades.

`DialogBody` defaults its `render` to a `ScrollArea` (scroll shadows and a pinned footer for free).
To style the scrollable viewport (`data-slot="scroll-area-viewport"`), pass `viewportClassName`.
For example, drop the default `1rem` viewport padding for full-bleed content: `<DialogBody viewportClassName="p-0">`.

### Alert Dialog (must-resolve confirmation)

Same shell as Dialog (shared `quill-dialog__*` styles) but `role="alertdialog"`, always modal, backdrop clicks never dismiss, and no X button — the user must pick an action (or Esc). Use for destructive/irreversible confirmations; put Cancel first so it takes initial focus.

**The confirm button in an alert dialog footer is `destructive-outline`.** It carries the same red fill as `destructive`; the border is the whole difference. In a footer that border pairs it with the `outline` Cancel beside it, so the two read as one row of choices rather than a warning sitting next to a button. Keep `destructive` for the trigger out in the app and for `variant="destructive"` menu items, where a borderless fill stands out among neutral controls.

```tsx
<AlertDialog>
  <AlertDialogTrigger render={<Button variant="destructive" />}>Delete project</AlertDialogTrigger>
  <AlertDialogContent>
    <AlertDialogHeader>
      <AlertDialogTitle>Delete this project?</AlertDialogTitle>
      <AlertDialogDescription>This action cannot be undone.</AlertDialogDescription>
    </AlertDialogHeader>
    <AlertDialogFooter>
      <AlertDialogClose render={<Button variant="outline" />}>Cancel</AlertDialogClose>
      <AlertDialogClose render={<Button variant="destructive-outline" />}>Delete</AlertDialogClose>
    </AlertDialogFooter>
  </AlertDialogContent>
</AlertDialog>
```

### Drawer (mobile-friendly)

```tsx
<Drawer>
  <DrawerTrigger render={<Button />}>Open</DrawerTrigger>
  <DrawerContent>
    <DrawerHeader>
      <DrawerTitle>Title</DrawerTitle>
      <DrawerDescription>Description</DrawerDescription>
    </DrawerHeader>
    <DrawerBody>{/* content */}</DrawerBody>
    <DrawerFooter>
      <DrawerClose render={<Button variant="outline" />}>Cancel</DrawerClose>
      <Button variant="primary">Submit</Button>
    </DrawerFooter>
  </DrawerContent>
</Drawer>
```

`DrawerBody` works like `DialogBody`: a `ScrollArea` that takes the height the header and footer leave, with `viewportClassName` and `render`.
`DrawerFooter` stacks its buttons in reverse, so write Cancel first and the main action last, as in a `DialogFooter`. The main action shows on top.

### Dropdown Menu

```tsx
<DropdownMenu>
  <DropdownMenuTrigger render={<Button variant="outline" />}>Menu</DropdownMenuTrigger>
  <DropdownMenuContent>
    <DropdownMenuLabel>Actions</DropdownMenuLabel>
    <DropdownMenuSeparator />
    <DropdownMenuGroup>
      <DropdownMenuItem>Profile</DropdownMenuItem>
      <DropdownMenuItem>Settings</DropdownMenuItem>
    </DropdownMenuGroup>
    <DropdownMenuSeparator />
    <DropdownMenuItem variant="destructive">Delete</DropdownMenuItem>
    <DropdownMenuSeparator />
    <DropdownMenuSub>
      <DropdownMenuSubTrigger>More</DropdownMenuSubTrigger>
      <DropdownMenuSubContent>
        <DropdownMenuItem>Export</DropdownMenuItem>
      </DropdownMenuSubContent>
    </DropdownMenuSub>
  </DropdownMenuContent>
</DropdownMenu>
```

Destructive items (`variant="destructive"` on DropdownMenuItem/ContextMenuItem/MenubarItem) forward straight to Button's `destructive` variant, so a delete row in a menu reads exactly like a standalone destructive Button: a red fill at rest, brighter on hover or keyboard highlight. The item owns that mapping — don't pass a Button variant through `render` to restyle a menu item.

A row with a second line takes `description`; the row grows to fit, and the description lines up past a leading icon. Mark a trailing icon with `data-icon="inline-end"`, or the description indents as if the icon led the row. Any item, sub trigger, checkbox or radio item takes `tooltip` and `disabledReason`; both open beside the row, and `disabledReason` also disables it. A disabled row ignores the pointer, so don't hand-wrap it in a Tooltip yourself.

```tsx
<DropdownMenuItem description="Start from an empty folder">
  <FolderIcon />
  New folder
</DropdownMenuItem>
<DropdownMenuItem variant="destructive" disabledReason="Only owners can delete this folder">
  Delete
</DropdownMenuItem>
```

The popup sizes to its longest row, never narrower than its trigger and never wider than the space on screen. Don't set a width on `DropdownMenuContent` unless the content needs a fixed one.

Checkbox/radio items:

```tsx
<DropdownMenuCheckboxItem checked={showPanel} onCheckedChange={setShowPanel}>
  Show panel
</DropdownMenuCheckboxItem>

<DropdownMenuRadioGroup value={sort} onValueChange={setSort}>
  <DropdownMenuRadioItem value="name">Name</DropdownMenuRadioItem>
  <DropdownMenuRadioItem value="date">Date</DropdownMenuRadioItem>
</DropdownMenuRadioGroup>
```

### Context Menu (right-click)

Same API as DropdownMenu but with `ContextMenu*` prefix. Every item, sub trigger, checkbox and radio item takes `tooltip` and `disabledReason` too, so a right-click menu that repeats a row's dropdown shows the same reasons:

```tsx
<ContextMenu>
  <ContextMenuTrigger>Right-click this area</ContextMenuTrigger>
  <ContextMenuContent>
    <ContextMenuItem>Copy</ContextMenuItem>
    <ContextMenuItem>Paste</ContextMenuItem>
    <ContextMenuSeparator />
    <ContextMenuItem variant="destructive">Delete</ContextMenuItem>
  </ContextMenuContent>
</ContextMenu>
```

### Tabs

```tsx
<Tabs defaultValue="tab1">
  <TabsList>
    <TabsTrigger value="tab1">Tab 1</TabsTrigger>
    <TabsTrigger value="tab2">Tab 2</TabsTrigger>
  </TabsList>
  <TabsContent value="tab1">Content 1</TabsContent>
  <TabsContent value="tab2">Content 2</TabsContent>
</Tabs>
```

Line variant: `<TabsList variant="line">`
Vertical: `<Tabs orientation="vertical">`

### Accordion

```tsx
<Accordion type="single" collapsible>
  <AccordionItem value="item-1">
    <AccordionTrigger>Section 1</AccordionTrigger>
    <AccordionContent>Content 1</AccordionContent>
  </AccordionItem>
  <AccordionItem value="item-2">
    <AccordionTrigger>Section 2</AccordionTrigger>
    <AccordionContent>Content 2</AccordionContent>
  </AccordionItem>
</Accordion>
```

### Collapsible

```tsx
<Collapsible>
  <CollapsibleTrigger>Toggle details</CollapsibleTrigger>
  <CollapsibleContent>Hidden content here</CollapsibleContent>
</Collapsible>
```

Icon-only trigger — only the chevron toggles, so the label can be its own button/link and the row can carry trailing content; composes with `variant="folder"` for sidebar trees. Inside `CollapsibleHeader` the trigger overlays the row's start, and the header pads its start to keep row content (text, badges) clear of the chevron, so a plain row needs no padding of its own. For a full-width label button, set `ps-0` on the header and give the button `ps-8` instead — hovering anywhere then highlights the whole row while the chevron stays its own click target. An optional `icon` shows at rest and swaps to the chevron when the row is hovered or the trigger focused. The chevron mirrors in RTL; use `ms-auto` (not `ml-auto`) for trailing content. Trigger children become the screen-reader label:

```tsx
<Collapsible variant="folder">
  <CollapsibleHeader className="ps-0">
    <CollapsibleTrigger iconOnly icon={<DatabaseZapIcon />}>
      Toggle sources
    </CollapsibleTrigger>
    <Button variant="default" size="sm" left className="w-full ps-8">
      Sources
      <Text size="xs" variant="muted" render={<span />} className="ms-auto">
        2
      </Text>
    </Button>
  </CollapsibleHeader>
  <CollapsibleContent className="ps-4">{/* rows */}</CollapsibleContent>
</Collapsible>
```

### Tree

`Tree` owns the rows: indentation, the chevron (leaves keep an empty slot so labels line up), selection, focus, and keyboard. You render what sits after the chevron with `renderItem`, from the `TreeItem*` parts. `expandedIds` is controlled; `selectedId` is optional. Clicking a branch toggles it, clicking a leaf or pressing Enter calls `onAction`, and double-clicking a branch calls `onAction` too.

```tsx
<Tree
  aria-label="Schema"
  className="h-80"
  items={tables}
  expandedIds={expandedIds}
  onExpandedIdsChange={setExpandedIds}
  selectedId={selectedId}
  onSelectedIdChange={setSelectedId}
  onAction={(node) => insertIntoQuery(node)}
  onLoadChildren={(node) => loadColumns(node.id)}
  renderItem={(node, state) => (
    <>
      <TreeItemIcon>{state.hasChildren ? <TableIcon /> : <ColumnsIcon />}</TreeItemIcon>
      <TreeItemLabel highlight={search}>{node.textValue}</TreeItemLabel>
      <TreeItemMeta>{node.type}</TreeItemMeta>
      <TreeItemActions>
        <DropdownMenu>
          <DropdownMenuTrigger render={<Button size="icon-xs" aria-label="More actions" />}>
            <MoreHorizontalIcon />
          </DropdownMenuTrigger>
          <DropdownMenuContent>{/* items */}</DropdownMenuContent>
        </DropdownMenu>
      </TreeItemActions>
    </>
  )}
  renderContextMenu={(node) => (node.section ? null : <ContextMenuItem>Copy name</ContextMenuItem>)}
  empty={
    <Text size="xs" variant="muted">
      No tables
    </Text>
  }
/>
```

- A node is a branch when it has `children` or `hasChildren`. `hasChildren` with no `children` means "not loaded yet": expanding it calls `onLoadChildren`, and the row carries `aria-busy` until the children arrive.
- `section: true` renders a small, muted heading row with no indent guide. It still expands.
- `disabledReason` keeps the row focusable but muted, blocks select and action, and shows the reason as the row's `title`.
- `TreeItemActions` shows on row hover or focus and while a popup it opened is open, and stops clicks and keys from reaching the row. Put row menus there, never as a bare child of `renderItem`. Only the focused row keeps its actions in the tab order, so Tab leaves the tree in one step; give rows a `renderContextMenu` so keyboard users reach the actions with Shift+F10.
- When the focused row disappears (collapsed from outside, deleted, filtered out), focus moves to its nearest visible ancestor.
- `virtualized` renders only the rows in view plus `overscan`; every row is `rowHeight` px tall. The focused row stays mounted when it scrolls away, so keyboard focus survives. Use it from a few hundred rows up.
- The Tree is its own scroller (`overflow-y-auto scroll-mask-y-4 scroll-py-4`), so give it a height. Use `getItemProps` for `data-attr` and other per-row attributes, and the `ref` (`focusItem`, `scrollToItem`, `focus`) to reveal a row after search or navigation.

### Popover

```tsx
<Popover>
  <PopoverTrigger render={<Button variant="outline" />}>Open</PopoverTrigger>
  <PopoverContent side="bottom" align="start">
    {/* content */}
  </PopoverContent>
</Popover>
```

Pass `arrow` for a pointer connecting the popover to its trigger — use it when the popover is anchored to a small or ambiguous target, and leave it off for panels that read as attached already. `PopoverContent` widens its default `sideOffset` to 9 to make room for it, and `PopoverArrow` is exported for popovers that place the arrow themselves.

```tsx
<PopoverContent side="top" arrow>
  {/* content */}
</PopoverContent>
```

The arrow inherits the popup's border and background, so restyling the popover carries it along — no arrow-specific overrides:

```tsx
<PopoverContent arrow className="border-2 border-primary">
  {/* the arrow is 2px and accent-colored too */}
</PopoverContent>
```

The popup draws the frame: its border, ring and shadow. Content inside draws no frame of its own, because the popup clips anything drawn outside its edge. Don't turn the frame off with `border-0`, `ring-0` or `shadow-none` on a popup's content part; the `quill-popup-keeps-its-frame` semgrep rule blocks it.

`PopoverContent` forwards `collisionAvoidance` to the positioner. Pass `fallbackAxisSide: 'none'` to keep a tall panel on its requested axis (e.g. below the trigger, flipping above only if it won't fit) instead of jumping beside the trigger when vertical space is tight: `collisionAvoidance={{ side: 'flip', align: 'shift', fallbackAxisSide: 'none' }}`.

### Tooltip

A Button or menu item that only needs a text tooltip takes the `tooltip` prop, and every control in the `disabledReason` list under Form controls takes that prop for a disabled reason; reach for the composed form below for anything else.

```tsx
<Tooltip>
  <TooltipTrigger render={<Button size="icon" />}>?</TooltipTrigger>
  <TooltipContent side="top">Helpful information</TooltipContent>
</Tooltip>
```

To keep a tooltip beside the pointer as it moves along a long target, such as a resize handle, pass `trackCursorAxis` on `Tooltip`. Such a tooltip takes no hover and no clicks by default: it sits under the pointer, so a press or a release would otherwise land on it. Pass `disableHoverablePopup={false}` only if it must stay open while hovered.

For a row of icon buttons, share one tooltip across them so it slides from trigger to trigger instead of closing and reopening. Create a handle with `createTooltipHandle`, pass it and a `payload` to each `TooltipTrigger`, and render one `Tooltip` with the same handle that reads the payload:

```tsx
const [tooltip] = React.useState(() => createTooltipHandle<string>())

<TooltipProvider>
  {items.map((item) => (
    <TooltipTrigger key={item.key} handle={tooltip} payload={item.label} render={<Button size="icon" aria-label={item.label} />}>
      {item.icon}
    </TooltipTrigger>
  ))}
  <Tooltip handle={tooltip}>{({ payload }) => <TooltipContent>{payload}</TooltipContent>}</Tooltip>
</TooltipProvider>
```

### Radio Group

A `RadioGroupItem` takes its label as `children`, like Checkbox and Switch. Use it for an item with a `disabledReason`, so the label shows the reason too:

```tsx
<RadioGroup value={value} onValueChange={setValue}>
  <RadioGroupItem value="email">Email</RadioGroupItem>
  <RadioGroupItem value="sms" disabledReason="Add a phone number to get SMS notifications">
    SMS
  </RadioGroupItem>
</RadioGroup>
```

With a sibling `Label`:

```tsx
<RadioGroup value={value} onValueChange={setValue}>
  <div className="flex items-center gap-2">
    <RadioGroupItem value="a" id="a" />
    <Label htmlFor="a">Option A</Label>
  </div>
  <div className="flex items-center gap-2">
    <RadioGroupItem value="b" id="b" />
    <Label htmlFor="b">Option B</Label>
  </div>
</RadioGroup>
```

### Toolbar

A row of buttons that is one tab stop, with arrow keys between them: a formatting bar, a composer's actions.

```tsx
<Toolbar aria-label="Formatting">
  <ToolbarButton size="icon" aria-label="Bold" tooltip="Bold" pressed={isBold} onClick={toggleBold}>
    <BoldIcon />
  </ToolbarButton>
  <ToolbarSeparator />
  <ToolbarGroup render={<ButtonGroup />}>
    <ToolbarButton variant="primary">Send</ToolbarButton>
    <ButtonGroupSeparator />
    <DropdownMenuTrigger render={<ToolbarButton variant="primary" size="icon" aria-label="More ways to send" />}>
      <ChevronDownIcon />
    </DropdownMenuTrigger>
  </ToolbarGroup>
</Toolbar>
```

`ToolbarButton` takes every `Button` prop. `pressed` makes it a toggle for a state that stays on, such as bold: it sets `aria-pressed`, which gives the default variant the selected fill. Use it over `Toggle` in a toolbar, because a row of shelved toggles is noisy. A menu or popover trigger in the row renders a `ToolbarButton` through `render`, so it joins the arrow keys. A split button is a `ToolbarGroup` that renders a `ButtonGroup`.

### Button Group

```tsx
<ButtonGroup>
  <Button>Left</Button>
  <ButtonGroupSeparator />
  <Button>Right</Button>
</ButtonGroup>
```

Vertical: `<ButtonGroup orientation="vertical">`

Two `primary` buttons side by side share one edge, so a split primary button shows a single divider. The group hides a `ButtonGroupSeparator` placed between them.

To change a button's corner radius, set `--quill-button-radius` on it rather than a `rounded-*` class. A `ButtonGroup` reads the variable for its outer corners, while a `rounded-*` utility beats the group's joined inner corners.

### Empty State

```tsx
<Empty>
  <EmptyHeader>
    <EmptyMedia variant="icon">
      <InboxIcon />
    </EmptyMedia>
    <EmptyTitle>No items</EmptyTitle>
    <EmptyDescription>Get started by creating your first item.</EmptyDescription>
  </EmptyHeader>
  <EmptyContent>
    <Button>Create item</Button>
  </EmptyContent>
</Empty>
```

For the icon, prefer `IconStack` with one `IconStackItem` per product or type the empty state is about, over `EmptyMedia variant="icon"`.
A stack of one tile is fine. Inside an Empty the stack centers its hover spread.
Give each tile its product's color through `color` (in the web app, `var(--color-product-<product>-light)`).
Leave `color` out when the empty state belongs to no product; the tile stays grey.
When the stack sits on a surface other than the app background, set `--quill-icon-stack-ring` to that surface so the tile rings match it.

```tsx
<EmptyHeader>
  <IconStack>
    <IconStackItem color="var(--color-product-notebooks-light)">
      <IconNotebook />
    </IconStackItem>
    <IconStackItem color="var(--color-product-dashboards-light)">
      <IconDashboard />
    </IconStackItem>
  </IconStack>
  <EmptyTitle>No views yet</EmptyTitle>
</EmptyHeader>
```

Outside an Empty, the same stack can trail a line of text for the items the line is about.
Tiles are decorative by default; `render={<button aria-label="…" />}` makes one clickable, and `active` lifts it while its item is hovered elsewhere.
For tooltips on the tiles, use one shared tooltip (see Tooltip) so it slides between them: `render={<TooltipTrigger handle={tooltip} payload={label} render={<button aria-label={label} />} />}`.

### Item List

```tsx
<ItemGroup>
  <Item variant="outline">
    <ItemMedia variant="icon">
      <UserIcon />
    </ItemMedia>
    <ItemContent>
      <ItemTitle>John Doe</ItemTitle>
      <ItemDescription>john@example.com</ItemDescription>
    </ItemContent>
    <ItemActions>
      <Button variant="outline" size="icon-xs">
        <MoreIcon />
      </Button>
    </ItemActions>
  </Item>
  <ItemSeparator />
  <Item variant="outline">
    <ItemMedia variant="icon">
      <UserIcon />
    </ItemMedia>
    <ItemContent>
      <ItemTitle>Jane Smith</ItemTitle>
      <ItemDescription>jane@example.com</ItemDescription>
    </ItemContent>
  </Item>
</ItemGroup>
```

Item variants: default, outline, muted, menuItem
Item sizes: default, sm, xs
`<ItemGroup>` spaces items with a gap by default; pass `combined` to merge them into one flush list (no gap, squared interior corners, collapsed shared borders, rounded outer corners — like CardGroup)
Item tones (the `tone` prop — named `tone`, not `color`, to avoid colliding with the DOM `color` attribute when Base UI render props are spread onto ItemCheckbox/ItemRadio): default, info, success, warning, completed, destructive — a semantic tint orthogonal to `variant`, for tinted rows such as a status list. For an inline message (a warning or an incident notice), use `Callout`, which is built on it

### Callout

A static, inline message that stays in the layout — the quill replacement for `LemonBanner`. `Callout` is an outline `Item` with a `tone`, so it shares Item's tint, tone border and spacing. Use Callout instead of a hand-built `<Item variant="outline" tone>` for a message.

```tsx
<Callout tone="warning">
  <CalloutIcon />
  <CalloutContent>
    <CalloutTitle>Your event volume is close to the billing limit</CalloutTitle>
    <CalloutDescription>New events stop when the project reaches the limit.</CalloutDescription>
  </CalloutContent>
  <CalloutActions>
    <Button variant="outline">Increase limit</Button>
  </CalloutActions>
  <CalloutClose onClick={dismiss} />
</Callout>
```

Callout tones: default, info, success, warning, destructive. The default tone uses a muted surface. Callout has one size and takes no `size` prop.
`CalloutIcon` renders the tone's default lucide icon when it has no children; pass an icon as children to replace it, or leave `CalloutIcon` out for no icon.
`CalloutTitle` is optional. `CalloutDescription` is a `div`, so it can hold links, inline code or a list; it does not clamp and uses the foreground color.
The icon and the close button line up with the first line of text. With `CalloutActions`, the first row is as tall as a button, so they center on that row.
`CalloutClose` is the dismiss X and stays in the top-right corner. The caller owns the dismissed state and any persistence, such as a localStorage key.
When the text would get narrower than 16rem, `CalloutActions` wrap to a row under the text. The tab order stays the text, the actions, then the close button. The callout needs no width: in a `w-fit` or other shrink-to-fit parent it sizes to its content.
For a router link action, pass the app's link through `render`: `<Button variant="outline" render={<Link to={url} />}>`.
Callout sets no live-region role. Pass `role="alert"` (urgent) or `role="status"` (polite) only when the callout appears after a user action and screen readers must announce it.
Accessibility:

- A hidden prefix names the tone for screen readers ("Warning: …"), because the tint and icon are visual only. Override it with `toneLabel` (rendered as given, so include the separator), or pass `toneLabel={null}` when the text already names it. The default tone has none.
- Give `CalloutClose` an `aria-label` that names the callout ("Dismiss retention warning") when a page can show more than one.
- On dismiss, move focus to a sensible nearby element. Otherwise focus falls back to the page body.
- Keep the DOM order `CalloutIcon`, `CalloutContent`, `CalloutActions`, `CalloutClose`. It is the reading and tab order, and the layout depends on it.

`LemonBanner` map: `type` info/warning/success → same `tone`, error → `destructive`, ai → `info` with a sparkles icon in `CalloutIcon`; children → `CalloutDescription`; `action` → `Button variant="outline"` in `CalloutActions`; `onClose` / `dismissKey` → `CalloutClose` + caller state; `icon` → `CalloutIcon` children; `hideIcon` → leave out `CalloutIcon`.

### Avatar

Compose `Avatar > AvatarImage + AvatarFallback`. The fallback (initials or a bare lucide icon — don't `size-*` it) shows when there's no image or the image errors. `size="xs"` (1.25rem), `"sm"` (1.5rem), default (2rem), or `"lg"` (2.35rem). For a clickable profile avatar, pass `render={<a href="…" />}` (or `<button />`) — the avatar renders as that element and gains pointer + focus ring; the `AvatarImage` `alt` becomes the link's accessible name, so keep it meaningful.

```tsx
<Avatar>
  <AvatarImage src={user.avatarUrl} alt={user.name} />
  <AvatarFallback>{initials}</AvatarFallback>
</Avatar>
```

`AvatarGroup` lays Avatars out in a row — gapped by default, or `stacked` to overlap them. The leftmost avatar sits on top (so a leading `+N` count reads in front). Hovering (or focusing) a stacked group spreads it back to the inline gap; the spread is a `transform`, so the container box never changes and nothing reflows — the avatars slide out over the space beside them. `reverse` mirrors it: the pile anchors to its right edge, the rightmost avatar sits on top, and it spreads left (use it at the right end of a row so it grows inward). `size` on the group forwards to bare Avatar children and tunes the overlap; a non-Avatar child (a `+N` count built from a styled `AvatarFallback`) passes through untouched — put it first (default) or last (`reverse`) so it sits on top. The stacked ring defaults to the app background; on a different surface (a `Card`), override `--quill-avatar-ring` so it matches, e.g. `className="[--quill-avatar-ring:var(--card)]"`.

```tsx
<AvatarGroup stacked size="sm">
  {members.map((m) => (
    <Avatar key={m.id}>
      <AvatarImage src={m.avatarUrl} alt={m.name} />
      <AvatarFallback>{m.initials}</AvatarFallback>
    </Avatar>
  ))}
</AvatarGroup>
```

### Thread item (chat feed row)

A feed-style message row — Slack-like channel surfaces where every message aligns start. Use `ChatBubble`/`ChatMessage` for conversational back-and-forth instead. The row highlights on hover/focus-within and reveals `ThreadItemActions` (a `role="toolbar"`, hidden with opacity so its buttons stay tabbable). The toolbar is a Base UI Toolbar — one tab stop, arrow keys rove between actions. Fill it with `ThreadItemAction` — a Button wrapped in a Tooltip where `label` is both the `aria-label` and the tooltip content (one source of truth); it forwards all Button props including `render` (`render={<a href="…" />}` for a link action) and forwards its ref, so it also works as a render target (`DropdownMenuTrigger render={<ThreadItemAction …/>}`). `ThreadItemActions` carries its own `TooltipProvider`, so the tooltips work without app-root setup; a `ThreadItemAction` used outside the toolbar (e.g. an add-reaction button in `ThreadItemReactions`) needs a `TooltipProvider` ancestor. Don't hand-roll `Tooltip > Button` pairs inside the toolbar. The toolbar stays shown while a menu or popover opened from it is open, so don't add hover workarounds for that. `ThreadItemReaction` is a Base UI Toggle (`pressed`/`onPressedChange`); give it an `aria-label` with the emoji name + count and wrap the glyph in `ThreadItemReactionEmoji` (aria-hidden). `ThreadItemAuthor` and `ThreadItemReplies` accept `render` (author as profile link/button via `render={<a href="…" />}` — it keeps the foreground name color with underline on hover, never link-tinted; replies as link); `ThreadItemReplies` is a Button (variant `default`) stretched to the content column. On continuation rows (same author), drop the header and put a `ThreadItemTimestamp` in the gutter — it shows only while the row is hovered/focused — and start the body with an `sr-only` author span so screen readers still hear who is speaking. Decide which rows are continuations with `isThreadItemContinuation(previous, entry)` (same `authorKey`, within `THREAD_ITEM_CONTINUATION_WINDOW_MS`), and check any extra conditions of your own, such as a badge that must keep its header, before calling it.

`ThreadItemHeader` is an open flex row — put author meta (a `Badge`, a bot tag) between the author and timestamp. Inside `ThreadItemBody`, use `ThreadItemMention` for @mentions (a tinted pill; `render={<button />}` to open a profile) and `ThreadItemLink` for inline links. For image/file previews, use `ThreadItemAttachment` (a Base UI Collapsible, open by default) > `ThreadItemAttachmentTrigger` (the filename + rotating chevron, `aria-expanded` built in) + `ThreadItemAttachmentContent` > `ThreadItemAttachmentImage` (framed `img` — `alt` is required by the type).

```tsx
<ThreadItemBody>
  <ThreadItemMention render={<button type="button" />}>@Adam L</ThreadItemMention> why this checkbox? See{' '}
  <ThreadItemLink href="/docs">the docs</ThreadItemLink>.
</ThreadItemBody>
<ThreadItemAttachment>
  <ThreadItemAttachmentTrigger>image.png</ThreadItemAttachmentTrigger>
  <ThreadItemAttachmentContent>
    <ThreadItemAttachmentImage src={url} alt="Screenshot of the setting" />
  </ThreadItemAttachmentContent>
</ThreadItemAttachment>
```

```tsx
<ThreadItemGroup>
  <ThreadItem>
    <ThreadItemGutter>
      <Avatar>…</Avatar>
    </ThreadItemGutter>
    <ThreadItemContent>
      <ThreadItemHeader>
        <ThreadItemAuthor>Adam L</ThreadItemAuthor>
        <ThreadItemTimestamp dateTime="2026-07-01T16:23:00">4:23 PM</ThreadItemTimestamp>
      </ThreadItemHeader>
      <ThreadItemBody>Message text…</ThreadItemBody>
      <ThreadItemReactions>
        <ThreadItemReaction pressed={pressed} onPressedChange={setPressed} aria-label="Victory hand, 1 reaction">
          <ThreadItemReactionEmoji>✌️</ThreadItemReactionEmoji>1
        </ThreadItemReaction>
        <ThreadItemAction label="Add reaction" className="rounded-full">
          <SmilePlusIcon />
        </ThreadItemAction>
      </ThreadItemReactions>
      <ThreadItemReplies onClick={openThread}>
        <AvatarGroup size="xs">…</AvatarGroup>
        <ThreadItemRepliesLabel>1 reply</ThreadItemRepliesLabel>
        <ThreadItemRepliesMeta>Today at 4:40 PM</ThreadItemRepliesMeta>
      </ThreadItemReplies>
    </ThreadItemContent>
    <ThreadItemActions>
      <ThreadItemAction label="Add reaction">
        <SmilePlusIcon />
      </ThreadItemAction>
      <ThreadItemAction label="More actions">
        <EllipsisVerticalIcon />
      </ThreadItemAction>
    </ThreadItemActions>
  </ThreadItem>
</ThreadItemGroup>
```

### Chat disclosures — Marker and TaskList

Two primitives share a row, a rail, a chevron, and a shimmer (`chat/lib/disclosure.css`), plus a status bullet (`chat/lib/status.css`):

| Primitive      | Use when                                                                          |
| -------------- | --------------------------------------------------------------------------------- |
| `ChatMarker`   | Anything an agent did — a note, one tool call, or a group of them                 |
| `ChatTaskList` | A plan worked through — many steps, an aggregate count, each with its own outcome |

Two shared classes carry the state vocabulary, and both handle `prefers-reduced-motion`:

- `quill-shimmer` — "this is live". A cross-cutting utility, not a chat class; see Utilities below. `ChatMarkerContent` applies it from `status`, and an active `ChatTask` applies it too.
- `quill-chat-bullet` — the leading status icon on `ChatSource` and `ChatTask`. Put `data-status` **on the bullet itself**; `done` tints `--success-foreground`, `failed`/`error` tint `--destructive-foreground`.
- `quill-chat-swap` — a leading slot showing a state icon at rest and a chevron on hover/focus (`ChatTaskList`'s header). Compose `quill-chat-swap` > `quill-chat-swap__icon` + `quill-chat-swap__chevron`; the row supplies `quill-chat-row--interactive` for the hover scope. Cross-fades rather than `display`-swapping, so an icon carrying the bullet's reveal animation doesn't replay it on every hover-out.

**Status tokens are fill/ink pairs, not shades.** `--success`/`--destructive` are backgrounds; the ink that reads on a surface is the `-foreground` half. Tinting an icon `--success` gives you pale-green-on-white.

**Never style a chat row's descendants from the row.** These nest — a group's body holds markers, sources, whole lists — so `.block[data-status] .thing` and `.block a` reach straight into children that own their own state. This has caused real bugs: an errored group painted its succeeded rows' bullets red, and the marker's bare `svg` rule outranked `ChatSource`'s smaller out-arrow. Scope to the row's own slots (`__content`, `__icon`) or put the attribute on the element being styled.

**Base UI triggers are never natively `disabled`** — an inert trigger gets `aria-disabled="true"` and keeps its tab stop, so it stays reachable by screen readers. CSS must gate on `:not([aria-disabled='true'])`, never `:not(:disabled)`, which matches everything and silently does nothing.

### Chat marker (everything an agent did)

One row at three fill levels. Resist splitting them apart again — they were separate primitives once and the seams cost more than they bought.

- A **note** is the flat row: icon + text, nothing to open.
- A **tool call** adds `status` (`running` shimmers the content, `error` turns the row destructive, `done` keeps the value) and usually a `ChatMarkerValue` for the argument it acted on. The value is quoted by CSS, so it can't ship without its quotes.
- A **group** passes `body` and drops the icon: the row is the joined-up summary, and the calls behind it are markers of their own inside. No single icon is honest about several tools at once, which is why the icon is a slot you fill rather than a fixture.

With a body the row becomes a Collapsible trigger — the chevron hugs the end of the text and only shows on hover/focus or when open, so a transcript of these doesn't read as a wall of controls. `defaultOpen` is the app's grouping decision; `open`/`onOpenChange` are there for the rare case the app drives it.

**A group's status is its own, not its children's.** An errored group tints only its row; the rows inside keep their outcomes, so the call that succeeded still reads as a success.

```tsx
<ChatMarker
  status="done"
  defaultOpen
  body={
    <>
      <ChatMarker>
        <ChatMarkerIcon>
          <FileIcon />
        </ChatMarkerIcon>
        <ChatMarkerContent>Read auth/middleware.ts</ChatMarkerContent>
      </ChatMarker>
      {/* …one marker per call */}
    </>
  }
>
  <ChatMarkerContent>Read 2 files · Edited 1 file · Ran 1 command</ChatMarkerContent>
</ChatMarker>
```

When the tool returned pages, fill the body with `ChatSourceList` > `ChatSource` instead of markers. `status` walks a row through the fetch — `pending` (dashed ring) → `loading` (`ChatGlobe`) → `done` (green check). The app owns when each row moves. An `href` makes the row a link with a hover out-arrow; without one it's static text.

```tsx
<ChatMarker
  status={running ? 'running' : 'done'}
  defaultOpen
  body={
    <ChatSourceList>
      {sites.map((site) => (
        <ChatSource key={site.url} status={site.status} href={`https://${site.url}`}>
          <ChatSourceTitle>{site.title}</ChatSourceTitle>
          <ChatSourceUrl>{site.url}</ChatSourceUrl>
        </ChatSource>
      ))}
    </ChatSourceList>
  }
>
  <ChatMarkerContent>
    {running ? 'Searching' : `Searched ${sites.length} sources`}
    <ChatMarkerValue>{query}</ChatMarkerValue>
  </ChatMarkerContent>
</ChatMarker>
```

`ChatGlobe` is exported on its own: a globe whose meridians sweep, for when you can say _what_ is loading rather than only that something is (`Spinner` covers the rest). It sizes and tints from its container like any icon. It animates with SMIL, which **CSS cannot disable** — it reads `useReducedMotion()` and renders a still globe instead. The hook is exported. Reach for it only where a media query can't reach, such as Web Animations API calls or timers; CSS is the right place for everything else.

### Chat task list (a plan, worked through)

The checklist an agent is following. The header shows where it's up to at a glance — a list icon before anything starts, a ring that fills as steps land, a check once they all have — beside a `2/5` count whose digits roll. It doubles as the disclosure affordance: hovering swaps it for a chevron. `ChatTask` carries its own `status`: `pending` (dashed), `active` (arrow, label shimmers), `done` (green check), `failed` (red X, destructive label). `ChatTaskDetail` is what the step produced — a duration, an exit code, the line explaining a failure.

Steps **wrap** by default: a step's text is the point of the row, so clipping it is the caller's call, not the primitive's. Pass `truncate` to clamp one to a single line — the label and its detail clip together, so the ellipsis lands wherever the room runs out. Either way the bullet stays on the first line rather than floating into the middle of a wrapped paragraph.

The list holds no state: `value`/`total` are the app's count, and nothing is inferred from the children, because only the app knows which step is running or why one broke. The header can't drift from the count beside it — both read the same context.

**Setting up a sandbox is this primitive, not a variant of it.** A checklist is a checklist; the sandbox is its own copy plus `ChatTaskDetail` and a `failed` step. Don't add a `variant` prop for a product's wording.

```tsx
<ChatTaskList value={2} total={5} defaultOpen>
  <ChatTaskListTrigger>
    <ChatTaskListProgress />
    <ChatTaskListLabel>Setting up sandbox</ChatTaskListLabel>
    <ChatTaskListCount />
  </ChatTaskListTrigger>
  <ChatTaskListContent>
    <ChatTask status="done">
      Pull image
      <ChatTaskDetail>node:22 · 1.2s</ChatTaskDetail>
    </ChatTask>
    <ChatTask status="failed">
      Start services
      <ChatTaskDetail>exit 1: port 8000 already in use</ChatTaskDetail>
    </ChatTask>
    <ChatTask status="pending">Run migrations</ChatTask>
  </ChatTaskListContent>
</ChatTaskList>
```

### Questionnaire (a run of questions, one at a time)

The form an agent puts up when it needs the user to decide before it can carry on.
Behavior comes from the headless `@shadcn/react/questionnaire` engine, which owns ordering, the active item, answers, validation, progress, navigation, and the answer shortcuts.
Everything else stays the surrounding surface's: closing, persistence, transport, and branching.

Define the questions once and pass them as `items`, then map the same array into the parts — `items` is what lets the engine render the active question, the progress, the actions, and the shortcut keys on the first paint.
Answers come back through `FormData` on submit: `get(name)` for one, `getAll(name)` for a `multiple` item.
Skipped items don't appear at all.

```tsx
<Questionnaire items={questions} onSubmit={handleSubmit}>
  <QuestionnaireProgress />
  {questions.map((question) => (
    <QuestionnaireItem key={question.name} name={question.name} required={question.required}>
      <QuestionnaireTitle>{question.prompt}</QuestionnaireTitle>
      <QuestionnaireDescription>{question.description}</QuestionnaireDescription>
      <QuestionnaireChoices>
        {question.choices.map((choice) => (
          <QuestionnaireChoice key={choice.value} value={choice.value}>
            {choice.label}
            <QuestionnaireChoiceDescription>{choice.description}</QuestionnaireChoiceDescription>
          </QuestionnaireChoice>
        ))}
        <QuestionnaireInput aria-label="Another answer" placeholder="Type another answer…" />
      </QuestionnaireChoices>
      <QuestionnaireError />
    </QuestionnaireItem>
  ))}
  <QuestionnaireActions>
    <QuestionnairePrevious />
    <QuestionnaireSkip />
    <QuestionnaireNext />
    <QuestionnaireSubmit />
  </QuestionnaireActions>
</Questionnaire>
```

- **`QuestionnaireChoice` assembles its own row** — the overlaid native radio/checkbox, the indicator, the label, and the shortcut key. Write only the answer's text; add `QuestionnaireChoiceDescription` for a muted second line. `multiple` on the item swaps radios for checkboxes and the indicator's dot for a check.
- **`QuestionnaireInput` always needs an accessible name.** A placeholder is not a label — pass `aria-label` or point `aria-labelledby` at a visible one. It shares the item's `name`, so typing in it replaces whatever choice was picked. It renders as an `InputGroup` wearing a choice's indicator, filled once there's text and tinted like a picked row — the indicator takes its shape from the choices beside it, round for radios and square for checkboxes. Pass `render` to replace the whole row.
- **Next and Submit stay disabled until the active question has an answer.** The engine refuses an unanswered question on submit, optional ones included, so the buttons match it; Skip is the way past an optional one. A keyboard submit still runs validation and shows `QuestionnaireError`.
- **`QuestionnaireActions` is layout only** — a three-column row that pins Previous to the start and hugs Skip and Next/Submit to the end, so buttons don't move as they appear and disappear. It holds no state.
- **Branching is the app's.** A question that no longer applies gets `disabled`, which drops it out of the order, the progress count, and the validation pass. Same for controlled navigation: pass `item`/`onItemChange` to send the user back to a question that failed the app's own checks, and `invalid` plus `QuestionnaireError` children to say why.
- Only the active item is visible — the engine hides and inerts the rest, so every question stays mounted and keeps its answer. Don't unmount them yourself.
- `shortcuts="letters"` / `"numbers"` puts a key on each answer. Picking by key doesn't advance; typing in a text field pauses them.
- **Tabs across the top are the same controlled navigation**, for a short run the user should see whole before committing: hold the active question's name in state, pass it as both the root's `item` and the `Tabs` `value`, and take `onItemChange` and `onValueChange` back into it. Read each item's `onStatusChange` to show a check in its tab — keep the icon mounted and `invisible` until the answer lands, tinted `text-success-foreground`, so the label doesn't shift. Keep the tabs outside the form — inside it they are one more stop between a question and its answers, and their buttons take part in the form. In a `Card` that means the card wraps the questionnaire: tabs in `CardHeader`, then the root with `className="contents"` around `CardContent` and `CardFooter`.
- Inside a `Dialog`, put `className="contents"` on the root so the header, body, and footer stay in the dialog's own grid (and keep their padding and dividers) while the form still wraps the submit button. Cancel and dismiss remain the dialog's. Drop `QuestionnaireActions` there and put the navigation buttons straight into `DialogFooter` next to the `DialogClose`, the way every other dialog does — the footer is already the button row, and nesting the actions grid inside it doubles the gap.

### Highlight

A marker-pen tint over inline text — a pale background with the text in the same hue.
The colors (`orange` default, `red`, `yellow`, `green`, `blue`, `purple`) are decorative, with no meaning; use `Badge` for status.
It renders a `<mark>` and never changes layout: the tint bleeds a little past the text through padding that a matching negative margin cancels, so wrapping lines break exactly where they would without it.

`animate` draws it like a marker stroke the first time it scrolls into view.
The stroke covers one line before it starts the next, and the text takes the highlight color as the stroke passes it.
The stroke length scales with the text length; override it with `duration`, and stagger several with `delay` (both in ms).
Reduced motion shows the finished highlight at once.

```tsx
<Heading size="2xl">
  Make your product{' '}
  <Highlight color="blue" animate>
    self-driving
  </Highlight>
</Heading>
```

### Keyboard Shortcuts

```tsx
<KbdGroup>
  <Kbd>Cmd</Kbd>
  <KbdText>+</KbdText>
  <Kbd>K</Kbd>
</KbdGroup>
```

### Resizable Panels

```tsx
<ResizablePanelGroup direction="horizontal">
  <ResizablePanel defaultSize={50}>Left panel</ResizablePanel>
  <ResizableHandle withHandle />
  <ResizablePanel defaultSize={50}>Right panel</ResizablePanel>
</ResizablePanelGroup>
```

`ResizableHandle` forwards its ref, so it can be a `TooltipTrigger` render target. It shows `col-resize` or `row-resize` on hover. While a drag is in progress it keeps its hover look, and every element shows `grabbing`, even when the pointer leaves it. `ResizablePanelGroup` turns off the library's own drag cursors for this, so don't pass `disableCursor={false}`. Double-clicking it resets the panels on either side to their default sizes.

For an edge that resizes something outside a panel group, such as a popup, use `ResizeGrip`. `size="sm"` is a shorter, thinner handle for a tight edge. It has the handle's look and no behavior: the caller runs the drag. It forwards its ref, so it can be a `TooltipTrigger` render target. Set `--quill-resizable-hit-size` to widen the hit area, and pass `className="bg-transparent"` when a border already draws the line.

A grip that sits on a 1px border is as wide as the border, so align its edge with the border's edge (`end-0`) and do not translate it by half its width. That shift puts the pill half a pixel off the line.
Keep the grip above the border's layer, or the line draws across the pill.
Keep its hit area clear of a neighboring scrollbar: in a gap narrower than the hit area, set `--quill-resizable-hit-size` to the gap's width.

### Scroll Area

```tsx
<ScrollArea className="h-72">
  {/* long content */}
  <ScrollBar orientation="vertical" />
</ScrollArea>
```

Disable scroll shadows: `<ScrollArea scrollShadows={false}>`

### Pagination

Presentational, stateless parts — you own the page state. `getPaginationRange(pageCount, pageIndex)` returns 0-based page indices and `'ellipsis'` tokens (first/last + a sibling window) for large counts.
Numbered buttons keep the compact single-digit width and expand for longer page numbers.

```tsx
const range = getPaginationRange(pageCount, pageIndex)
;<Pagination>
  <PaginationContent>
    <PaginationItem>
      <PaginationPrevious disabled={pageIndex === 0} onClick={() => setPage(pageIndex - 1)} />
    </PaginationItem>
    {range.map((item, i) =>
      item === 'ellipsis' ? (
        <PaginationItem key={`e-${i}`}>
          <PaginationEllipsis />
        </PaginationItem>
      ) : (
        <PaginationItem key={item}>
          <PaginationButton isActive={item === pageIndex} onClick={() => setPage(item)}>
            {item + 1}
          </PaginationButton>
        </PaginationItem>
      )
    )}
    <PaginationItem>
      <PaginationNext disabled={pageIndex === pageCount - 1} onClick={() => setPage(pageIndex + 1)} />
    </PaginationItem>
  </PaginationContent>
</Pagination>
```

`DataTable` (quill-components) wires this onto TanStack pagination — pass `pageSize` to opt in.

### Table

Compose `Table > TableHeader/TableBody/TableFooter > TableRow > TableHead/TableCell`. Per-cell options on `TableHead`/`TableCell`: `sticky="left" | "right"` (frozen column), `align="left" | "center" | "right"` (horizontal), `valign="top" | "middle" | "bottom"` (vertical), `expand` (absorb leftover width). `align` also positions an inline-flex header Button. On `Table`: `stickyHeader` (or `"page"`) for a sticky header, `fullWidth` to fill the container — pair `fullWidth` with `expand` on one column to choose which one stretches, `size="sm"` to tighten head/cell inline padding to `0.75rem` (from `1rem`) for dense tables and to align edge columns with a `Card size="sm"`.

For resizable columns, pass `columnWidths` on `Table`, one width in pixels per column, and put a `TableColumnResizer` last in each `TableHead`: `<Table columnWidths={[width, 200]}><TableHead>Name<TableColumnResizer value={width} onValueCommitted={setWidth} min={80} /></TableHead>`. `Table` owns the rest: the `<col>` widths, the table's width as their sum, clipping the cells, and moving the column on each frame of a drag. A drag never renders: `onValueCommitted` reports the width once, when it ends, and the `columnWidths` you pass must then follow it. `onReset` runs on a double click. In a `fullWidth` table, end each row with `<TableCell filler />` and the header with `<TableHead filler />`, to fill the space the columns leave. `columnWidths="content"` keeps the columns fitting their content until you pass the array. A `DataTable` does all of this with `resizableColumns`, so reach for this only in a table built from the primitives.

**Backgrounds: transparent by default, opaque when sticky.** Plain cells and headers are transparent, so a `Table` inherits whatever surface it sits on (inside a `Card`, a tinted panel). Sticky parts (`stickyHeader`, `stickyHeader="page"`, `sticky="left"/"right"`) get an opaque background automatically — they'd otherwise bleed scrolled-under content — so you don't add `bg-background` yourself. It defaults to the app background; if the table sits on a different surface, override the inherited `--quill-table-sticky-bg` custom property on the `Table` so the frozen cells match — e.g. inside a `Card`, `className="[--quill-table-sticky-bg:var(--card)]"`.

**Bounding the height — `h-*` or `max-h-*` both scroll.** A height class on the `Table` (it lands on the root wrapper) makes the body scroll past that height; pair it with `stickyHeader` to freeze the header. Both a definite height (`h-96`) and a bare cap (`max-h-[44rem]`) work — the scroll viewport reads the cap through `max-height: inherit`, so `max-h-*` no longer clips rows without a scrollbar.

**Empty state — use `TableEmpty`, not a hand-rolled cell.** Drop `TableEmpty` in where a `TableBody` would go; it renders its own `tbody > tr > td` with a full-span `colSpan` (defaults huge, browsers clamp to the real column count) and centers its content. Put `<Empty>` or plain text inside — no manual `colSpan`, no `h-full`. To make it fill the body area, give the `Table` a height (e.g. `className="h-full"` with a height-bounded container); otherwise it sizes to its content. Don't put an `<Empty>` (a `div`) as a direct child of `Table` — that's invalid table markup and the browser hoists it out of the grid.

```tsx
<Table fullWidth className="h-full">
  <TableHeader>{/* … */}</TableHeader>
  <TableEmpty>
    <Empty>
      <EmptyHeader>
        <EmptyMedia variant="icon">
          <InboxIcon />
        </EmptyMedia>
        <EmptyTitle>No members yet</EmptyTitle>
        <EmptyDescription>Invite teammates to start collaborating.</EmptyDescription>
      </EmptyHeader>
      <EmptyContent>
        <Button>Invite member</Button>
      </EmptyContent>
    </Empty>
  </TableEmpty>
</Table>
```

**Table in a Card — let the table own the edges.** A `Table` sits flush inside a `Card` because its cells are transparent (they inherit the card surface). Pass `flush` on the `Card` so the table reaches the card's rounded edges with no double padding (it drops the card's section gap + bottom padding and the `CardContent`'s inline padding — no `className` needed on either), and use `fullWidth` on the `Table`. For an empty/loading table that should fill a tall card, build the height chain `Card min-h-* → CardContent flex-1 → Table h-full` so `TableEmpty` stretches to the body area. Inside a `Card size="sm"`, also pass `size="sm"` on the `Table` so its edge columns line up with the card's tighter `0.75rem` inline padding (header title, footer).

```tsx
<Card size="sm" flush>
  <CardHeader>
    <CardTitle>Members</CardTitle>
  </CardHeader>
  <CardContent>
    <Table size="sm" fullWidth>
      {/* … */}
    </Table>
  </CardContent>
</Card>
```

### Menubar

```tsx
<Menubar>
  <MenubarMenu>
    <MenubarTrigger>File</MenubarTrigger>
    <MenubarContent>
      <MenubarItem>
        New Tab <MenubarShortcut>Cmd+T</MenubarShortcut>
      </MenubarItem>
      <MenubarSeparator />
      <MenubarSub>
        <MenubarSubTrigger>Share</MenubarSubTrigger>
        <MenubarSubContent>
          <MenubarItem>Email</MenubarItem>
        </MenubarSubContent>
      </MenubarSub>
    </MenubarContent>
  </MenubarMenu>
</Menubar>
```

MenubarItem wraps DropdownMenuItem, so the same item API applies — including `variant="destructive"` (Button's filled destructive look).

### Toast

Add `<ToastProvider />` once at app root (see Setup), then call `toast` with an options object — not a string:

```tsx
import { toast } from '@posthog/quill-primitives'

toast({ title: 'Hello world' })
toast.success({ title: 'Saved successfully' })
toast.error({ title: 'Something went wrong', description: 'Try again later' })

// Loading → resolve by id
const id = toast.loading({ title: 'Processing...' })
toast.update(id, { type: 'success', title: 'Done' })
toast.dismiss(id)

// With an action button
toast({ title: 'Item archived', action: { label: 'Undo', onClick: () => restore() } })
```

Several toasts stack: the newest in front, older ones peeking out behind it, spread apart on hover.
`<ToastProvider placement="top-center">` puts the stack at the top of the screen, clear of a phone's bottom tab bar; the default is `bottom-right`.

The title and description are selectable, so a user can copy an error message out of a toast, while the rest of the card is not, so a drag across it still reads as swipe-to-dismiss.
Custom content you put inside a `ToastCard` needs `data-base-ui-swipe-ignore` for the same treatment, or Base UI takes a drag on it as a swipe and suppresses the selection.

`anchoredToast` positions a toast next to an element instead of stacking it in the corner. It takes the same
options plus an anchor. An anchored toast with an action also gets a close button, so give it `timeout: 0`
when the user needs time to decide:

```tsx
import { anchoredToast } from '@posthog/quill-primitives'

anchoredToast({ description: 'Copied!', anchor: buttonRef.current })
anchoredToast({
  title: 'Event deleted',
  anchor: buttonRef.current,
  timeout: 0,
  action: { label: 'Undo', onClick: () => restore() },
})
```

### Theme Toggle

```tsx
import { useTheme } from '@posthog/quill-primitives'

function ThemeToggle() {
  const { theme, setTheme } = useTheme()
  return (
    <Button variant="outline" onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')}>
      {theme === 'dark' ? 'Light' : 'Dark'}
    </Button>
  )
}
```

Note: pressing `d` also toggles theme (skipped when focus is in input fields).

---

## Spacing and layout

Quill spacing uses a 4px base (`gap-1` = 4px, `gap-2` = 8px, `gap-4` = 16px). These rules are the conventions the stories actually follow:

### Text sizes

- `--text-ui` (13px) is the primary UI text: controls, list rows, chat rows, and the body text of cards, dialogs, drawers, popovers and tooltips.
- `--text-sm` (14px) is chat message text: `ChatMessage` and `ChatBubble` content, so a conversation reads at body size beside its 13px rows.
- `--text-xs` (12px) is secondary text: descriptions, labels, field errors, tables, and `sm` controls. Chat is the exception, and uses `--text-ui` for its help, error and meta text too.
- In component CSS, write `var(--text-ui, 0.8125rem)`. Set `--text-ui` on an ancestor to rescale the primary text together.

### Between siblings — use gap, never margins

- `gap-2` — the default between related sibling controls, in rows and stacks: button rows, checkbox + label, icon + text. When unsure, use `gap-2`.
- `gap-1` — tight pairs only: a label and its inline meta/hint.
- `gap-4` — between sections: stacked form fields (FieldGroup's built-in default), dialog body sections, page regions.
- `gap-px` — packed menu-like lists on a `bg-muted` surface (1px visual seams).
- `gap-0` / `<ItemGroup combined>` / `<CardGroup>` — merged lists and stacked cards with shared borders.

Don't space siblings with `mt-*`/`mb-*` — put `flex flex-col gap-*` (or `flex gap-*`) on the parent.

### Don't re-pad primitive internals

Primitives carry their own padding and heights. Adding `p-*`/`h-*` via `className` on top of them fights the system:

| Primitive                          | Built-in                                                                              |
| ---------------------------------- | ------------------------------------------------------------------------------------- |
| Button                             | h-7 px-2 (default), h-6 (sm), h-5 (xs), h-8 (lg); gap-2 icon spacing                  |
| Input / InputGroup                 | h-8, px-2; `size="sm"` is h-7, to sit in a row with default-size Buttons              |
| Card / CardHeader / CardContent    | 1rem block + inline padding, gap-4 between sections (0.75rem / gap-3 for `size="sm"`) |
| Menu popups (Dropdown/Context/...) | p-1 scroller; items pad themselves                                                    |
| Item                               | py-2.5 px-3 (default/sm), py-2 px-2.5 (xs)                                            |
| Field / FieldGroup                 | gap-y-1 within a field, gap-4 between fields                                          |

Sanctioned escape hatches (the only padding overrides the stories use):

- `p-0` on `DialogContent` when an inner component (e.g. a Combobox list) should consume the full dialog.
- `p-0` on `Item size="xs"` in dense nested contexts (inside table cells, combobox rows).
- `ml-auto` to push an element to the end of a flex row (alignment, not spacing).

### Width and containers

- Constrain single-column forms and lists: `w-full max-w-sm` is the standard.
- Fixed sidebars/navs: explicit width (`w-[200px]`-ish), content area `flex-1`.
- `flex flex-col` is the default layout; reach for `grid` only for genuinely two-dimensional layouts.
- Tailwind utilities only — no inline styles; semantic tokens (`bg-muted`, `text-muted-foreground`) — never raw colors.

---

## Utilities

Cross-cutting classes that aren't any component's. They ship with the package (`styles/utilities.css`, loaded from `index.ts`), so they're available to any element in a quill app.

### `quill-shimmer`

Live text: a highlight sweeping a line to say work is still in flight. Put it on any text — a `Text`, a bare `<span>`, a component's label.

```tsx
<Text size="sm" className="quill-shimmer">
  Deploying…
</Text>
```

- **It owns `color`.** The gradient is clipped to the glyphs, so the text must be transparent for the sweep to show. That's also why the rule is **unlayered** — inside `@layer components` any `text-*` utility beat it and silently painted over the animation. Unlayered beats every layer, so it now composes with utility colors; don't reintroduce a `color` on the same element expecting it to win.
- **Text only.** `background-clip: text` can't reach an SVG stroke, so an icon needs its own treatment.
- **Retune** with `--quill-shimmer-base` / `--quill-shimmer-highlight`; defaults read as muted brightening to full.
- Reduced motion hands the color back rather than just stopping — otherwise the text would stay invisible.

### `quill-scroll-fade`

Edge fades for a scroller that keeps a visible scrollbar. Put it on the scrolling element.

```tsx
<div className="quill-scroll-fade overflow-y-auto [--quill-scroll-fade-top-offset:1.25rem]">{/* rows */}</div>
```

- **Use it instead of `scroll-mask-*` when the scrollbar shows.** A mask fades everything the scroller paints, its scrollbar included. These fades are sticky gradients inside the content box, which ends at the scrollbar.
- **Tune** with `--quill-scroll-fade-size` (default `1rem`), `--quill-scroll-fade-top-offset` (start the top fade below a sticky header, so the header stays solid) and `--quill-scroll-fade-color` (default `--card`; it must match the scroller's background).
- Each fade shows only while content is past its edge, driven by scroll-driven animations. Firefox and reduced motion get no fade, and the content scrolls normally.
- Keep block padding off the scroller: the fades stick inside its padding, so `py-*` there leaves a strip of unfaded content at each edge. Put the padding on a wrapper inside it.
- It sets `scroll-padding-block` from the offset and size, so a row scrolled into view stops clear of the fades and the header. A `scroll-p*` utility overrides it.

### `quill-fade-cycle`

One cycle of a rotating example, such as the `is:` hint in a search placeholder: it fades and slides in over 250ms, holds, then fades out over 200ms (2.5s in all).

- Rotate a list by remounting on `key` and moving to the next item in `onAnimationEnd`. Count cycles, not indexes, so returning to the first item still animates.
- Add `quill-fade-cycle--settled` to the first item only: it shows at once instead of fading in each time its surface opens.
- Reduced motion drops the animation, so `animationend` never fires and the first item stays. See the `AnimatedPlaceholder` story in Input.

### Inverted surface — `data-quill-inverted`

A container in the opposite theme: a dark floating selection bar in light mode, a light one in dark mode.
Put `data-quill-inverted` on the container and paint it with `bg-background text-foreground`.

```tsx
<div data-quill-inverted className="flex items-center gap-2 rounded-lg bg-background px-3 py-2 text-foreground">
  <Text size="sm">3 tables selected</Text>
  <Button variant="outline">Export</Button>
  <Button variant="primary">Certify</Button>
</div>
```

- **Every token in the subtree takes the other mode's value**, including on elements that set `data-quill` themselves, such as Button. So Button variants, `Text variant="muted"`, Checkbox and focus rings stay legible with no per-component overrides.
- The rule ships in the token CSS (`color-system.css` and the scoped variant), not in `primitives.css`.
- Portaled popups (menus, tooltips) open outside the subtree, so they keep the page theme.
- The `dark:` variant and `.dark` component rules still follow the page theme. Keep them out of an inverted subtree.

---

## Icons

Primitives size and lay out their own icons — drop a bare lucide icon in as a child and it just works:

```tsx
<Button>
  <Copy />
  Copy
</Button>
```

Each container's CSS handles `flex-shrink: 0` and the per-context size via `svg:not([class*='size-'])` selectors (or the `[&_svg:not([class*="size-"])]:size-*` Tailwind equivalent):

| Context                               | Icon size           |
| ------------------------------------- | ------------------- |
| Button                                | 1rem (size-4)       |
| Menu items (Dropdown/Context/Menubar) | 0.875rem (size-3.5) |
| TabsTrigger                           | 0.75rem (size-3)    |

Whether a labelled Button or menu item takes a leading icon, a trailing icon or neither is a fixed decision order, shown in the `Examples/Icon rules` story: reveals options or navigates → trailing icon; familiar symbol → leading icon; one of a group of actions → leading icon on every action in the group; otherwise no icon. The trailing `…` is a separate check: an action that needs more input before it runs ends with `…`, with or without a leading icon. A trailing icon and `…` never go together, and a confirm-only destructive action takes no `…`.

**Don't add `size-*` classes to icons inside primitives.** The `:not([class*='size-'])` guard means an explicit `size-*` class is treated as a deliberate override and the component's sizing steps aside — so reserve it for the rare case where you genuinely need a different size. Color also inherits (`currentColor`), so don't set icon colors either; variants tint their icons themselves.

---

## Rules

1. **Use Field for forms** — don't compose raw Label + Input, use Field > FieldLabel + Input + FieldDescription/FieldError
2. **Wrap app with providers** — ThemeProvider at root, TooltipProvider if using tooltips, ToastProvider if using toasts
3. **Badge variants are semantic** — info (blue), warning (yellow), success (green), completed (purple, terminal done state e.g. merged PRs), destructive (red), default (neutral)
4. **Use `render` on triggers** — DialogTrigger, PopoverTrigger, TooltipTrigger, DrawerTrigger accept `render` to render as the child element
5. **DropdownMenuItem has variants** — use `variant="destructive"` for dangerous actions; default is `"default"`
6. **Alert dialog footers confirm with `destructive-outline`** — `destructive` is for the trigger that opens the confirmation and for destructive menu items; inside an AlertDialog footer the confirm button is `destructive-outline` beside an `outline` Cancel
7. **Prefer composition over props** — use CardHeader > CardTitle instead of `<Card title="...">`
8. **Use `cn()` for class overrides** — import from `@posthog/quill-primitives` to merge Tailwind classes safely
9. **Follow the spacing conventions** — see Spacing and layout above; `gap-2` between related siblings, `gap-4` between sections, never re-pad primitive internals
10. **Use `loading` on submit buttons** — any Button that triggers a network request must pass `loading` while the request is in flight; it blocks activation (guarding double-submission) and overlays a spinner without changing the button's width, while staying focusable for screen readers (`aria-disabled` + `aria-busy`, not the native `disabled` attribute)
11. **Don't size or color icons inside primitives** — see Icons above; component CSS sizes bare svg children per context, and `currentColor` handles tinting
