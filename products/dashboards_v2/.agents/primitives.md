# Primitives

Read this before you write or review any file under `frontend/`.

A team picks only the primitives it wants and composes them anywhere, the way it uses Quill components.
A design is right when any product can take one primitive and use it without the others.

## A dashboard is a JSON document

On the client, a dashboard is one `Dashboard` document (`dashboard/document/dashboardSchema.ts`), and the primitives render whatever document they get.
The document can come from a saved board, a product's own code, a fixture, or a URL. It may never be saved at all.

- A primitive renders from the document and its props alone. It never loads or saves a document, and never needs a board id to render.
- `dashboardFromJson(json, panels)` turns a document into what `DashboardView` renders, with the problems `validateDashboard` finds. A panel that fails its own type's check still loads, and its tile says why.
- An edit gives a new document through `applyEdit`. The host decides whether to keep it, save it, or drop it.
- Saving belongs to the host. `dashboard/saved/savedDashboardLogic.ts` is one way to save a document as a board, not a requirement.
- Behavior that a document cannot describe, such as a refresh interval or a person's closed sections, stays out of the document.
- The zod schemas in `dashboardSchema.ts` are the only definition of the shape; the types are inferred from them. Change the shape there, and bump `DASHBOARD_SCHEMA_VERSION` only for a change old clients cannot read.
- Unknown fields load and survive a save, so a board saved by a newer client still opens. `validateDashboard` reports them as warnings.
- A saved document stores a panel that several tiles show once, in `panels`, and each tile points at it with `ref` (`sharedPanels.ts`). Primitives only ever see the loaded `Dashboard`, where every tile carries its whole panel.
- Every saved name is an API: panel and filter `type`s, config fields, viz kinds and custom content names. Renaming one breaks saved dashboards.

### How data flows

**Showing a dashboard.** Three inputs meet in `DashboardView`, and each panel asks the host for its data.

```mermaid
flowchart TB
    doc["Dashboard JSON<br/>(what it holds)"] --> view[DashboardView]
    host["Host props<br/>(panel types, filter kinds, RunQuery)"] --> view
    picks["Viewer's picks<br/>(filter values, time range)"] --> view
    view -- "filters + time" --> panel[Each panel]
    panel -- "query + filters + time" --> run["Host's RunQuery"]
    run -- "DataFrames" --> panel
```

**Editing a dashboard.** The view never changes the JSON itself. It hands the edit to the host, which decides whether to keep it.

```mermaid
flowchart LR
    person[Editor drags, adds, removes] --> view[DashboardView]
    view -- "onEdit(edit)" --> host[Host]
    host -- "applyEdit → new JSON" --> view
    host -. "optional" .-> save[(Save)]
```

The viewer's picks never enter the JSON. Each viewer picks their own, and the host may keep them in the URL.

## Everything is opt-in

A primitive does only what its host turned on. Leaving a prop out turns its feature off, never on.

- No `onEdit` means read-only, no `history` means no undo, no `refresh` means no refresh button.
- No filter `kinds`, or a document without a `filters` list, means no filter bar. See [filters.md](filters.md).
- A panel type exists only when the host passes it. A custom content has no menu and cannot move unless it opts in.
- When you add a feature, add it the same way: off by default, turned on by a prop, a factory option, or a document field.

## Primitives are not tied to a scene

The primitives are the grid, tiles, sections, tabs, panels, filters and the time range picker.
The `/dashboard-v2` scene is one host that composes them. It is not where they belong.

- A host picks which primitives it uses and how. It can render a full dashboard, one tile, or a filter bar over its own content.
- Components know nothing about the scene around them. They get data and callbacks through props, a `DashboardController`, or a small context such as `FiltersContext`. They never read a scene logic, the URL, feature flags or the current team.
- The host owns everything scene-specific: where the document comes from and how it is saved, who can edit it, which panel types and filter kinds exist, and how queries run. `scene/` holds that code for the `/dashboard-v2` scene, and `host/` holds PostHog wiring any host can use. No primitive imports from either.
- A primitive renders with only the providers it needs. Do not add a provider that every primitive must have before it can render.

To compose the primitives on another product's page, follow [composing.md](composing.md).

## Tiles and panels

- A tile is the container. It owns what every tile shares: where it sits in the grid, dragging and resizing, the right-click menu, and its parts and appearance. Tile code lives in `frontend/tiles/`.
- A panel is the content a tile shows, such as a chart or markdown. A team adds its own panel type through a `PanelDefinition` and passes it to the dashboard. Panel code lives in `frontend/panels/`. To add or change a panel type, use the `/adding-dashboard-v2-content` skill.
- A tile does not know which panel it holds. Behavior that only one kind of content needs goes in that panel type, not in the tile.

### Which to build for new content

Pick the first that fits:

1. **A query result** drawn as a chart, number or table: a kind of chart (`VizSpec` passed in `createChartPanel({ extraVizTypes })`). It gets queries, filters, sample data, image export and the chart menu for free. See "Your own kind of chart" in [composing.md](composing.md).
2. **A product's own component**, such as a prompt, a list with actions or a filter control: custom content in a content package. Use `/adding-dashboard-v2-content`.
3. **A new kind of content every host could use**, with its own config and loading, such as markdown: a panel type. Use `/adding-dashboard-v2-content`.

## Styling

Primitives follow quill's pattern, so a host can restyle any part of one by its class.

- Every element a primitive renders with styles gets a named class (`SectionTile__title`, `dash-ContentTile__footer`), and its styles live in the component's colocated stylesheet as plain CSS. No Tailwind utilities in `tiles/`, `grid/`, `panels/`, `menu/`, `filters/` or `dashboard/core/`. `[review]`
- A state is a modifier class (`SectionTile__header--described`) or a data attribute, not a conditional utility.
- To change a quill component's own default, such as `Metric`'s padding, pass a Tailwind utility through its `className`, as quill expects. A plain class loses to the component's own utility, which sits later in the cascade.
- Marker classes that only a selector reads, such as `TileGrid__text` and `TileGrid__zoomable`, are not styles and stay as they are.
- Host and demo code (`scene/`, `host/`, `fixtures/`, `import/`) uses Tailwind like the rest of the app.
