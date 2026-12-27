import { type ReactNode, useMemo } from 'react'

import { BarChart, type BarChartConfig, TimeSeriesBarChart, type TimeSeriesBarChartConfig } from '@posthog/quill-charts'

import type { DataFrame } from '../../../../query/queryTypes'
import { categoriesFromFrames, largestFirst } from '../../data/frameShapes'
import { useSharedCategoryColors, useTimeSeriesChart } from '../../data/useTimeSeriesChart'
import type { VizProps } from '../../vizTypes'
import type { BarOptions } from './barSpec'

export function BarViz({ frames, options, overlay }: VizProps<BarOptions>): JSX.Element {
    return options.orientation === 'horizontal' ? (
        <HorizontalBars frames={frames} options={options} />
    ) : (
        <TimeSeriesBars frames={frames} options={options} overlay={overlay} />
    )
}

function TimeSeriesBars({
    frames,
    options,
    overlay,
}: {
    frames: DataFrame[]
    options: BarOptions
    overlay: ReactNode
}): JSX.Element {
    const { labels, series, baseConfig, onDateRangeZoom, zoomClassName } = useTimeSeriesChart(frames, options)
    const { stack, barCornerRadius, fillStyle, bandPadding } = options
    const config = useMemo(
        (): TimeSeriesBarChartConfig => ({
            ...baseConfig,
            barLayout: stack ? 'stacked' : 'grouped',
            barCornerRadius,
            fillStyle,
            bandPadding,
        }),
        [baseConfig, stack, barCornerRadius, fillStyle, bandPadding]
    )
    return (
        <div className={zoomClassName}>
            <TimeSeriesBarChart series={series} labels={labels} config={config} onDateRangeZoom={onDateRangeZoom}>
                {overlay}
            </TimeSeriesBarChart>
        </div>
    )
}

// Each category is its own series with a value only in its own row, so every bar keeps its own color, as v1 draws it.
function HorizontalBars({ frames, options }: { frames: DataFrame[]; options: BarOptions }): JSX.Element {
    const { labels, series } = useMemo(() => {
        const categories = largestFirst(categoriesFromFrames(frames))
        // The axis places bars by label, so a label two targets share gets a number to keep both rows.
        const seen = new Map<string, number>()
        return {
            labels: categories.map((category) => {
                const count = (seen.get(category.label) ?? 0) + 1
                seen.set(category.label, count)
                return count > 1 ? `${category.label} (${count})` : category.label
            }),
            series: categories.map((category, row) => ({
                ...category,
                data: categories.map((_, index) => (index === row ? category.data[0] : 0)),
            })),
        }
    }, [frames])
    const colored = useSharedCategoryColors(series)
    const { showGrid, showAxisLines, showTickMarks, barCornerRadius, fillStyle, bandPadding } = options
    const config = useMemo(
        (): BarChartConfig => ({
            axisOrientation: 'horizontal',
            barLayout: 'stacked',
            showGrid,
            showAxisLines,
            showTickMarks,
            barCornerRadius,
            bars: { fillStyle, bandPadding },
        }),
        [showGrid, showAxisLines, showTickMarks, barCornerRadius, fillStyle, bandPadding]
    )
    return <BarChart series={colored} labels={labels} config={config} />
}
