# Blocks — Agent Reference

Quick-reference for AI agents using `@posthog/quill-blocks` — product-level patterns built from quill components and primitives. Read `../primitives/AGENTS.md` and `../components/AGENTS.md` first for the parts a block holds.

A block is an opinionated shape that every product surface shares, such as a page header. Reusable UI built only on Base UI belongs in `primitives`. A composition of primitives with its own logic belongs in `components`. Blocks are Tailwind only, with no `.css` file.

## Exports

- `PageHeader`, `PageHeaderTitleRow`, `PageHeaderTitle`, `PageHeaderMenus`, `PageHeaderActions`, `PageHeaderDescription`, `PageHeaderTabRow`, `PageHeaderTabs`, `PageHeaderValues`, `PageHeaderTabActions`, `PageHeaderAction` — the header at the top of a page

## PageHeader

```tsx
<PageHeader>
  <PageHeaderTitleRow>
    <PageHeaderTitle>
      <Breadcrumb>
        <BreadcrumbList>
          <BreadcrumbItem>
            <BreadcrumbLink render={<Link to={urls.dashboards()} />}>
              <LayoutDashboardIcon />
              <BreadcrumbText>Dashboards</BreadcrumbText>
            </BreadcrumbLink>
          </BreadcrumbItem>
          <BreadcrumbSeparator />
          <BreadcrumbItem>
            <EditableText aria-label="Name" value={name} onSave={rename} render={<h1 />} />
          </BreadcrumbItem>
        </BreadcrumbList>
      </Breadcrumb>
      <SwitcherMenu
        trigger={switchButton}
        groups={dashboards}
        value={id}
        onSelect={open}
        emptyLabel="No dashboard matches"
      />
    </PageHeaderTitle>
    <PageHeaderMenus>
      <SearchableMenubar>{/* SearchableMenubarMenu per menu */}</SearchableMenubar>
    </PageHeaderMenus>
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
    <PageHeaderValues>{/* a date range, a toggle */}</PageHeaderValues>
    <PageHeaderTabActions>
      <PageHeaderAction label="Refresh" icon={<RefreshCwIcon />} onClick={refresh} />
    </PageHeaderTabActions>
  </PageHeaderTabRow>
</PageHeader>
```

Rules:

- Use the parts in this order, and leave out any the page does not need. A page with no tabs has no `PageHeaderTabRow`, and a page with no description has no `PageHeaderDescription`.
- The title row is 42px, or 68px with a description. The tab row is 38px. The header draws borders between its rows and under itself, and one divider between `PageHeaderValues` and `PageHeaderTabActions`. Add no other borders or separators.
- Controls in a row share one height, whatever size they were given: 28px in the title row and 24px in the tab row. An icon-only button stays square.
- Put the primary action last in `PageHeaderActions`, and at most one.
- The header folds by its own width, not the viewport's, so it folds the same way beside a side panel:
  - Below 768px, a crumb with an icon keeps only the icon, and the `SearchableMenubar` folds into one "Menu".
  - Below 576px, the title row keeps only its last action, and the "Menu" button moves beside it. Put every other action in the menus too, so it stays reachable.
  - Below 576px, the `PageHeaderAction` children of `PageHeaderTabActions` move into a ⋮ menu. Other children of it hide at that width, so write tab actions as `PageHeaderAction`.
- The tabs scroll sideways when the row runs out of room. They only pick a value: render the selected tab's content below the header, or route to it.
- Write the header's menus with `SearchableMenubar`, the name with `EditableText` and the switcher with `SwitcherMenu`. The folds target their `data-slot` attributes.

## Maintenance

When adding or changing a block here, update this guide in the same PR and add a story next to the block.
