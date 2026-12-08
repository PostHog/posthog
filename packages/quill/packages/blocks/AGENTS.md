# Blocks — Agent Reference

Quick-reference for AI agents using `@posthog/quill-blocks` — product-level patterns built from quill components and primitives. Read `../primitives/AGENTS.md` and `../components/AGENTS.md` first for the parts a block holds.

A block is an opinionated shape that every product surface shares, such as a page header. Reusable UI built only on Base UI belongs in `primitives`. A composition of primitives with its own logic belongs in `components`. Blocks are Tailwind only, with no `.css` file.

## Exports

- `PageHeader`, `PageHeaderTitleRow`, `PageHeaderTitle`, `PageHeaderMenus`, `PageHeaderActions`, `PageHeaderDescription`, `PageHeaderFacts`, `PageHeaderTabRow`, `PageHeaderTabs`, `PageHeaderTabActions`, `PageHeaderAction` — the header at the top of a page

## PageHeader

Use it once per page, at the top. A scene in the app does not render it: the scene calls `SceneTitleSection`, which picks the LemonUI or the quill header from `today-rail-nav` in one place. Not for a section inside a page or a step of a flow, such as onboarding: use `Heading`. Not for a card or a dialog: use `CardHeader` or `DialogHeader`.

```tsx
<PageHeader>
  <PageHeaderTitleRow>
    <PageHeaderTitle>
      <Breadcrumb>
        <BreadcrumbList>
          <BreadcrumbItem>
            <BreadcrumbLink collapsible render={<Link to={urls.dashboards()} />}>
              <LayoutDashboardIcon />
              <BreadcrumbText>Dashboards</BreadcrumbText>
            </BreadcrumbLink>
          </BreadcrumbItem>
          <BreadcrumbSeparator />
          <BreadcrumbItem>
            <EditableText aria-label="Name" value={name} onSave={rename} render={<h1 aria-current="page" />} />
          </BreadcrumbItem>
        </BreadcrumbList>
      </Breadcrumb>
      <SwitcherMenu
        trigger={switchButton}
        groups={dashboards}
        value={id}
        onSelect={open}
        emptyText="No dashboard matches"
      />
    </PageHeaderTitle>
    <PageHeaderMenus>{/* SearchableMenubarMenu per menu, Help last */}</PageHeaderMenus>
    <PageHeaderActions>
      <Button variant="outline">Share</Button>
      <Button variant="primary">Edit layout</Button>
    </PageHeaderActions>
  </PageHeaderTitleRow>
  <PageHeaderDescription>
    <EditableText
      aria-label="Description"
      size="sm"
      value={description}
      onSave={describe}
      placeholder="Add a description"
    />
  </PageHeaderDescription>
  <PageHeaderTabRow>
    <PageHeaderTabs value={tab} onValueChange={setTab}>
      <TabsTrigger value="overview">Overview</TabsTrigger>
      <TabsTrigger value="alerts">Alerts</TabsTrigger>
    </PageHeaderTabs>
    <PageHeaderTabActions>
      <PageHeaderAction label="Refresh" icon={<RefreshCwIcon />} onClick={refresh} />
    </PageHeaderTabActions>
  </PageHeaderTabRow>
</PageHeader>
```

### Constraints

The header names the page and reaches what it can do.
Each constraint protects two limits: the title row is one 42px line, and the header still works 480px wide.

1. **Fixed slots, in order, and nothing else.** The title row holds the name (crumbs, the `h1`, the switcher), the menus and the actions. Under it comes one line, the description or the facts, then the tab row. Leave out a slot the page does not need. Add no other rows, borders or controls.
2. **The menus are the complete list.** Every action on the page is a menu item: the primary, state changes such as Enable or Resolve, property edits such as status or assignee, and Delete at the bottom of File. Help is always the last menu and holds the page's docs. The title row and the tab row only repeat the most used ones, because below 576px those fold away and only the menus stay.
3. **Every page has one primary, and every action has a label.** At most three actions, with one `primary`, placed last. The primary is the only action left below 576px, so it is the page's main job. When the main job is unclear, pick the action people use most on the page, from its usage events. A labeled `Toggle` counts as an action. Pickers, inputs and destructive actions are menu items, not actions.
4. **The name is the only heading, and state sits beside it.** One `h1`. The thing's state, such as Draft or Running, is one `Badge` after the name and switcher. An on/off state can be a labeled `Toggle` among the actions instead, such as Enabled. Change the state from the menus too.
5. **The second row is one line, on the same left edge as the others.** `PageHeaderDescription` holds the description as an `EditableText`. `PageHeaderFacts` holds short facts, such as an ID or a date, as `Badge` children. The header puts the crumb icon, the description text, the first fact and the first tab label on one line, so add no padding of your own. Neither row holds buttons or popovers: copying an ID or listing them all is a menu item or a tab.
6. **Tabs pick a view, and tab actions act on it.** Tabs only pick a value: render the selected tab's content below the header, or route to it. Tab actions are `PageHeaderAction` buttons for the selected tab's content, such as Refresh or Export. Filters belong in the page body, above what they filter.
7. **The header folds by its width, not its content.** It folds at 768px and 576px whatever the parts hold, so constraints 3 and 5 are what keep the name readable between those widths.

When a page has more than fits, it still fits one of these constraints:

| The page has                                           | Where it goes                                                                                                                           |
| ------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------- |
| An on/off state, such as an enabled destination        | A `Badge` after the name, or a labeled `Toggle` among the actions. Enable or Disable is in Edit either way                              |
| Property pickers, such as status, severity or assignee | Edit submenus. The one that is the thing's state is also its badge. The others belong in the page body                                  |
| Delete or Archive                                      | The bottom of File, with `variant="destructive"`                                                                                        |
| Pin or favorite                                        | A "Pinned" checkbox item in Edit                                                                                                        |
| No obvious main job, such as a person                  | Still one `primary`: the action people use most on the page                                                                             |
| Metadata, such as IDs, first seen or last edited       | `PageHeaderFacts`. Presence and live data belong in the page body                                                                       |
| Filters                                                | The page body, above what they filter                                                                                                   |
| Docs                                                   | A Docs link in Help, the last menu. It opens the page's docs in a new tab, so it is not an action, and the menus keep it at every width |
| A long name, such as an error message                  | `fluid` on the name's `EditableText`, so it fills the free space before it truncates                                                    |

### Building it

- Title row buttons take the default size (28px), and the switcher takes `size="icon-sm"`. Tab actions are `PageHeaderAction`, which is 24px.
- The title row is 42px, or 68px with a description or facts. The tab row is 38px. The header draws the borders between its rows and under itself.
- Write the name as an `EditableText` with `render={<h1 aria-current="page" />}`, and the description as an `EditableText` in `PageHeaderDescription`. Leave out `onSave` where nobody can change the text, so a fixed name looks the same and is still the page's heading. A name stops at 240px unless it is `fluid`, and a cut name shows in full in a tooltip.
- Write the menus as `SearchableMenubarMenu` children of `PageHeaderMenus`, and the switcher with `SwitcherMenu`.
- Write Help as the last `SearchableMenubarMenu`. Its Docs item is a link to the page's docs that opens in a new tab, written as `../primitives/AGENTS.md` shows for a link to another site. In the app, `SceneMenuBar` adds Help to every scene, so a scene never writes its own.
- A tab action that opens a menu or popover is its trigger's `render`: `<DropdownMenuTrigger render={<PageHeaderAction label="Export" />} />`. The ⋮ menu below 576px holds only plain `PageHeaderAction` children, so this one hides at that width. Put what its menu holds in the title row's menus too.
- The header measures its own width, not the viewport's, so it folds the same way beside a side panel. Each part reads the fold from the header, with no CSS reaching into it:
  - Below 768px, a crumb marked `collapsible` keeps only its icon, and the menus fold into one "Menu". Mark the parent crumbs, not the page name.
  - Below 576px, "Menu" keeps only its icon and moves beside the last action, which is the only one the title row keeps.
  - Below 576px, the `PageHeaderAction` children of `PageHeaderTabActions` move into a ⋮ menu. Other children of it hide at that width.
- The tabs scroll sideways when the row runs out of room. Give `PageHeaderTabs` an `aria-label` that names the set of tabs, such as "Dashboard sections". `PageHeaderTabs` passes `aria-label`, `activateOnFocus` and `loopFocus` to the tab list.
- `PageHeader` renders a `<header>`. Put it inside the page's `<main>`, so it is the page's header and not a second banner for the whole app.

## Maintenance

When adding or changing a block here, update this guide in the same PR and add a story next to the block.
