# Chart types

Behavior notes for the specialized charts.
The line, bar, and combo families are covered by [axes.md](./axes.md), [bars.md](./bars.md), and the README.
Prop-level docs live on each chart's props and config interfaces.

## TimeSeriesLineChart

`LineChart` plus time-series chrome: date ticks from `xAxis.timezone` and `interval`, an interval-aware tooltip header, `goalLines`, `valueLabels`, `legend`, and the derived series configs (`confidenceIntervals`, `movingAverage`, `trendLines`).
`comparisonOf` maps comparison series keys to their primary so they render dimmed.
`percentStackView` renders area series as a 100% stack with a 0..100% axis.

Derived series: trend lines and moving averages are `overlay: true`, so they are excluded from stacking and from the baseline calculation and a projection cannot drag the axis below zero.
Confidence bands are not overlays; they represent real uncertainty whose range should still influence the axis.
Hiding a series through the legend hides everything derived from it.
Moving averages use a centered window by default. Set `alignment: 'trailing'` to average finite values from the current and preceding points, including partial windows at the start.
Point labels appear on the source series when a moving average is visible.

## ScatterChart

Takes `series: ScatterSeries[]`, each `{ key, label, points: { x, y, label?, radius?, color?, meta? }[], color?, pointRadius?, shape? }`, and no `labels`, since both axes are continuous.

- `config.xAxis` and `config.yAxis` are symmetric `ScatterAxisConfig`s (`scaleType`, `domain`, `label`, `tickFormatter`, `hide`, `startAtZero`). Both axes float to their data range by default, because forcing either to zero squashes the correlation into a corner.
- On a log axis, points with a non-positive coordinate are dropped. A pinned `domain` narrows the chart rather than the viewport: points outside it are dropped too, so nothing piles onto the plot edge at a value it does not have.
- `shape` (`circle | square | triangle | cross`) separates series without relying on color. Marker fills multiply the point color's alpha by `config.fillOpacity` (0.7); outlines preserve the color's alpha. Translucent colors dim both parts of the marker.
- Hit-testing is 2D and edge-based: the tooltip resolves the marker nearest the cursor in both axes (a large marker the cursor sits inside beats a small one whose center is nearer), and empty plot area resolves to nothing rather than to the nearest column.
- `config.isPointHighlighted` draws selection halos without replacing series or rebuilding geometry. Keep the callback stable until the selection changes.
- `onPointClick` and the `tooltip` render prop receive the resolved `ScatterPointDatum` (with its series and `meta`), not a data index. `config.tooltip` takes `enabled`, `placement`, `labelFormatter`, `xFormatter`, `yFormatter`. The default tooltip labels its two rows from the axis titles, falling back to the hovered point's series label for y and to `X` for x; a header that would repeat the y row is dropped.
- Chrome toggles are the usual `showGrid`, `showAxisLines`, `showTickMarks`, `showCrosshair`, all on by default. X ticks are resolved once per layout, so grid lines, tick marks, and labels are one set.
- `showBestFit` draws a dashed least-squares line per series, in that series' color, spanning only its own points. It is canvas, not `TrendLineOverlay`, whose regression fits y against the array index and means nothing where x is a measure. The fit runs over pixel positions, so it minimizes the right residuals on both linear and log axes, and it sees only drawn points: a series with fewer than two, or all at one x, gets no line.
- `onAreaSelect` reports the dragged rectangle through the continuous scales; see [interactions.md](./interactions.md).

## FunnelChart

A thin wrapper over grouped `BarChart` that owns the funnel look: hatched `track`, rounded and shadowed bars, percent value axis.

- `steps` is a `string[]` of display labels; duplicates are fine, bands are keyed by step index.
- Each `Series.data[stepIndex]` is the conversion from the first step as a percent (0..100). `funnelFromCounts` builds the single-series case from raw `{ label, count }` steps (a zero basis yields 0, not `NaN`).
- `onStepClick` replaces `onPointClick` and reports `{ stepIndex, converted }`; `converted: false` means the hatched drop-off track above the bar was clicked.
- `stepFooter(stepIndex)` renders per-step content in a row below the plot, pixel-aligned under each step's bars, and hides the built-in step labels. Use it for step legends richer than an axis label. A cell starts at the bars' left edge and runs over the gap to the right; set `stepFooterAlign: 'center'` in the config to center each cell on its bars instead, for centered footer content.
- Config: `hideStepLabels`, `hideValueAxis`, `barCornerRadius`, `bandPadding`, `minBarSize` (hover and click floor for near-zero bars; default `FUNNEL_MIN_BAR_SIZE` of 4px, applied with `minBarSizeScope: 'hover'` so the resting bar keeps its true size and grows to a clickable nub under the cursor; pass 0 to disable), `maxBandRange` (cluster a two or three step funnel instead of stretching it), `chartMinHeight` (floor the plot height when `stepFooter` is set, so a tall footer cannot starve the canvas to zero height in a height-constrained column), plus the usual `tooltip`, `legend`, `margins`.
- Compare mode uses `trackData` to draw a shorter period's volume gap as empty space; see [bars.md](./bars.md).

## SlopeChart

One line per series from a left "before" to a right "after"; `data` is `[start, end]`.

- `showSeriesLabels` puts the name beside each point; on collision the series with the largest change keeps its label.
- `showStartLabels` and `showEndLabels` are chart-level defaults, overridable per series via `meta.showStartLabel` and `meta.showEndLabel`. The value axis is hidden by default; the start and end labels are the readout.
- `legend: { show, position }`. Rows carry the formatted change and are ordered biggest to smallest by end value to match the lines' right-edge order.
- `valueFormatter` and `deltaFormatter` format the labels and the legend's change.
- The default tooltip orders rows biggest to smallest by the hovered point's value, so many-breakdown tooltips match the lines' vertical order, and formats with `valueFormatter` so values match the on-chart labels' units.
- `meta.incompleteEnd` dashes only the second half of that connector (the last point is the current incomplete period). The renderer splits the final segment at its midpoint via `stroke.partial.fromFraction`, so a two-point line needs no phantom interior point.
- Consumer `margins` merge over the computed label gutters; an `undefined` side keeps the gutter the labels reserved.

## PieChart

Part of whole, one value per series (`data[0]`).

- `innerRadiusRatio` makes a donut; `centerLabel` fills the hole.
- A donut hides on-slice values by default, because `centerLabel` carries its number. Set `showValueOnSlice: true` to show them.
- On-slice labels via `showLabelOnSlice` and `showValueOnSlice`, positioned with `labelRadiusRatio` (0 is the center, 1 the rim) and gated by `minSlicePercentForLabel`.
- `sliceValueDisplay` picks what the numeric line holds: `'value'`, `'percent'`, or `'both'` for `352 (18.4%)`. Defaults to `'percent'` when `isPercent` is set, else `'value'`.
- `config.legend` renders the built-in legend; a toggled-off slice is removed and the rest rescale to the full circle.
- `config.legend.position: 'surrounding'` (pie only) labels each slice beside the pie instead of in a legend box: a column on each side, a leader line in the slice's color from the rim to the label. Crowded labels are pushed apart along the column; when a side has more slices than rows fit, its smallest slices go unlabeled. The pie shrinks to leave the columns room (each capped at 30% of the width or 220px, names truncate past that), the on-slice labels give way, and the value line moves into the label. A label click isolates or toggles its slice like a legend row.
- `theme.backgroundColor` is required for the hover pop-out mask; without it the pop-out is skipped. `disableHoverOffset` turns the pop-out off.
- Children read `useRadialLayout()` for `layout.slices`, `innerRadius`, `outerRadius`, `cx`, `cy`, and `centroidAngle`.

## ProportionBar

Part of whole as one horizontal bar that fills 100% of its width, with no axes.
It takes the same `series` as `PieChart` and sizes each part the same way as a pie with the default slice value.

- It is a preset over `BarChart` with `barLayout: 'percent'` and `axisOrientation: 'horizontal'`, like `Sparkline` is a preset over `BarChart` and `LineChart`.
- It shares these props with `PieChart`: `series`, `valueFormatter`, `tooltip`, `onSliceClick`, and `config.legend`.
- It has no `isPercent`, `sliceValueDisplay` or `config.sliceValue`. The bar always shows each part's share and value, and always values a part as the sum of its data. A pie that sets any of these does not swap to a bar unchanged.
- A part thinner than about a pixel cannot be hovered or clicked. Its legend row still shows its share, and the legend can isolate it.
- The legend shows below the bar by default. Each row shows `share · value` as its `secondaryLabel`, because the bar has no axis to read a size from. A part hidden through the legend leaves the total, and its row shows no share.
- A `tooltip` render prop receives the hovered part as `seriesData[0]`, with its raw `value` and its `fraction` of the visible parts, as on `PieChart`.
- `barHeight` sets the bar thickness. The chart takes its height from the bar and the legend, so it does not need a parent with a fixed height. It does not grow to fill a flex parent either, so the legend stays next to the bar; center the pair in the parent if you want it in the middle.

## BarList

Ranked rows: a label, a bar on a neutral track, and a value, one row per series.
It is a preset over `StackedBarList` with one series and a color per bar.
`StackedBarList` is a stacked `BarChart` with `axisOrientation: 'horizontal'` and `bars.track: 'solid'`, laid out in label, bar and value columns.
Use `StackedBarList` directly when a row stacks several segments, such as a funnel step split by breakdown: it takes `labels` and `series` like `BarChart`, plus `renderLabel(rowIndex)` and `renderValue(rowIndex)` for the cells, `onPointClick`, and `config.valueDomain`.

- It takes the same `series` as `PieChart` and values a row the same way, as the sum of its data floored at 0. Rows keep the order of `series`, so sort them first.
- `config.scale: 'max'` (default) fills the track with the largest row. `'total'` makes the track the whole, so a bar shows its share.
- `total` sets the whole that shares are taken of. It defaults to the sum of the rows. Set it when the rows are the top of a larger whole.
- `config.valueDisplay` picks the value column: `'value'` (default), `'percent'`, or `'both'` for `share · value`. `valueFormatter` formats the value part and the tooltip.
  With `labelPosition: 'start'`, a list narrower than 28rem shows only the share for `'both'`, so the bar keeps its room. The root is a size container for this query, so it takes its width from its parent and not from its content.
- `renderLabel(series)` replaces the label cell content, for example with an icon or a link. The labels and values are DOM, outside the canvas, so a link in a label needs no overlay attribute.
- `config.labelPosition: 'start'` (default) puts the label left of the bar and the value right of it. The label column sizes to its content up to 40% of the width or 12rem, whichever is smaller, and truncates past that. The value column sizes to its content, and the bar column takes the rest.
- `config.labelPosition: 'top'` puts the label and the value on one line above the bar. Use it for long labels such as URL paths, or for narrow lists, because the bar and the label get the full width. The label line sits on top of the chart, so the tooltip shows only over the bar and its track.
- Each row is `config.rowHeight` tall (default 28, or 40 for `'top'`) and each bar is `config.barHeight` thick (default 12, or 8 for `'top'`). The chart takes its height from the rows, so it does not need a parent with a fixed height.
- The tooltip uses `hitArea: 'band'`, so a row reports its tooltip anywhere along its track. It shows the row label and the formatted value. A `tooltip` render prop replaces it, and `seriesData[0].series.meta` is the `meta` of the hovered row.
- A non-zero row stays at least 4px long, so a row with a tiny share still shows next to the largest row.

## BoxPlot

Distribution summaries: `{ min, p25, median, mean, p75, max }` per label.
Supports `config.legend` for grouped series and `onBoxClick`.
`axisOrientation: 'horizontal'` lists the labels down the y-axis and draws values along x; `yScaleType: 'log'` then applies to that x value axis, and `yTickFormatter` formats its ticks.
Whiskers are drawn at `min` and `max`. Set `whiskerMin` and `whiskerMax` on a datum to clip them (for example to 1.5 × IQR) while `min` and `max` stay the true extremes; the y-axis then spans the whiskers, and the default tooltip lists both.
The tooltip receives a `BoxPlotTooltipContext`; `BoxPlotTooltip` is the default.
`config.tooltip.valueFormatter` formats each statistic in the default tooltip, so it can match `yTickFormatter`.
Boxes have a light tint of the series color, a thick median line, and whiskers in the axis color. Set `config.boxCornerRadius: 0` for square corners.

## ViolinPlot

The distribution of the raw observations behind each label: `{ values: number[] }` per label, so the chart derives the shape, the median and the mean itself.
The outline is a Gaussian kernel density estimate with Silverman's bandwidth, scaled so every violin is as wide as its slot allows, so shapes compare by spread rather than by count.
Each violin also shows one marker per observation (`config.showPoints: false` hides them), a median tick and a mean marker.
The outline extends two bandwidths past the extreme values and is clipped at the edge of the plot.
With `yScaleType: 'log'` the density is estimated on log10 of the values and values that are not positive are left out.
The estimate uses at most 1,000 values per violin and draws at most 500 markers, thinned evenly, so a large group stays cheap.
Supports `config.legend` for grouped series. The value axis is always vertical.
The default tooltip lists the count and the statistics; `config.tooltip.valueFormatter` formats the statistics but not the count. On a log axis the count and statistics cover the positive values only, matching what is drawn.
The tooltip receives a `ViolinPlotTooltipContext`; `ViolinPlotTooltip` is the default.
The shape of every violin is computed once per data change, in data values, so a resize, a legend toggle or a hover only converts it to pixels. Do not change a datum's `values` in place; pass a new datum.
Use `BoxPlot` instead when you only have pre-aggregated percentiles.

## Heatmap

A 2D density grid: `xLabels` by `yLabels` (row 0 at the bottom), `cells[row][col]` counts mapped to color intensity on one accent.
`colorScale: 'auto'` (default) uses a log ramp for a long-tailed grid such as latency, where the median non-empty cell is under a tenth of the largest, and a linear ramp otherwise, so an even grid such as activity by day and hour does not flatten into one shade.
Pass `'log'` or `'linear'` to fix the ramp.
A single-cell tooltip resolves from the cursor, `onCellClick` reports `{ xIndex, yIndex, value }`, and `onBrush` reports row and column index ranges.
`config.cellLabel` prints a number in each cell, for a grid read as values rather than only as density (a retention table).
It runs for every cell, empty ones included; return null to leave one blank.
Each label takes light or dark text from the cell fill behind it, and is dropped when the cell is too small for the text, so a dense grid falls back to a plain density map.
`config.cellStyle` overrides single cells: `color` ramps that cell from a second accent (a summary row), `outlined` draws a dashed outline and no fill (a period still in progress), `filled` fills a 0 cell at the lightest step (a real zero, not missing data).
`config.highlightedColumns` draws a band behind the named columns, for a column the consumer selected or is hovering.
The consumer owns the column header, so it owns the click and hover that set those indices.

## ChoroplethMap

A world map with each area shaded by its value on one accent, using the same `colorScale` ramp as `Heatmap`.
`geography: 'countries'` keys `data` by ISO 3166-1 alpha-2 code (`US`), and `'regions'` by ISO 3166-2 subdivision code (`US-CA`), the codes GeoIP returns.
A code with no shape on the map is ignored. Antarctica is left out.
An area with no entry, or a value of 0 or less, draws as plain land. Its tooltip says "No data" when it has no entry.
An area too small to see at the chart's size, such as Singapore or a city region, draws as a dot when it has a value, and the dot is its hover and click target.
The region map draws borders between countries over the region borders.
The default tooltip is `DefaultTooltip` with one row: the area name and its value through `config.valueFormatter`. `datum.label` replaces the map's name for an area.
`onAreaClick` fires for any area with a code, with `value: null` when `data` has no entry for it.

The shapes load on mount as a separate chunk: about 200 KB for countries and 1 MB for regions, before compression.
Until they arrive the canvas stays `pending` for snapshot runners.
They come from Natural Earth's admin-1 file: `pnpm map:generate` merges each country from its regions, simplifies the borders and writes `charts/ChoroplethMap/geo/`.

## SankeyChart

Flow between stages: `nodes: { id, label?, color?, meta? }[]` and `links: { source, target, value, color?, meta? }[]`, where `source` and `target` are node ids.
There is no `series` or `labels`.

- Node ids must be unique. The graph must be acyclic, every link must name existing nodes, and link values must be finite and non-negative; the layout throws otherwise, and the chart's error boundary reports it through `onError`.
  A node that recurs at several stages (the same tool called twice) needs one id per stage, so prefix ids with the stage.
- Nodes that share a `label` share a palette color, so a repeated tool keeps one hue across columns.
  A link without `color` takes its source node's color.
  `var(--…)` colors resolve inside the chart.
- `nodeAlign` decides where a flow that ends early sits: `justify` (default) moves terminal nodes to the last column; `left` keeps each node at its own depth, which reads right when columns are stages.
  `preserveNodeOrder` keeps input order within a column instead of untangling ribbons.
  A node with `column` set is pinned there whatever its depth, and the graph grows to fit the highest pin; use it when the data names its own stage, so `columnLabels` stay truthful for flows that end early or start late.
  Pin every node or none, because an unpinned node is placed by depth and ignores its neighbors' pins.
  Pins must run forward along the links: a link whose target column is at or before its source's draws backwards, with no error.
  A pin that is not a whole number from 0 to `MAX_SANKEY_COLUMN` throws.
- `columnLabels` renders headers above each column and reserves room for them, added to any consumer `margins.top`; a header too wide for its column truncates.
  Node labels are DOM overlays beside each node, truncated to the free space before the next column; the last column's labels sit to its left.
  `lastColumnLabels: 'outside'` moves the last column's labels to the right of the nodes and reserves a margin for them (capped at 160px and at half the plot width), so names in that column read in full on a narrow chart. The margin counts only the nodes that land in the last column under `nodeAlign`, and it adds to a consumer `margins.right` rather than being replaced by it.
  Hovering a label counts as hovering its node, so a truncated name shows in full in the tooltip.
  A label that would print over a larger neighbor's label in the same column is dropped; the tooltip still names that node.
  `showNodeValues` appends the node value.
- Hovering a node lifts its ribbons and dims the rest of the graph; hovering a ribbon lifts just that ribbon.
  The default tooltip shows the node label or `source → target`, the value, and its share of `layout.total` (the summed value of source nodes with no incoming link).
  `onNodeClick` and `onLinkClick` receive the laid-out datum with its `meta`.
  `tooltip.placement` takes the cartesian charts' values and defaults to `cursor`.
  On touch, the first tap on a node or ribbon shows its tooltip and a second tap on the same one fires the click handler.
- `onHoverChange` reports the node or ribbon under the cursor or a touch tap, and `null` when the cursor leaves, a tap lands on empty space, or the layout changes.
  `highlight` takes over emphasis: the chart dims everything outside `{ nodeIds, linkIndices }` and stops its own hover dimming, so a host can light up a whole downstream path or a selection.
  Link indices are positions in the `links` prop; the layout keeps that order.
- Custom overlays read `useSankeyLayout()` for the positioned `nodes`, `links`, `columnX`, and `total`.
  An overlay with its own pointer handling marks its root with `data-hog-charts-interactive-overlay`, which also stops the chart from reporting a hover while the cursor is on it.
- The layout engine ships on its own as `sankeyLayout` (plus the `sankeyLeft` / `sankeyJustify` alignments and `sankeyLinkHorizontal`) for hosts that draw their own SVG.
  It does not validate its input: the checks above run in `computeSankeyLayout`, so a host that calls the engine directly validates its own graph.
  Links resolve their endpoints by array index by default; for links that name string node ids, call `sankeyLayout().nodeId((node) => node.id)` first.

## Gauge

One value between a min and a max, as an arc on a track: Apdex, error budget, CPU.
Takes `value`, `min`, `max`, and `thresholds`, not `series`, and fills its container at a fixed aspect ratio.

```tsx
<Gauge
  value={0.91}
  min={0}
  max={1}
  thresholds={[
    { value: 0, color: 'var(--danger)', label: 'Poor' },
    { value: 0.85, color: 'var(--success)', label: 'Good' },
  ]}
  target={{ value: 0.94, label: 'SLO' }}
  label="Apdex"
  theme={theme}
/>
```

- `null` draws an empty track and a dash. It never reads as 0.
- A threshold colors values from its `value` upward, and the lowest one also colors everything below it. Order does not matter. The arc and the value text take the color of the band the value is in, and with two or more thresholds the bands draw as a thin ring outside the track (`showThresholdBands`). Threshold colors may be `var(--…)`; the gauge resolves them, and an unresolvable one falls back to `color`.
- A missing `min` is the lowest threshold, else 0. A value or target below it widens the range to 0, or to the value when it is negative, so a healthy value under an alert ladder does not read empty. A missing `max` is the highest threshold, else the larger of `min + 1` and 0, and grows to contain the value and the target, so the max label always agrees with where the arc ends. `resolveGaugeBounds` exports the same rule for a host that formats the bounds itself. An explicit range clamps the arc but the number still prints as-is. Inverted bounds swap, and `min === max` reads empty below the value and full at or above it.
- `config.valueFormatter` formats the value, the min and max labels, and the tooltip. `buildYTickFormatter` builds one from the axis format options (`duration`, `duration_ms`, `percentage`, `currency`, prefix, suffix, decimals).
- `config.sweepAngle` runs from 180 (a half circle) to 360 (a ring that starts at 12 o'clock); default 240. `config.thickness` is a fraction of the radius, so the look holds from 80px to 400px wide.
- Text sizes with the radius. The value shrinks to fit the inner circle and truncates only below 9px. The label drops out when it no longer fits under the value, and the min and max labels hide when they would overlap or the sweep passes 300°. The full text stays in the tooltip and the canvas `aria-label`.
- A value change eases over `config.animationMs` (default 500), and the arc color follows the bands as it passes them. The first render, `animationMs: 0`, and reduced motion snap.
- The tooltip shows the value, the range, the threshold band (its `label`, else its range), and the target. A `tooltip` render prop receives `GaugeTooltipContext`: the `TooltipContext` plus the value, the range, the band, and the target. `formatGaugeBand` formats a band the way the default tooltip does.

## FlameGraph

A call tree drawn as nested rectangles on canvas: profiles, aggregated span trees, LLM agent runs.
`data` is one root or an array of roots, each `{ name, value, children?, baselineValue?, count?, baselineCount?, group?, color?, id?, meta? }`.
There is no `series` or `labels`.

```tsx
<FlameGraph data={root} theme={theme} config={{ valueFormatter: formatMs }} />
```

- `value` is the **total** (inclusive) value: the node plus everything under it.
  The chart derives self value as `value` minus the children's values, floored at 0.
  Children that add up to more than their parent (concurrent spans in a trace) scale down to fit inside it, and the parent's self value is then 0.
  Widths use the larger of `value` and `baselineValue`, so a node present in only one window still gets room.
- Ids default to the path of names from the root (`main/parse/lex`), with `#2`, `#3` appended to repeated sibling names.
  A `/`, `#` or `\` inside a name is escaped with `\`, so `src/app.ts` under `main` has the id `main/src\/app.ts`.
  Set `id` when names repeat and the host needs a stable key, for `defaultFocusedId` or its own state.
  Only the first node with a given `id` keeps it, and later ones fall back to their path, so a key that repeats under several callers still zooms to the node clicked.
  The focus is kept by id, so it survives a data update that still has the node.
  A node object reached twice is skipped, which also guards against cyclic input.
- Colors follow the data: `diff` colors when any node has a `baselineValue`, else one color per `group` when any node has a `group`, else one color per name.
  Groups and names get palette colors in first-seen order, blended toward the background so labels stay readable in both themes.
  `config.groupColors` sets the color of named groups, so a host can match its other views; groups it leaves out take palette colors.
  A node's `color` fills that node alone, for example to flag an error, and leaves the legend as it is. Diff colors ignore both.
  A legend below the graph shows each group's share of total self value, largest first. Its rows list colors, not series, so they are not clickable.
  `diff` colors by `value / baselineValue` on a red (slower) to blue (faster) scale whose strength grows with the change, full at 2× or ½×.
  The two colors are `theme.colors[4]` and `theme.colors[0]`; a palette with fewer than five colors, or with the same color in both places, uses the default palette's.
  A change within `diff.threshold` (default 0.1) is neutral, and so is a node with fewer than `diff.minCount` samples in `count` or `baselineCount`.
  A node with no baseline, or a baseline of 0, is new and gets a dashed outline; a node with a baseline but no value is gone and draws faded.
  Slower uses the palette's red (`theme.colors[4]`) and faster its blue (`theme.colors[0]`).
- Labels use a monospace font and truncate with an ellipsis; a node scrolled off the left edge keeps its label at the edge.
  Nodes narrower than 3px merge with their narrow siblings into one "+N more" cell, and the children of a narrow node are not drawn.
  Two or more children under 1% of their parent move to the end of the row, so they sit together and merge into one cell.
- Hover shows the shared `DefaultTooltip`: the name, one row with the value (labeled with the group when there is one), and a baseline row when comparing.
  A `tooltip` render prop replaces the content and receives `FlameTooltipContext`: `hit` is either `{ kind: 'node', node }` or `{ kind: 'bundle', bundle }`, plus `valueFormatter`, `comparing` and `canFocus`.
- Click zooms into a node: it spans the full width, its ancestors stay above it at full width and fade, and its siblings leave the view.
  A "+N more" cell zooms to just the bundled nodes.
  The breadcrumb row above the graph shows the path with a reset button, and Escape zooms out one level while the graph has keyboard focus.
  `defaultFocusedId` zooms into a node on mount only and scrolls its row to the top of the viewport; to open on another node, give the chart a new `key`.
  `onFocusChange` receives the newly zoomed `FlameHit`, or null after a reset, on each click, breadcrumb, Escape or reset that changes the zoom. `defaultFocusedId` does not call it.
- `search` is a case-insensitive substring matched against names.
  Matches keep their color, everything else turns a neutral gray, and the breadcrumb row shows the match count and the share of the graph's width they cover, counting a match nested in another match once.
  The host renders the search input.
- The graph grows with the deepest row in view up to `config.maxHeight` (480px), then scrolls vertically.
  Only the rows in the scroll viewport are drawn, and only the nodes inside the zoom window, so a 50,000-node tree stays smooth.
- Memoize `data`: a new reference rebuilds the flattened tree, which takes tens of milliseconds at 50,000 nodes.

## Sparkline

An axis-less preset over `LineChart` (default, gradient-filled line) or stacked bars via `type: 'bar'`.
Takes a flat `number[]` plus `color`, or full `series` for multi-series, and `height` and `width` props instead of filling its container.
The tooltip is off by default; opt in with a `tooltip` render prop.
Bars use `hitArea: 'band'`.
Bars stand on a baseline at half the strength of the theme's axis line color, so a zero-value bucket reads as an empty day and sparse data does not look like stray marks.
`onHoverIndexChange` lets a consumer drive a hover-following headline without subscribing to `useChartHover` itself.
`minBarSize` is not exposed.

## MetricCard

Deprecated: use `Metric` from `@posthog/quill-components/metric`.
`MetricCard` stays only so apps that pin an older version can upgrade without a break.

A left-aligned tile: headline number, change pill, sparkline.

- `title={null}` drops the title row. The header band collapses when there is no title and no change pill, and the subtitle row is omitted when there is no subtitle and no `labels`, so a value-only card renders just the number.
- `changeSize="md"` renders a larger pill (default `sm`); `changeInline` puts it beside the headline instead of in the header. The inline pill wraps under the headline when the card is too narrow for both.
- `headlineClassName` replaces the headline's default `text-4xl`, for example with container query sizes so a narrow tile keeps the number on one line.
- `sparklineFill` makes the sparkline fill the card's remaining height instead of a fixed `sparklineHeight`; `sparklineDashedFromIndex` dashes it from that index onward (an in-progress trailing period).
- `subtitle` always wins. `restingSubtitle` (`'Avg'`) shows only at rest and yields to the hovered point's label on hover; pair it with a `value` that summarizes the series.
- `formatLabel` formats the point label in the default subtitle, for example an ISO time as a short date. The sparkline keeps the raw `labels`, so they stay unique.
- `hoverChangeFromPreviousPoint` keeps the resting `change` pill at rest but, while hovering, swaps it for the hovered point's change versus the previous point (hidden at the first point).
- `changeTooltip` shows a styled hover tooltip on the change pill, using the host's tooltip surface tokens with chart-surface fallbacks.
- `change.value` is a percent, so `8` reads as +8%. Its sign sets the pill's direction, and `goodDirection` decides whether that direction is good. `change.label` replaces the formatted text, for example `+1.1 pts` for a change in percentage points.

`Metric` lives in `@posthog/quill-components` because it needs `Card` and `Badge` from primitives, which charts cannot depend on.
It is built on `Sparkline` plus the headless helpers this package exports: `resolveDelta` and `computeFallbackChangePercent` (delta math), `useAnimatedNumber` (count-up headline), `useHoverIntent` (hover dwell), and the `MetricChange` and `ResolvedDelta` types.
