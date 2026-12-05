import { useMemo } from 'react'

import { Legend, LegendItem, ProportionBar, ProportionBarConfig, Series } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { getColorVar } from 'lib/colors'
import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type { MessagingCountsApi } from 'products/workflows/frontend/generated/api.schemas'

const BAR_CONFIG: ProportionBarConfig = { legend: { show: false } }

export function MessagingDeliverabilityBar({ totals }: { totals: MessagingCountsApi }): JSX.Element | null {
    const theme = useChartTheme()
    const { series, legendItems } = useMemo(() => {
        const parts = [
            { key: 'delivered', label: 'Delivered', value: totals.email_delivered, color: 'color-emerald-500' },
            { key: 'push_sent', label: 'Push sent', value: totals.push_sent, color: 'color-sky-500' },
            { key: 'bounced', label: 'Bounced', value: totals.email_bounced, color: 'color-red-500' },
            {
                key: 'failed',
                label: 'Failed',
                value: totals.email_failed + totals.push_failed,
                color: 'color-violet-500',
            },
            { key: 'no_device', label: 'No eligible device', value: totals.push_skipped, color: 'color-amber-500' },
        ].filter((part) => part.value > 0)
        const total = parts.reduce((sum, part) => sum + part.value, 0)
        return {
            series: parts.map(
                (part): Series => ({
                    key: part.key,
                    label: part.label,
                    data: [part.value],
                    color: getColorVar(part.color),
                })
            ),
            legendItems: parts.map(
                (part): LegendItem => ({
                    key: part.key,
                    label: part.label,
                    color: getColorVar(part.color),
                    secondaryLabel: `${percentage(part.value / total, 1)} · ${humanFriendlyNumber(part.value)}`,
                })
            ),
        }
    }, [totals])

    if (series.length === 0) {
        return null
    }
    return (
        <div className="flex flex-col gap-1" data-attr="messaging-overview-deliverability">
            <span className="text-xs font-medium">Deliverability</span>
            <ProportionBar
                series={series}
                theme={theme}
                config={BAR_CONFIG}
                valueFormatter={(value) => humanFriendlyNumber(value)}
            />
            <Legend items={legendItems} align="start" />
        </div>
    )
}
