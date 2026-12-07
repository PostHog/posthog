import { MessageSquare } from 'lucide-react'
import { useMemo } from 'react'

import { cn, Text } from '@posthog/quill'
import { Sparkline } from '@posthog/quill-charts'

import { type HomeBriefingDays, type HomeMetric, homePeriodLabel } from '../../../apps/home-data'
import { useMcpChartTheme } from '../../charts/theme'
import { deltaDescription, formatMetricValue, metricDelta, sparklineDomain } from './briefing-format'
import { DeltaBadge } from './DeltaBadge'
import { useCountUp } from './useCountUp'

export function KpiTile({
    metric,
    days,
    className,
    onAsk,
}: {
    metric: HomeMetric
    days: HomeBriefingDays
    className?: string
    onAsk: () => void
}): JSX.Element {
    const counted = useCountUp(metric.value)
    const theme = useMcpChartTheme()
    const domain = useMemo(() => sparklineDomain(metric.series), [metric.series])
    const value = formatMetricValue(metric.value, metric.format)
    const delta = metricDelta(metric.change, metric.higher_is_better)
    const previous = metric.previous === null ? null : formatMetricValue(metric.previous, metric.format)
    const comparison = delta ? `, ${deltaDescription(delta)} from the previous period` : ''

    return (
        <button
            type="button"
            onClick={onAsk}
            aria-label={`Ask about ${metric.label}. ${homePeriodLabel(days)}: ${value}${comparison}.`}
            className={cn(
                'group/kpi flex min-w-0 flex-col gap-1.5 bg-card px-4 py-3 text-left outline-none transition-colors hover:bg-fill-hover focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset',
                className
            )}
        >
            <span className="flex min-w-0 items-center justify-between gap-2">
                <Text size="xs" variant="muted" render={<span />} className="truncate">
                    {metric.label}
                </Text>
                <MessageSquare
                    aria-hidden
                    className="size-3.5 shrink-0 text-muted-foreground opacity-0 transition-opacity group-hover/kpi:opacity-100 group-focus-visible/kpi:opacity-100 motion-reduce:transition-none"
                />
            </span>
            <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
                <span
                    translate="no"
                    className="grid text-2xl font-semibold tracking-tight text-foreground tabular-nums"
                >
                    <span aria-hidden className="invisible col-start-1 row-start-1">
                        {value}
                    </span>
                    <span className="col-start-1 row-start-1">{formatMetricValue(counted, metric.format)}</span>
                </span>
                {delta ? <DeltaBadge delta={delta} /> : null}
            </span>
            {metric.series.length > 1 ? (
                <Sparkline
                    data={metric.series}
                    height={32}
                    theme={theme}
                    valueDomain={domain}
                    className="pointer-events-none"
                />
            ) : (
                <span className="flex h-8 min-w-0 items-end">
                    {previous === null ? null : (
                        <Text size="xs" variant="muted" render={<span />} className="truncate">
                            Previous period: <span translate="no">{previous}</span>
                        </Text>
                    )}
                </span>
            )}
        </button>
    )
}
