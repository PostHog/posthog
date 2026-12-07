import clsx from 'clsx'
import { useCallback, useContext, useMemo, useRef } from 'react'

import { useResolvedChartTheme } from '@posthog/quill-charts'

import { dayjs } from 'lib/dayjs'

import { useTimeFilter } from '../../../filters/time/timeFilterSpec'
import type { TimeRange } from '../../../filters/time/timeRangeSchema'
import type { DataFrame } from '../../../query/queryTypes'
import { useAppearance } from '../../core/appearance'
import { PanelHostContext } from '../../core/panelHostContext'
import { ChartPreviewContext, usePreviewFrames } from '../chartPreviewContext'
import { type TimeSeriesConfig, timeSeriesConfig } from '../options/timeSeriesConfig'
import type { TimeSeriesOptions } from '../options/timeSeriesOptions'
import { type TimeSeriesData, stableSeriesColors, timeSeriesFromFrames, yAxisFor } from './timeSeriesFrames'

const DAY_MS = 24 * 60 * 60 * 1000

const BUCKET_UNITS = { minute: 'minute', hour: 'hour', day: 'day', week: 'week', month: 'month' } as const

/** Steps on the calendar in `timezone`, so a day across a clock change or a month from the 31st ends on its boundary. */
function bucketEnd(start: number, interval: string | null | undefined, timezone?: string): number | undefined {
    const unit = BUCKET_UNITS[interval as keyof typeof BUCKET_UNITS]
    if (!unit) {
        return undefined
    }
    if (!timezone) {
        return dayjs.utc(start).add(1, unit).valueOf()
    }
    // dayjs keeps the start's UTC offset through `add`, so step the wall clock and read it back in `timezone`.
    const wallClock = dayjs(start).tz(timezone).add(1, unit).format('YYYY-MM-DDTHH:mm:ss')
    return dayjs.tz(wallClock, timezone).valueOf()
}

/**
 * The dragged buckets as a time range. Each label is a bucket's start, so the range ends where the last bucket ends.
 * Date labels give an inclusive last day, as PostHog reads a date `to` through the end of that day.
 */
export function zoomedTimeRange(
    labels: string[],
    startIndex: number,
    endIndex: number,
    interval?: string | null,
    timezone?: string
): TimeRange | undefined {
    const start = Date.parse(labels[startIndex])
    const lastStart = Date.parse(labels[endIndex])
    if (Number.isNaN(start) || Number.isNaN(lastStart)) {
        return undefined
    }
    const next = Date.parse(labels[endIndex + 1] ?? '')
    const previous = Date.parse(labels[endIndex - 1] ?? '')
    const lastBucketMs = Number.isNaN(previous) ? DAY_MS : lastStart - previous
    // The next label is where the bucket ends in the project's timezone, which interval arithmetic in UTC can miss.
    const isDate = !labels[startIndex].includes('T')
    const end = Number.isNaN(next)
        ? (bucketEnd(lastStart, interval, isDate ? undefined : timezone) ?? lastStart + lastBucketMs)
        : next
    // Date labels stay dates, so the range reads in the project's timezone rather than as UTC midnight.
    if (isDate) {
        return { from: labels[startIndex], to: new Date(end - DAY_MS).toISOString().slice(0, 10) }
    }
    return { from: new Date(start).toISOString(), to: new Date(end).toISOString() }
}

function useZoomToTimeRange(
    labels: string[],
    interval?: string | null
): ((range: { startIndex: number; endIndex: number }) => void) | undefined {
    const onChange = useTimeFilter()?.onChange
    const { timezone } = useContext(PanelHostContext)
    const onZoom = useCallback(
        ({ startIndex, endIndex }: { startIndex: number; endIndex: number }) => {
            const range = zoomedTimeRange(labels, startIndex, endIndex, interval, timezone)
            if (range && onChange) {
                onChange(range)
            }
        },
        [labels, interval, onChange, timezone]
    )
    return onChange ? onZoom : undefined
}

/**
 * The series, the axes, legend and tooltip that every time-series kind of chart shares, and a drag on the plot that
 * zooms the time range. Put `zoomClassName` on the div around the chart, so the drag does not also move a headerless tile.
 */
export function useTimeSeriesChart(
    frames: DataFrame[],
    options: TimeSeriesOptions
): TimeSeriesData & {
    baseConfig: TimeSeriesConfig
    onDateRangeZoom: ReturnType<typeof useZoomToTimeRange>
    zoomClassName: string
} {
    const theme = useResolvedChartTheme()
    const host = useContext(PanelHostContext)
    const timezone = host.timezone ?? Intl.DateTimeFormat().resolvedOptions().timeZone
    const syncTooltips = !!host.syncTooltips
    // A chart outside a dashboard keeps its own slots, so its colors hold across refreshes.
    const ownSlots = useRef(new Map<string, number>())
    const slots = useAppearance().slots ?? ownSlots.current
    const drawn = usePreviewFrames(frames)
    const data = useMemo(() => timeSeriesFromFrames(drawn, theme.colors, slots), [drawn, theme.colors, slots])
    const isPreview = useContext(ChartPreviewContext)
    const baseConfig = useMemo(
        (): TimeSeriesConfig =>
            timeSeriesConfig(options, {
                xAxis: { allDays: data.labels, timezone },
                yAxis: yAxisFor(data.axes, data.series),
                tooltip: { placement: 'cursor', sortedByValue: true, showWhenSynced: syncTooltips },
                legend: !isPreview && data.series.length > 1,
                points: data.labels.length * data.series.length,
            }),
        [data, timezone, isPreview, syncTooltips, options]
    )
    const onDateRangeZoom = useZoomToTimeRange(data.labels, frames[0]?.meta?.interval)
    return {
        ...data,
        baseConfig,
        onDateRangeZoom,
        zoomClassName: clsx('ChartPanel__zoom-wrapper', onDateRangeZoom && 'TileGrid__zoomable'),
    }
}

/**
 * Colors categories from the dashboard's shared series slots, so a breakdown value such as `Chrome` matches its color in
 * the time-series charts. A row category's key carries its frame and row, which the slot key leaves out.
 */
export function useSharedCategoryColors<T extends { key: string; color?: string }>(categories: T[]): T[] {
    const theme = useResolvedChartTheme()
    const ownSlots = useRef(new Map<string, number>())
    const slots = useAppearance().slots ?? ownSlots.current
    return useMemo(() => {
        const slotKey = (key: string): string => key.replace(/^\d+:/, '').replace(/#\d+$/, '')
        const colors = stableSeriesColors(
            categories.map((category) => slotKey(category.key)),
            theme.colors,
            slots
        )
        return categories.map((category) => ({ ...category, color: colors.get(slotKey(category.key)) }))
    }, [categories, theme.colors, slots])
}
