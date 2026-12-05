import { useMemo, useState } from 'react'

import { Series, TimeSeriesLineChart } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { getColorVar } from 'lib/colors'
import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type { MessagingOverviewApi, MessagingSeriesApi } from 'products/workflows/frontend/generated/api.schemas'

import { MessagingDelta } from './MessagingDelta'
import { clickRate, sentCount } from './messagingMetrics'

const LAYERS: { key: keyof Omit<MessagingSeriesApi, 'labels'>; label: string; colorVar: string }[] = [
    { key: 'sent', label: 'Sent', colorVar: 'color-slate-500' },
    { key: 'delivered', label: 'Delivered', colorVar: 'color-blue-500' },
    { key: 'opened', label: 'Opened', colorVar: 'color-violet-500' },
    { key: 'clicked', label: 'Clicked', colorVar: 'color-amber-500' },
    { key: 'workflow_conversions', label: 'Conversions', colorVar: 'color-emerald-500' },
]

function sentChartSeries(series: MessagingSeriesApi, colors: string[]): Series[] {
    return LAYERS.map((layer, index) => {
        const data = series[layer.key]
        const below = LAYERS[index + 1] ? series[LAYERS[index + 1].key] : null
        return {
            key: layer.key,
            label: layer.label,
            data,
            color: colors[index],
            fill: below ? { lowerData: data.map((value, i) => Math.min(value, below[i] ?? 0)) } : {},
        }
    })
}

export function MessagingSentChart({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const theme = useChartTheme()
    const [hiddenKeys, setHiddenKeys] = useState<string[]>([])
    const series = useMemo(
        () =>
            sentChartSeries(
                overview.series,
                LAYERS.map((layer) => getColorVar(layer.colorVar))
            ),
        [overview.series]
    )
    const rate = clickRate(overview.totals)

    return (
        <section
            className="flex min-w-0 flex-col gap-3 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-overview-sent-chart"
        >
            <div className="flex flex-wrap items-start gap-x-6 gap-y-2">
                <div>
                    <h3 className="m-0 text-sm font-semibold">Sent to converted</h3>
                    <p className="m-0 text-xs text-secondary">Counts are events, not unique recipients.</p>
                </div>
                <div className="ml-auto flex flex-wrap gap-5 text-right">
                    <div>
                        <div className="text-xs text-tertiary">Sent</div>
                        <div className="flex items-baseline justify-end gap-1.5">
                            <span className="text-base font-semibold tabular-nums">
                                {humanFriendlyNumber(sentCount(overview.totals))}
                            </span>
                            <MessagingDelta
                                deltaPct={overview.previous_totals === null ? null : overview.sent_delta_pct}
                            />
                        </div>
                    </div>
                    <div>
                        <div className="text-xs text-tertiary">Click rate</div>
                        <div className="text-base font-semibold tabular-nums">
                            {rate === null ? '-' : percentage(rate, 1)}
                        </div>
                    </div>
                    <div>
                        <div className="text-xs text-tertiary">Conversions</div>
                        <div className="text-base font-semibold tabular-nums">
                            {humanFriendlyNumber(overview.totals.workflow_conversions)}
                        </div>
                    </div>
                </div>
            </div>
            <div className="flex h-64 flex-col">
                <TimeSeriesLineChart
                    series={series}
                    labels={overview.series.labels}
                    theme={theme}
                    config={{
                        xAxis: { timezone: 'UTC', interval: overview.interval },
                        yAxis: { format: 'short' },
                        legend: {
                            show: true,
                            position: 'bottom',
                            hiddenKeys,
                            onToggleSeries: (key: string) =>
                                setHiddenKeys((keys) =>
                                    keys.includes(key) ? keys.filter((k) => k !== key) : [...keys, key]
                                ),
                        },
                    }}
                />
            </div>
        </section>
    )
}
