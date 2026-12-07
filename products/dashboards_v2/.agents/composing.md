# Composing the primitives in another product

Read this before you put a dashboard, a tile or a filter bar on another product's page.
Paths are relative to `products/dashboards_v2/frontend/`.
`scene/DashboardScene.tsx` is the full example of a host, with saving, filters and real queries.

## The parts a host supplies

| Part                | What it is                                                         | Where it comes from                                          |
| ------------------- | ------------------------------------------------------------------ | ------------------------------------------------------------ |
| The document        | A `Dashboard` as JSON (`dashboard/document/dashboardSchema.ts`)    | Your own code, a fixture, a saved board or a URL             |
| The panel types     | `PanelType[]`, such as `createChartPanel(...)` and `markdownPanel` | Built in, or your own through `/adding-dashboard-v2-content` |
| The query runner    | A `RunQuery` (`query/queryTypes.ts`) that returns `DataFrame`s     | Your product, passed to `createChartPanel({ runQuery })`     |
| State and callbacks | `onEdit`, `activeTabId`, `filters`, `history`                      | Leave out any of them that you do not need                   |

Keep `dashboard`, `panels` and `filters` the same between renders, such as module constants or `useMemo` values.
A new one re-renders every tile.

## A read-only dashboard from JSON

A product that only gives a JSON document gets a dashboard with tabs, a grid and charts.
Nothing loads it from a board, and nothing saves it.

```tsx
import { DashboardView } from 'products/dashboards_v2/frontend/dashboard/core/DashboardView'
import { dashboardFromJson } from 'products/dashboards_v2/frontend/dashboard/document/dashboardFromJson'
import { createChartPanel } from 'products/dashboards_v2/frontend/panels/chart/createChartPanel'
import { markdownPanel } from 'products/dashboards_v2/frontend/panels/markdown/markdownSpec'

const PANELS = [createChartPanel({ runQuery: runMyQuery }), markdownPanel]

const MY_DASHBOARD = {
  version: 2,
  title: 'Service health',
  tabs: [
    {
      id: 'overview',
      title: 'Overview',
      tiles: [
        {
          id: 'requests',
          place: { x: 0, y: 0, w: 16, h: 14 },
          panel: {
            type: 'chart',
            title: 'Requests',
            config: {
              query: { language: 'hogql', query: 'select toStartOfHour(timestamp), count() from events group by 1' },
              viz: { type: 'line' },
            },
          },
        },
        {
          id: 'note',
          place: { x: 16, y: 0, w: 8, h: 14 },
          panel: { type: 'markdown', config: { text: 'Alerts page at 1% errors.' } },
        },
      ],
    },
  ],
}

const { dashboard, problems } = dashboardFromJson(MY_DASHBOARD, PANELS)

export function ServiceHealth(): JSX.Element | null {
  return dashboard && <DashboardView dashboard={dashboard} panels={PANELS} surface="my-product" />
}
```

- The grid is 24 columns wide. `place` is in grid cells.
- `dashboard` is null only when the JSON does not have the shape of a dashboard. A panel that fails its own type's check still renders, and its tile says why.
- `problems` lists each problem with its `path`, such as `tabs[0].tiles[1].panel.config.query`. Assert it is empty in a test of your JSON, so a typo fails CI instead of showing a broken tile.
- `query.language` is `hogql`, `query` (a `QuerySchema` node), `promql` or `logql`. Your runner decides which languages it runs.
- `config.project`, or `project` on one of `config.targets`, is the id of the project a query reads. Left out, the query reads the project your runner was made for. `createQueryBatchRunner` runs a query in another project only when its `allowsProject` option accepts it, so pass a check that keeps queries inside the viewer's organization. A refused project, or one the viewer cannot access, shows an error on that tile only.
- With no `runQuery`, nothing runs. `createChartPanel({ sampleData: true })` draws made-up data, for a story or an empty project.

## Run your own queries

A runner gets the panel's query, the time range around it, the filters with a value and the `project` when the panel names one, and returns frames.
The dashboard never fetches data itself.

```tsx
const runMyQuery: RunQuery = async ({ query, time, filters }, signal) => {
  const rows = await fetchMyMetrics(query, time, filters, { signal })
  return {
    frames: [
      {
        name: 'Requests',
        fields: [
          { name: 'time', type: 'time', values: rows.map((row) => row.ts) },
          { name: 'count', type: 'number', values: rows.map((row) => row.count) },
        ],
      },
    ],
  }
}
```

Reject with an `AbortError` once `signal` aborts. Set `fetchedAt` when your result can come from a cache, so the tile can show how fresh it is.

## An editable dashboard that is not saved

Pass `onEdit` and the dashboard can be arranged. Keep the result in React state, and save it only if your product wants to.

```tsx
const SIZE_OF = sizeOfPanels(PANELS)

function MyEditableDashboard({ initial }: { initial: Dashboard }): JSX.Element {
  const { dashboard, record, undo, redo, canUndo, canRedo } = useDashboardHistory(initial)
  return (
    <DashboardView
      dashboard={dashboard}
      panels={PANELS}
      onEdit={(edit, view) => record(applyEdit(dashboard, edit, SIZE_OF, view))}
      history={{ canUndo, canRedo, onUndo: undo, onRedo: redo }}
      surface="my-product"
    />
  )
}
```

To save, write `dashboard` wherever your product keeps it. `dashboard/saved/savedDashboardLogic.ts` is one way to save it as a board, not a requirement.

When your product's backend stores the document, check it first with `prepare` from `products.board_specs.backend.facade.api`. It runs the checks in the order that is safe and raises `BoardSpecInvalid` for a document a board would refuse.
Import these from `board_specs`, never from `dashboards`. `board_specs` is a foundation product, so it imports no feature product and closes no package cycle.

## Filters and the time range

`useFiltersController(kinds)` gives one controller for the filter bar and the time range picker.
The time range is a kind of filter too: pass `createTimeFilter({ timezone })` in `kinds`, or use `analyticsFilterKinds({ timezone })` for PostHog's event queries, which includes it.
The document's `filters` list says which of those kinds this dashboard has, and `showFilterBar: true` shows them to viewers. A `{ type: 'time' }` entry shows the picker, and its `config.default` is the range charts run on until a viewer picks one.
[filters.md](filters.md) covers the filter kinds, breakdowns, and how your runner applies them.

```tsx
const KINDS = [createTimeFilter({ timezone: 'UTC' }), ...MY_FILTER_KINDS]

const filters = useFiltersController(KINDS)
return <DashboardView dashboard={dashboard} panels={PANELS} filters={filters} timezone="UTC" surface="my-product" />
```

Pass the project's `timezone` to `DashboardView` too, so chart axes read in it even without a time filter.

```ts
filters: [{ id: 'time', type: 'time', config: { default: { from: 'now-24h', to: 'now' } } }]
```

A chart can override the filters and time range around it. [filters.md](filters.md) covers how, in "Per-chart overrides".

A chart's `config.click` sets what a click on a pie slice or bar list row does: `menu` lists every action from `createChartPanel({ clickActions })`, an action's key runs that one, `none` turns clicks off, and left out it follows `createChartPanel({ defaultClick })`. A Shift, ⌘ or Ctrl click always opens every action as a menu. A query whose rows don't name their property, such as SQL, sets `clickProperty` to the property each label is a value of.

With no `filters`, `refresh` or `history`, the dashboard shows no filter bar, picker, refresh button or undo.
With no `onEdit`, it is read-only. With no `onActiveTabChange`, it keeps the shown tab itself.

## One panel on a page

Render `ContentTile` (`tiles/core/ContentTile.tsx`) with one panel and the panel types that can draw it.
No dashboard, grid or controller is needed.

```tsx
const PANELS = [createChartPanel({ runQuery: runMyQuery })]

const errorRate = {
    type: 'chart',
    title: 'Error rate',
    config: { query: { language: 'hogql', query: 'select ...' }, viz: { type: 'metric', options: { format: 'percentage' } } },
}

<FiltersContext.Provider value={{ time: { from: 'now-7d', to: 'now' }, filters: [] }}>
    <ContentTile panel={errorRate} panels={PANELS} />
</FiltersContext.Provider>
```

- Wrap it in `FiltersContext` only to give a time range or filters. Without it, the query runs on the panel's `timeOverride`.
- Wrap it in `PanelHostContext` only to pass a refresh count down.
- A tile menu takes `actions` for what the tile does to itself. A tile on its own leaves out `placementActions`, which move or remove it in a grid.

## Your own kind of chart

A chart's query and its drawing are separate: `config.viz.type` picks a kind of chart, and every kind draws the same `DataFrame`s.
Add a kind when your product needs a chart no built-in kind draws, such as a heatmap with its own latency buckets. `DEFAULT_VIZ_TYPES` in `panels/chart/createChartPanel.tsx` lists the built-in kinds.
Add a panel type instead only when the content is not a query result, such as a list of traces with its own loading. Use `/adding-dashboard-v2-content` for that.

## Your own component in a tile

Use `/adding-dashboard-v2-content` to add one or to migrate an existing component.

To show your product's own React components in tiles, put them in a content package in your product's own folder, pass `createCustomPanel({ packages })` in the panel list, and name a content in the tile's `config.content` as `<namespace>/<name>`:

```ts
// products/web_analytics/frontend/dashboard/webAnalyticsContents.ts
export const webAnalyticsContents = defineContentPackage('web-analytics', {
  'browser-filter': { Component: BrowserFilter, size: { w: 8, h: 8, minW: 6, minH: 6 } },
})

const panels = [createChartPanel({ runQuery }), createCustomPanel({ packages: [webAnalyticsContents] })]
// A tile names it as { type: 'custom', config: { content: 'web-analytics/browser-filter' } }
```

- Documents save the full name, so renaming a namespace or a content breaks saved dashboards.
- Two packages with one namespace throw when the panel type is made.
- Load each `Component` with `React.lazy`, so code that only checks documents never loads it.
- By default a content has no menu entries and cannot be dragged, resized, moved or removed. Set `movable`, `duplicable`, `backgroundColor` or `menuActions` to opt in. `backgroundColor` adds Background to the menu, which a section, chart and text tile always have. `duplicable` adds Duplicate to the menu, which every other panel type has unless its spec's `duplicable` returns false. A duplicated section leaves out the tiles that cannot be duplicated, and says which. None is a permission: anyone who can edit the dashboard's JSON can still move, copy or remove the tile.
- Set `showOnInteractiveOnly` to leave the tile out of images and printed pages.
- Set `keepMounted` when the component holds state a person would lose when the tile scrolls out of view.
- A content that differs between tiles takes props. Wrap it in `defineContent({ propsSchema, Component })`, and a tile saves the values as `config: { content: 'apm/slow-spans', props: { service: 'checkout' } }`. The props are checked against the schema before the component gets them.
- A component reads the dashboard's filters from `FiltersContext`, and changes them through the controller in `FilterControlsContext`, or the time range through `useTimeFilter()`.

Split the kind in two files, as `panels/chart/viz/metric/` does. The spec has no component, so code outside the browser can validate a document without loading React.

```ts
// latencyHeatmapSpec.ts
export const latencyHeatmapOptionsSchema = z.strictObject({
  buckets: z.int().positive().optional().describe('Buckets'),
})

export type LatencyHeatmapOptions = z.infer<typeof latencyHeatmapOptionsSchema>

export const latencyHeatmapSpec: VizSpec<LatencyHeatmapOptions> = {
  type: 'latency-heatmap',
  label: 'Latency heatmap',
  size: { w: 12, h: 12, minW: 6, minH: 6 },
  optionsSchema: latencyHeatmapOptionsSchema,
}
```

```tsx
// Load the drawing code the first time a tile draws this kind.
const LatencyHeatmap = lazyWithRetry(() => import('./LatencyHeatmap').then((m) => ({ default: m.LatencyHeatmap })))

const APM_PANELS = [
  createChartPanel({
    runQuery: runApmQuery,
    extraVizTypes: [defineViz({ ...latencyHeatmapSpec, Component: LatencyHeatmap })],
  }),
]
```

- `Component` gets `{ frames, options }` and only runs when there are rows to draw. Loading, empty and error come from the chart states.
- With `editor` on, the Edit panel also draws each kind as a small preview, from the frames of the chart being edited. So `Component` can get the result of a query written for another kind. Set `isEmpty` to say when the kind has nothing to draw from a result, and its preview then shows sample data.
- Set `Loading`, `Empty`, `Error`, `SampleData` or `isEmpty` on the kind to replace one state for it only. Pass `states` to `createChartPanel` to replace them for every built-in kind.
- An extra kind with the `type` of a built-in kind replaces it.
- An option gets a control in the tile's Edit panel from its type: a switch for a boolean, a dropdown for an enum, and a field for a number or a string. A boolean or enum option also gets an entry in the chart options menu. `.describe('Label')` sets its label in both. When the description is a sentence, give the label with `.meta({ title: 'Label', description })`. Without either, the label is the capitalized key.
- An option of another type, such as a list of thresholds, needs its own form. Name the form in the kind's `optionEditors`, by option, and it shows in the menu and the Edit panel.
- An object option holds options of its own, saved as `yAxis: { max: 10 }`. `.meta({ group: 'Y-axis' })` on an option, or on the object around several, puts them in a row of their own under Display options in the Edit panel.
- The chart options menu lists only the options without a group, so it stays short. Grouped options are set in the Edit panel.
- `.meta({ advanced: true })` marks fine-tuning that a page offers only when its host asks for it. On an object option it covers the options inside, and one of them can set `advanced: false`.
- `.meta({ default })` says what the chart draws while the option is unset, so its control shows that and not "off". `.meta({ labels: { log: 'Logarithmic' } })` names an enum's choices.
- `panels/chart/options/timeSeriesOptions.ts` has the options the built-in time series kinds share, in pieces such as `legendOptions` and `lineAxisOptions`. Spread the pieces your chart draws with into its schema, and `timeSeriesConfig` gives the matching quill-charts config. Their names follow quill-charts' own, so add an option there only when the chart component takes that setting.
- Set `ignoredOptions(options)` to name the options your chart ignores while the others are as given, such as a legend on horizontal bars. The menu and the Edit panel leave them out.
- A switch of kind keeps the options the new kind also has, such as the legend's position, and drops the rest.
- A document that names a kind the host did not pass still loads, and its tile says the kind is unknown.

### Color a tile from its data

`backgroundColor` colors a chart's tile from the data it drew: `createChartPanel({ backgroundColor: ({ panel, frames }) => ... })` returns a `css` value from `ACCENT_COLORS`, any CSS color, or null. A custom content does the same from inside its component with `useTileBackground(color)`. Both win over the color a person picked.
A panel puts a warning icon next to its tile's title with `useTileWarning({ title, items })`, such as for the queries of a chart that failed. The hook returns false in a tile without a title bar, so the panel shows the warning itself.

### Add to the chart menu

`menuActions` gets every chart's menu with the chart's own entries, and returns the menu to show.
Find an entry by its `key` (listed on `MenuAction` in `menu/menuAction.ts`) to remove or move it.

```tsx
createChartPanel({
  runQuery: runApmQuery,
  menuActions: (actions, { panel, disabledReason }) => [
    ...actions.filter((action) => action.key !== 'chart-type'),
    {
      key: 'open-in-traces',
      label: 'Open in traces',
      dataAttr: 'apm-open-in-traces',
      group: 'view',
      disabledReason: null,
      onSelect: () => router.actions.push(tracesUrlFor(panel.config)),
    },
  ],
})
```

Pass `editor: true` to give every chart tile an Edit button beside its menu button. It opens the panel beside the dashboard where a person changes the kind of chart and its options. It is not a menu entry, so `tileActions` cannot remove it, and removing `chart-type` from the menu does not stop a person switching the kind there. It is disabled when `disabledReasonFor('setPanelConfig')` gives a reason, and left out for a tile whose settings are not valid.

Use `setConfig` from the second argument for an entry that changes the chart. It saves as one undo step. Pass the context's `disabledReason` on that entry, so it is disabled when the person cannot edit.

### Choose the display options a page offers

`displayOptions` on `createChartPanel` sets which options the Edit panel offers and what they default to.

```ts
createChartPanel({
  runQuery: runApmQuery,
  editor: true,
  displayOptions: {
    shown: 'all',
    hidden: ['orientation'],
    defaults: { legend: { position: 'right' }, stroke: { width: 1 } },
    byType: { pie: { defaults: { legend: { position: 'bottom' } } } },
  },
})
```

- An option is everyday unless its schema marks it with `.meta({ advanced: true })`. A page offers the everyday ones.
- `shown` adds advanced options: `'all'`, or a list of names. A name such as `stroke` covers everything under it.
- `hidden` takes options away, advanced or not.
- Both lists apply to any option, wherever it sits in the Edit panel.
- Hiding an option only hides its control. A dashboard that sets it still draws with it.
- `defaults` apply while a dashboard has not set the option, and the control shows them. A default reaches every kind of chart that has the option.
- `byType` sets any of these for a single kind, by its `type`. Its `shown` and `hidden` replace the general lists, and its `defaults` go on top of the general ones.
- The same dashboard can look different on two hosts, because each brings its own defaults.

## Charts outside the app theme

Charts take their theme from the nearest quill `ChartThemeProvider`, or else from the quill CSS variables.
Wrap your page in `ChartThemeProvider` with the app theme (`useChartTheme` from `lib/charts/hooks`) to get the app's tooltip z-index above overlays.
