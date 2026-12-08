# Blocks — Agent Reference

Quick-reference for AI agents using `@posthog/quill-blocks` — product-level patterns built from quill components and primitives. Read `../primitives/AGENTS.md` and `../components/AGENTS.md` first for the parts a block holds.

A block is an opinionated shape that every product surface shares, such as a page header. Reusable UI built only on Base UI belongs in `primitives`. A composition of primitives with its own logic belongs in `components`. Blocks are Tailwind only, with no `.css` file.

## Exports

- `PageHeader`, `PageHeaderTitleRow`, `PageHeaderTitle`, `PageHeaderMenus`, `PageHeaderActions`, `PageHeaderDescription`, `PageHeaderTabRow`, `PageHeaderTabs`, `PageHeaderTabActions`, `PageHeaderAction` — the header at the top of a page

## PageHeader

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
    <PageHeaderMenus>{/* SearchableMenubarMenu per menu */}</PageHeaderMenus>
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

Rules:

- Use the parts in this order, and leave out any the page does not need. A page with no tabs has no `PageHeaderTabRow`, and a page with no description has no `PageHeaderDescription`.
- The title row is 42px, or 68px with a description. The tab row is 38px. The header draws borders between its rows and under itself. Add no other borders or separators.
- Give title row buttons the default size (28px) and the switcher `size="icon-sm"`. Write tab actions as `PageHeaderAction`, which is 24px.
- A tab action that opens a menu or popover is its trigger's `render`: `<DropdownMenuTrigger render={<PageHeaderAction label="Filters" />} />`. The ⋮ menu below 576px shows it as a plain item, so put what that menu holds in the title row's menus too.
- Put the primary action last in `PageHeaderActions`, and at most one.
- The header measures its own width, not the viewport's, so it folds the same way beside a side panel. Each part reads the fold from the header, with no CSS reaching into it:
  - Below 768px, a crumb marked `collapsible` keeps only its icon, and the menus fold into one "Menu". Mark the parent crumbs, not the page name.
  - Below 576px, "Menu" keeps only its icon and moves beside the last action, which is the only one the title row keeps. Put every other action in the menus too, so it stays reachable.
  - Below 576px, the `PageHeaderAction` children of `PageHeaderTabActions` move into a ⋮ menu. Other children of it hide at that width.
- The tabs scroll sideways when the row runs out of room. They only pick a value: render the selected tab's content below the header, or route to it.
- Write the menus as `SearchableMenubarMenu` children of `PageHeaderMenus`, the name with `EditableText` and the switcher with `SwitcherMenu`.

## Maintenance

When adding or changing a block here, update this guide in the same PR and add a story next to the block.
