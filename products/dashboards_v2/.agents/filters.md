# Filters, breakdowns and the time range

Read this before you add or change a kind of filter, change how a chart combines filters, or change how a query runner applies them.
Paths are relative to `products/dashboards_v2/frontend/`.

## How filters reach a query

- **The host supplies the kinds.** A dashboard has only the kinds of filter the host passes to `useFiltersController(kinds)`. Property, select, breakdown and time are built in, and a product can add its own.
- **The document saves which filters exist, not their values.** `filters` in the document lists each filter's `type`, `label` and `config`. Each viewer picks their own values, which a host may keep in the URL.
- **The host decides which kinds it supports, and the document decides whether it shows filters.** The filter bar shows only when the host passes `kinds` and the document has a `filters` list. An empty list shows the bar with nothing picked, and no list shows no bar. One host shows many dashboards, and an editor turns filters on for one of them from the dashboard menu.
- **The runner applies them.** A chart sends its applied filters on `QueryRequest.filters`, and the host's `RunQuery` applies the kinds it understands. A kind the runner does not know changes nothing.
- **The time range is a kind of filter** (`createTimeFilter`). A `{ type: 'time' }` entry in `filters` shows the picker, and `config.default` holds the range charts run on until a viewer picks one. A dashboard holds at most one. Its spec sets `pinned`, so the bar draws it in the row rather than in the list of filters. Its range reaches panels as their time, never as an applied filter. `time` in a chart's `ignoredFilterTypes` keeps the chart on its own range.

## Kinds of filter

A kind is split like a panel type, so code outside the browser can validate a document:

- `<kind>FilterSpec.ts` holds the `FilterSpec`: `type`, `addFilterOptions`, `configSchema`, `valueSchema` and `fieldOf`. No React.
- `create<Kind>Filter.ts` adds the `Control`, and optionally a `Picker`, through `defineFilter`.

Rules:

- `type`, every config field and the value's shape are saved in documents and URLs. Renaming one breaks them.
- `valueSchema` checks every value from a URL or a chart's `filterOverrides`. A value it rejects is dropped, never sent to a runner.
- `pinned: true` draws the filter in the row itself rather than in the list of filters.
- `fieldOf(config)` names what the filter narrows. A dashboard holds one filter per field, so two filters never disagree on one property.
- Filter controls keep their drafts to themselves. Only a picked value goes to the controller (see `performance.md`).

## Breakdowns

A breakdown splits a chart into one series per value of a property. It is a filter kind (`filters/breakdown/`), not a chart option:

- A dashboard holds at most one breakdown (`fieldOf` returns a constant). Its value lists up to three properties in order; a single `{ type, key }` is the older saved shape, which `breakdownPicks` still reads.
- Trends splits by every picked property (`breakdowns`). Funnels and Retention take only the first.
- A chart's own breakdown in `filterOverrides` wins over the dashboard's (`panelFilters` in `query/panelFilters.ts`).
- A kind of chart that cannot split, such as a metric or gauge, lists `breakdown` in its `VizSpec.ignoredFilterTypes`. A chart can also list it in its own `config.ignoredFilterTypes`.
- `analyticsBreakdownFilter` turns it into a `breakdownFilter` for Trends, Funnels and Retention queries. Other query kinds ignore it.
- The batch runner sends it as the target's `filters.breakdown_filter`, which the endpoint applies as a v1 dashboard filter.

## Variables

A variable is a kind of filter (`filters/variable/`) whose value goes into a query's text, where other filters narrow its rows.

- The document saves its definition in `config`: `name`, `source` (`custom`, `textbox`, `interval` or `query`), and `options`, `query`, `multi` and `includeAll` as the source needs. `valueType` (`number` or `boolean`) makes SQL bind a pick as that type rather than text. A viewer picks `{ values, all? }`.
- Queries refer to it by `name`: `$name` in PromQL, `{variables.name}` in HogQL, which is a SQL variable's `code_name`.
- `createVariableFilter({ loadOptions })` makes the kind. `loadOptions` runs a `query` variable's options query in the host's language. Left out, the editor doesn't offer `query`.
- The kind has an `Editor`, so an editor adds a variable from the add menu and changes it from its pill (the `updateFilter` edit). Its "Type in SQL" sets `valueType`. Any kind can offer an `Editor` the same way.
- `appliedVariables(filters, queryText)` gives a runner the picked variables by name, keeping only the ones the query names so other charts keep their cache key. The shape is `MetricsVariableValue`, plus `multi` and `valueType`, which the endpoint drops for PromQL.
- The batch endpoint fills `$name` in PromQL, turns `{variables.name}` in a HogQL target into a bound value (a list for several values or All), and sets each SQL variable a query node declares with the same `code_name`.
- All over a fixed list sends every option, because SQL can't match everything.
- `config.default` is the value until a viewer picks one, through the spec's `defaultValue`. Any kind can set a default the same way.
- The Grafana importer turns custom, interval, text box and query variables into variable filters with their saved value as the default, and leaves `$name` in PromQL. LogQL and constants still get the saved value written in.
- The PostHog importer turns each SQL variable the v1 dashboard sets, or a tile's query names, into a variable filter: a List keeps its options or options query, a Boolean becomes a `true`/`false` list, and the rest are text boxes. The default is the dashboard's value, or else the value its tiles were saved with. A Number or Boolean variable gets a `valueType`, which the batch endpoint uses to bind a pick as a number or a boolean.

## Presets

A preset is a named set of filter values, such as "Paid traffic", that a viewer applies in one pick (`filters/presets/filterPresets.ts`).

- The host supplies them as `presets` on its `FiltersController`. With none, the bar has no Presets menu.
- Each entry is a filter and its value. A board filter on the same field (`findFilterOn`) gets the value.
- A field the board has no filter on gets a filter for this viewer only, with an id starting `preset:`. It is never saved, so the bar offers no edit, remove or move for it.
- Applying a preset replaces every value: filters it doesn't name are cleared, except the date range, which stays unless the preset sets it. Locked filters keep theirs unless the person can change locked filters.
- The menu names the preset whose values match the current ones.

## Per-panel overrides

A panel type that runs queries takes overrides through `query/panelFilters.ts`: it spreads `panelFiltersConfigShape` into its `configSchema`, sets `savedFilters: savedOverrideFilters`, and reads its time and filters from `usePanelFilters(config, ignoredTypes)`. Charts and session recordings do. Other panel types, custom content included, read `FiltersContext` as it is.
A panel sets them in its `config`:

- `filterOverrides.values` adds filters of its own. Its own breakdown wins over the dashboard's. With `replace: true`, it uses only its own and ignores the dashboard's.
- `ignoredFilterTypes` drops kinds of filter, such as `['breakdown']` or `['time']`.
- A `time` entry in `filterOverrides.values` fixes the panel's range, so the picker no longer changes it. It needs no time kind on the host, and a panel takes one. Read and set it with `ownTime` and `withOwnTime`.

```ts
config: {
  query: { ... },
  viz: { type: 'line' },
  filterOverrides: {
    values: [
      { type: 'property', config: { key: '$browser', source: 'event' }, value: [{ operator: 'exact', value: ['Chrome'] }] },
      { type: 'time', config: {}, value: { from: 'now-30d', to: 'now' } },
    ],
  },
  ignoredFilterTypes: ['breakdown'],
}
```

- An override is applied only when one of the host's filter kinds accepts its `config` and `value`. Otherwise it is dropped, and the tile shows how many it ignored. A host with no filter kinds drops them all.
- A chart holds at most 20 overrides.
- A chart's own breakdown replaces the dashboard's, because a query splits by one property.

`panelFilters` works out what one panel sends, in this order:

1. The dashboard's filters that have a value.
2. The chart's overrides on top, or alone with `replace: true`.
3. `ignoredFilterTypes` from the chart and from its kind of chart, removed last.

The time range follows its own order: the panel's own `time` override, then the picked range, then the time filter's `config.default`, then the query's own saved range. `'time'` in `ignoredFilterTypes` skips the middle two.

## Analytics queries

`filters/analytics/` is the set for PostHog's own event queries:

- `analyticsFilterKinds({ timezone })` gives the time, property and breakdown kinds, with the common web properties featured. Pass the project's timezone, and keep the result stable between renders.
- `analyticsPropertyFilters(filters)` turns applied property and select filters into `properties` entries for a `QuerySchema` node.
- `analyticsBreakdownFilter(filters, kind)` turns the breakdown into a `breakdownFilter`.

A product with its own query language, such as PromQL for APM, writes its own runner and reads `QueryRequest.filters` itself.

## Panels that change filters

A panel reads the applied filters from `FiltersContext`. One that changes them, such as a chart click or a custom control, uses the controller in `FilterControlsContext`, or `useTimeFilter()` for the range.
Both are missing when the host has no filters, and `useTimeFilter()` is also missing when the document has no time filter, so the control shows a `disabledReason` then.
