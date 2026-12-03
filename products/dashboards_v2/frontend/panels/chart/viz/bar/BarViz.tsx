import clsx from 'clsx'
import { useMemo } from 'react'

import { BarChart, TimeSeriesBarChart, type TimeSeriesBarChartConfig } from '@posthog/quill-charts'

import type { DataFrame } from '../../../../query/queryTypes'
import { categoriesFromFrames } from '../../data/frameShapes'
import { useTimeSeriesChart, useZoomToTimeRange } from '../../data/useTimeSeriesChart'
import type { BarOptions } from './barSpec'

export function BarViz({ frames, options }: { frames: DataFrame[]; options: BarOptions }): JSX.Element {
    return options.orientation === 'horizontal' ? (
        <HorizontalBars frames={frames} />
    ) : (
        <TimeSeriesBars frames={frames} stacked={!!options.stack} />
    )
}

function TimeSeriesBars({ frames, stacked }: { frames: DataFrame[]; stacked: boolean }): JSX.Element {
    const { labels, series, baseConfig } = useTimeSeriesChart(frames)
    const config = useMemo(
        (): TimeSeriesBarChartConfig => ({ ...baseConfig, barLayout: stacked ? 'stacked' : 'grouped' }),
        [baseConfig, stacked]
    )
    const onDateRangeZoom = useZoomToTimeRange(labels, frames[0]?.meta?.interval)
    // A drag on the plot zooms, so it must not also move a headerless tile.
    return (
        <div className={clsx('ChartPanel__zoom-wrapper', onDateRangeZoom && 'TileGrid__zoomable')}>
            <TimeSeriesBarChart series={series} labels={labels} config={config} onDateRangeZoom={onDateRangeZoom} />
        </div>
    )
}

const HORIZONTAL_CONFIG = { axisOrientation: 'horizontal', barLayout: 'stacked' } as const

// Each category is its own series with a value only in its own row, so every bar keeps its own color, as v1 draws it.
function HorizontalBars({ frames }: { frames: DataFrame[] }): JSX.Element {
    const { labels, series } = useMemo(() => {
        const categories = categoriesFromFrames(frames).sort((a, b) => b.data[0] - a.data[0])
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
    return <BarChart series={series} labels={labels} config={HORIZONTAL_CONFIG} />
}
