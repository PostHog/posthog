# Overlays

Overlays are React DOM (or SVG) rendered on top of the canvas, positioned from the chart's scales.
They compose as children of a chart:

```tsx
<TimeSeriesLineChart series={series} labels={isoLabels} theme={theme} config={config}>
  <ReferenceLine value={100} orientation="horizontal" variant="goal" label="Target" />
  <ValueLabels mode="stack-total" offset={8} />
</TimeSeriesLineChart>
```

`StackedBarList` also accepts overlay children. It places them in the chart area, which excludes the label and value cells.

Trend lines, moving averages, and confidence bands are not overlays.
They are derived `Series` entries (`overlay: true` for the first two), so the legend, the tooltip, and the axis already know about them.

## Built-in overlays

Prop docs live on each component's props interface under `overlays/`.

### `ReferenceLine` / `ReferenceLines`

Variants: `goal` (dashed grey), `alert` (dashed red), `marker` (thin dashed, in the axis label color so it follows light and dark).
A numeric line reveals its value on hover of the line itself (via a wider invisible hit area) or of its label, appended as `label: value` when it has a label and shown alone when it does not.
`showValueOnHover: false` turns that off and removes the hit area, for a line whose caption already states the number or that should not react to the pointer.
A vertical line resolves x through `scales.x(label)`, so it can only sit on a label.
`axisOrientation: 'horizontal'` flips a numeric line into a vertical stripe for horizontal bar charts; it defaults from context, so callers rarely pass it.
A line whose value falls outside a pinned axis range hides itself.

Time-series charts also take `config.goalLines: GoalLineConfig[]`, which builds these lines for you and stretches the value axis so an off-scale target stays on the plot.
`buildGoalLineReferenceLines` is the helper behind it.

### `ValueLabels`

The formatter gets `(value, seriesIndex, dataIndex, context)`.
In percent layouts `value` is a 0..1 fraction; `context.rawValue` holds the original.
`context.bandValues` is the stack's values at this index and `context.previousBandValues` the same for the preceding index (empty at the first), so a formatter can compute a segment's share of the current or the previous band.
`mode="stack-total"` labels only the stack top.
For per-segment bar labels, `position="center"` places each label inside its segment, including in horizontal percent stacks.
The default `position="end"` preserves labels at bar ends.
Use `background={false}` for unboxed text, `fontSize` (8–32 pixels, default 12), and `rotation` (−90° to 90°, default 0).
Collision detection accounts for the rotated text bounds; centered text uses the bar color to choose readable contrast.
These options also work in `config.valueLabels` on time-series charts.

Set `color` to override the automatic text color and `backgroundColor` to override the series-colored badge.
Without a text override, contrast follows the visible badge color.
`background: false` hides the badge and ignores its color while retaining an explicit text color.
`series.visibility.valueLabel: false` skips a series.
On the time-series charts, prefer `config.valueLabels` so the chart sizes its margins for the labels.

### `AxisTitles`

Renders axis titles in the gutters computed by `computeYAxisGutters`.
The time-series charts render it from `xAxis.label` and `yAxis.label`; compose it yourself only on the base charts.

### `TrendLineOverlay`

Regression lines on vertical bar and combo charts. See [bars.md](./bars.md).

### `ValueBand`

A translucent band across the plot between `from` and `to` on the value axis, for threshold zones.
Omit `from` to run it to the plot bottom, or `to` to run it to the top; the part outside the axis range is clipped.
`yAxisId` picks a secondary axis.
The fill defaults to the theme's axis color.
It draws over the series, like a `ReferenceLine` fill, so keep `fillOpacity` low.
Pair each band with a goal line at its threshold (`GoalLineConfig.stroke: 'solid'` for a solid one), and expect the band to tint that line, because goal lines render first.

### `HighlightedRange`

A translucent box spanning an x-axis range.
Pass `start` and `end` as data indices or labels, straight from `onDateRangeZoom`'s `startIndex` and `endIndex`.
Use it to mirror an external selection (the rows visible in a paired virtualized list, a picked time window) onto the chart.
On band (bar) charts the box covers the endpoints' full bands; on point (line) charts it runs point to point.
`color`, `fillOpacity`, and `borderOpacity` tune the look (`borderOpacity: 0` drops the edge border).
It clamps to the plot area and renders null when an endpoint does not resolve.
It draws no label. To name the range, such as an incident window, add a vertical `ReferenceLine` whose `value` is the range's start label, and give it a `label`.

### `AnomalyPointsLayer`

Small filled dots at `{ dataIndex, value, yAxisId, color }`.
DOM rather than a series, because a sparse series would make `drawLine` stitch a line through the `NaN` gaps.
`radius` defaults to 3.

### `AnnotationsOverlay`

Badges on the x-axis of a date chart, one for each date that has annotations.
A badge shows how many annotations its date has, or their emoji when they carry exactly one distinct emoji.
Badges that would overlap merge into one, and a date between two data points sits between them.

Pass `annotations` as `{ id, date, emoji? }` objects, with any fields of your own, and the chart's `timezone` and `interval`.
Annotations group by the interval, and by day on a week or coarser interval.
`dates` defaults to the chart's labels.
Pass it when the labels are not the dates to match, such as the second period of a comparison, and pass `seriesKey` to anchor the badges on that series' bars.
`variant="lines"` draws a dashed line above every badge, and `variant="hover"` only above the badge whose popover is open.
`addTargets` adds a badge on each x-axis tick that shows on hover, for a host that lets people add an annotation on a date that has none.

The overlay owns the badges and their hover and click state.
The host owns the annotations and the popover.
`popover` receives the active badge's `anchor`, `annotations`, `dateRange` and `locked`, which turns true once the badge is clicked.
Put `popoverRef`, `onMouseEnter` and `onMouseLeave` on the popover element, so it stays open while the pointer travels from the badge to it.
Call `onClose` to dismiss it.
Treat a click inside `overlayRef` as a click inside the popover, or a click on another badge closes a locked popover before that badge can take it over.

## Custom overlays

Any React child can read layout and hover state through the context hooks:

- `useChartLayout()`: `scales`, `dimensions`, `labels`, `series` (colors resolved), `theme`, `axis` (`orientation`, `xTickFormatter`, `isPercent`), `yGutters`, `resolvePositionValue`, and `canvasBounds()`. Does not re-render on hover.
- `useChartHover()`: `hoverIndex`. Re-renders on every mousemove.
- `useChart()`: both, kept for back-compat. Use the granular hooks unless an overlay needs both.
- `useRadialLayout()` for `PieChart` children: `layout.slices`, radii, `cx`, `cy`.

```tsx
function GoalLine() {
  const { scales, dimensions } = useChartLayout()
  const y = scales.y(100)
  if (y < dimensions.plotTop || y > dimensions.plotTop + dimensions.plotHeight) {
    return null
  }
  return <div data-attr="goal-line" className="absolute left-0 right-0 border-t border-dashed" style={{ top: y }} />
}
```

Rules:

- Position from the scales. `scales.x(label, seriesKey?)` returns the band or point center, or a specific series' bar in grouped layouts. `scales.y(value)` uses the primary axis; `scales.yAxes[id].scale(value)` for another axis. `scales.extent(label)` is the band width on bar charts. `resolvePositionValue(seriesIndex, dataIndex)` is the stacked top when the chart stacks.
- Between-label positions need interpolation between the two bracketing labels. Band and point scales only resolve whole labels.
- `computeVisibleXLabels(labels, scales.x, axis.xTickFormatter)` returns the tick set the axis actually drew, for overlays that must align with it.
- Hide anything outside `dimensions.plotLeft/Top/Width/Height`.
- The overlay layer is `pointer-events: none`. Opt in only on the element the user interacts with.
- An overlay with its own click or hover behavior (a clickable marker) marks its interactive root with `data-hog-charts-interactive-overlay`. It bubbles inside the same wrapper the chart's mousemove tracking listens on, so without the attribute the chart's nearest-point tooltip fights the overlay's own tooltip for the cursor. Stop propagation on click so `onPointClick` does not also fire.
- Give it a `data-attr` and, if it lives in the library, an accessor method in `testing/accessor.ts`.
- Memoize anything derived from `labels` and `scales.x`, keyed on `scales.x` rather than `scales`.

App-specific overlays (alert thresholds, billing markers) stay in the app next to their consumer.
The library ships only overlays that any host could use.
