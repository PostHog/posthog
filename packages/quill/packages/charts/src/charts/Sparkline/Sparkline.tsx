import React, { useEffect, useMemo } from 'react'

import { useChartHover } from '../../core/chart-context'
import { ChartErrorBoundary } from '../../core/ChartErrorBoundary'
import { useLatest } from '../../core/hooks/useLatest'
import { resolveAxisLineColor } from '../../core/canvas-renderer'
import { useResolvedChartTheme } from '../../core/theme'
import type { BarChartConfig, ChartTheme, LineChartConfig, Series, TooltipContext, ValueDomain } from '../../core/types'
import { BarChart } from '../BarChart/BarChart'
import { LineChart } from '../LineChart/LineChart'

export interface SparklineProps {
    /** Single-series values. Ignored when `series` is provided. */
    data?: number[]
    /** Multi-series form with full per-series control (color, fill, stroke). Bars render stacked.
     *  When set, the single-series conveniences (`data`, `color`, `fillOpacity`,
     *  `dashedFromIndex`) are ignored — express them on the series entries instead. */
    series?: Series[]
    /** Optional x-axis labels — when omitted, indices stand in. Consumers can look up
     *  the hovered index against their own labels. */
    labels?: string[]
    /** Defaults to the nearest `ChartThemeProvider`, then the quill CSS vars. */
    theme?: ChartTheme
    color?: string
    /** `line` (default) draws a gradient-filled trend line; `bar` draws stacked bars. */
    type?: 'line' | 'bar'
    height?: number
    /** Fill the parent's height (flex child) instead of using a fixed `height`. */
    fill?: boolean
    /** Peak opacity of the gradient fill under the line. Range 0–1. */
    fillOpacity?: number
    /** Dash the line from this index onward (e.g. an in-progress trailing period). Omit for a fully solid line. */
    dashedFromIndex?: number
    /** Value-axis domain control — omit for data-derived auto-scaling. Pin both ends to keep
     *  separate sparklines comparable (e.g. a column of per-provider rates all read against 0–100). */
    valueDomain?: ValueDomain
    /** Fires the hovered index, or -1 when not hovering. */
    onHoverIndexChange?: (index: number) => void
    /** Tooltip content renderer. Sparkline tooltips are off by default; supplying this enables them. */
    tooltip?: (ctx: TooltipContext) => React.ReactNode
    className?: string
    dataAttr?: string
    onError?: (error: Error, info: React.ErrorInfo) => void
}

// A sparkline is a bare trend, but it renders through BarChart/LineChart, which layer the library's
// default chrome (grid, axis lines, tick marks, monotone curve) under any config — opt back out here.
const BASE_CONFIG = {
    hideXAxis: true,
    hideYAxis: true,
    showGrid: false,
    showAxisLines: false,
    showTickMarks: false,
    curve: 'linear',
} as const
// Reserve room for the hover highlight ring (radius + 2 = 6px) so it isn't clipped at the top/bottom edge.
const LINE_MARGINS = { top: 6, right: 0, bottom: 6, left: 0 }
// Bars have no hover ring. The bottom pixel row holds the baseline, and the top gives the tallest stack headroom.
const BAR_MARGINS = { top: 2, right: 0, bottom: 1, left: 0 }
// At sparkline size a full-strength axis line outweighs the bars it sits under.
const BAR_BASELINE_SHARE = 50

export function Sparkline(props: SparklineProps): React.ReactElement {
    return (
        <ChartErrorBoundary onError={props.onError} resetKey={props.series ?? props.data}>
            <SparklineInner {...props} />
        </ChartErrorBoundary>
    )
}

function SparklineInner({
    data,
    series,
    labels,
    theme: themeProp,
    color,
    type = 'line',
    height = 120,
    fill = false,
    fillOpacity = 0.35,
    dashedFromIndex,
    valueDomain,
    onHoverIndexChange,
    tooltip,
    className,
    dataAttr,
    onError,
}: SparklineProps): React.ReactElement {
    const resolvedTheme = useResolvedChartTheme(themeProp)
    const theme = useMemo<ChartTheme>(() => {
        const axisLineColor = resolveAxisLineColor(resolvedTheme)
        if (type !== 'bar' || !axisLineColor) {
            return resolvedTheme
        }
        return {
            ...resolvedTheme,
            axisLineColor: `color-mix(in oklab, ${axisLineColor} ${BAR_BASELINE_SHARE}%, transparent)`,
        }
    }, [resolvedTheme, type])
    const resolvedColor = color ?? theme.colors[0]
    const chartSeries = useMemo<Series[]>(() => {
        if (series) {
            return series
        }
        const single: Series = { key: 'sparkline', label: 'sparkline', data: data ?? [], color: resolvedColor }
        if (type === 'line') {
            single.fill = { gradient: true, opacity: fillOpacity }
            if (dashedFromIndex != null) {
                single.stroke = { partial: { fromIndex: dashedFromIndex } }
            }
        }
        return [single]
    }, [series, data, resolvedColor, type, fillOpacity, dashedFromIndex])
    // Longest series, not just the first — a shorter/empty leading series must not truncate the labels.
    const pointCount = Math.max(0, ...chartSeries.map(({ data }) => data.length))
    const resolvedLabels = useMemo<string[]>(
        () => labels ?? Array.from({ length: pointCount }, (_, i) => String(i)),
        [labels, pointCount]
    )
    const config: LineChartConfig & BarChartConfig = {
        ...BASE_CONFIG,
        ...(type === 'bar'
            ? {
                  barCornerRadius: 2,
                  margins: BAR_MARGINS,
                  showAxisLines: { x: true, y: false },
                  showCrosshair: false,
                  // Sparkline bars can be a pixel tall, or absent at a zero bucket.
                  tooltip: { hitArea: 'band' as const },
              }
            : { showCrosshair: true, margins: LINE_MARGINS }),
        ...(tooltip != null ? {} : { tooltip: { enabled: false } }),
        ...(valueDomain ? { valueDomain } : {}),
    }

    const watcher = onHoverIndexChange ? <HoverWatcher onHoverChange={onHoverIndexChange} /> : null
    return (
        <div
            className={`relative flex flex-col ${fill ? 'flex-1 min-h-0' : ''} ${className ?? ''}`}
            style={fill ? undefined : { height }}
            data-attr={dataAttr}
        >
            {type === 'bar' ? (
                <BarChart
                    series={chartSeries}
                    labels={resolvedLabels}
                    theme={theme}
                    config={config}
                    tooltip={tooltip}
                    onError={onError}
                >
                    {watcher}
                </BarChart>
            ) : (
                <LineChart
                    series={chartSeries}
                    labels={resolvedLabels}
                    theme={theme}
                    config={config}
                    tooltip={tooltip}
                    onError={onError}
                >
                    {watcher}
                </LineChart>
            )}
        </div>
    )
}

function HoverWatcher({ onHoverChange }: { onHoverChange: (i: number) => void }): null {
    const { hoverIndex } = useChartHover()
    const cb = useLatest(onHoverChange)
    useEffect(() => {
        cb.current(hoverIndex)
    }, [hoverIndex, cb])
    // Reset to -1 on unmount so a parent still mounted after Sparkline tears down
    // doesn't keep showing the last positive hover index.
    useEffect(() => () => cb.current(-1), [cb])
    return null
}
