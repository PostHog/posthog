import posthog from 'posthog-js'
import { type ErrorInfo, type ReactNode, useMemo } from 'react'

import { IconArrowRight, IconInfo } from '@posthog/icons'
import { createTooltipDateFormatter, useChartTheme, type MetricChange, type Series } from '@posthog/quill-charts'
import {
    Metric,
    MetricDelta,
    MetricHeader,
    MetricSparkline,
    MetricSubtitle,
    MetricTitle,
    MetricValue,
} from '@posthog/quill-components/metric'
import { cn, Skeleton, Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@posthog/quill-primitives'

import { AppMetricsTimeSeriesResponse } from 'lib/components/AppMetrics/appMetricsLogic'
import { formatPercentageDiff, humanFriendlyNumber } from 'lib/utils/numbers'

import { METRICS_BAD_WHEN_RISING } from './workflowMetricsSummaryLogic'

const SPARKLINE_HEIGHT = 160

const CARD_CHROME = 'flex min-w-[16rem] flex-1 flex-col rounded border bg-surface-primary py-3'

function captureRenderError(error: Error, info: ErrorInfo): void {
    posthog.captureException(error, {
        feature: 'workflow-metric-card',
        componentStack: info.componentStack ?? undefined,
    })
}

function DrillArrow({ tooltip }: { tooltip?: string }): JSX.Element {
    const arrow = <IconArrowRight className="ml-1 inline-block align-text-bottom text-xl text-muted" aria-hidden />
    if (!tooltip) {
        return arrow
    }
    return (
        <Tooltip>
            <TooltipTrigger render={<span className="inline-flex" />}>{arrow}</TooltipTrigger>
            <TooltipContent>{tooltip}</TooltipContent>
        </Tooltip>
    )
}

export interface WorkflowMetricCardProps {
    name: string
    description?: ReactNode
    timeSeries: AppMetricsTimeSeriesResponse | null
    previousPeriodTimeSeries?: AppMetricsTimeSeriesResponse | null
    previousLabel?: string
    color?: string
    seriesColors?: Record<string, string>
    colorIfZero?: string
    loading?: boolean
    onClick?: () => void
    onClickTooltip?: string
    footer?: ReactNode
    compact?: boolean
    className?: string
}

function sumSeries(ts: AppMetricsTimeSeriesResponse | null | undefined): { data: number[]; total: number } {
    if (!ts || ts.series.length === 0) {
        return { data: [], total: 0 }
    }
    const data = ts.labels.map((_, i) => ts.series.reduce((acc, series) => acc + (series.values[i] ?? 0), 0))
    return { data, total: data.reduce((acc, v) => acc + v, 0) }
}

export function WorkflowMetricCard({
    name,
    description,
    timeSeries,
    previousPeriodTimeSeries,
    previousLabel,
    color,
    seriesColors,
    colorIfZero,
    loading,
    onClick,
    onClickTooltip,
    footer,
    compact,
    className,
}: WorkflowMetricCardProps): JSX.Element {
    const theme = useChartTheme()

    const { data, total } = useMemo(() => sumSeries(timeSeries), [timeSeries])
    const totalPreviousPeriod = useMemo(() => sumSeries(previousPeriodTimeSeries).total, [previousPeriodTimeSeries])

    const sparklineSeries = useMemo<Series[] | undefined>(() => {
        if (!timeSeries || timeSeries.series.length <= 1) {
            return undefined
        }
        return timeSeries.series.map((s) => ({
            key: s.name,
            label: s.name,
            data: s.values,
            color: total === 0 ? colorIfZero : seriesColors?.[s.name],
        }))
    }, [timeSeries, seriesColors, colorIfZero, total])

    const change = useMemo<MetricChange | null>(
        () =>
            totalPreviousPeriod === 0 ? null : { value: ((total - totalPreviousPeriod) / totalPreviousPeriod) * 100 },
        [total, totalPreviousPeriod]
    )

    const labelFormatter = useMemo(
        () =>
            timeSeries
                ? createTooltipDateFormatter({
                      interval: timeSeries.interval,
                      timezone: timeSeries.timezone,
                      allDays: timeSeries.labels,
                  })
                : undefined,
        [timeSeries?.interval, timeSeries?.labels, timeSeries?.timezone]
    )

    const previousDiff =
        total === totalPreviousPeriod ? '(no change)' : formatPercentageDiff(total, totalPreviousPeriod)
    const restingSubtitle = !previousPeriodTimeSeries
        ? 'Total'
        : previousLabel
          ? `${previousLabel}: ${humanFriendlyNumber(totalPreviousPeriod)}${previousDiff ? ` ${previousDiff}` : ''}`
          : `vs. ${humanFriendlyNumber(totalPreviousPeriod)} prior`

    const cardClassName = cn(
        CARD_CHROME,
        className,
        onClick &&
            'cursor-pointer transition-colors hover:bg-surface-secondary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent'
    )

    if (loading) {
        return (
            <div className={cn(CARD_CHROME, className)}>
                <div className="flex flex-col px-3">
                    <Skeleton className="h-4 w-24" />
                    <Skeleton className="mt-3 h-9 w-32" />
                    <Skeleton className={compact ? 'mt-3 h-16 w-full' : 'mt-4 h-40 w-full'} />
                </div>
            </div>
        )
    }

    return (
        <TooltipProvider>
            <div
                className={cardClassName}
                onClick={onClick}
                role={onClick ? 'button' : undefined}
                tabIndex={onClick ? 0 : undefined}
                onKeyDown={(e) => {
                    if (onClick && e.target === e.currentTarget && (e.key === 'Enter' || e.key === ' ')) {
                        e.preventDefault()
                        onClick()
                    }
                }}
            >
                <Metric
                    className="px-3"
                    onError={captureRenderError}
                    value={total}
                    data={data}
                    series={sparklineSeries}
                    labels={timeSeries?.labels}
                    formatLabel={labelFormatter}
                    restingSubtitle={restingSubtitle}
                    theme={theme}
                    color={total === 0 ? colorIfZero : color}
                    change={previousLabel ? null : change}
                    goodDirection={METRICS_BAD_WHEN_RISING.has(name) ? 'down' : 'up'}
                    formatValue={(v) => humanFriendlyNumber(v)}
                    sparklineHeight={SPARKLINE_HEIGHT}
                >
                    <MetricHeader>
                        <MetricTitle className="min-w-0">
                            {name}
                            {description != null && (
                                <Tooltip>
                                    <TooltipTrigger
                                        render={
                                            <span
                                                className="ml-1 inline-flex align-text-bottom text-xl text-muted"
                                                onClick={(e) => e.stopPropagation()}
                                            />
                                        }
                                    >
                                        <IconInfo />
                                    </TooltipTrigger>
                                    <TooltipContent>{description}</TooltipContent>
                                </Tooltip>
                            )}
                            {onClick && <DrillArrow tooltip={onClickTooltip} />}
                        </MetricTitle>
                        <MetricDelta />
                    </MetricHeader>
                    <MetricValue className={compact ? 'mt-1' : 'mt-2'} />
                    <MetricSubtitle className="mt-1" />
                    <MetricSparkline className={compact ? '-mx-3 mt-2 h-16' : '-mx-3 mt-4'} />
                </Metric>
                {footer && (
                    <div className="px-3 pt-2 text-center text-xs" onClick={(e) => e.stopPropagation()}>
                        {footer}
                    </div>
                )}
            </div>
        </TooltipProvider>
    )
}
