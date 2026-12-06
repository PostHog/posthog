import { Sparkline } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'

export function MessagingMetricCell({
    value,
    series,
    extra,
}: {
    value: string | null
    series: number[] | null
    extra?: JSX.Element | null
}): JSX.Element {
    const theme = useChartTheme()
    if (value === null) {
        return <span className="text-tertiary">-</span>
    }
    return (
        <div className="flex flex-col gap-1">
            <span className="flex items-baseline gap-1.5">
                <span className="font-semibold tabular-nums">{value}</span>
                {extra}
            </span>
            {series && series.length > 1 && (
                <div className="w-24" aria-hidden>
                    <Sparkline data={series} theme={theme} color={theme.colors[0]} height={20} />
                </div>
            )}
        </div>
    )
}
