import { Sparkline } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'

/**
 * A value with its trend. A rate across several buckets draws as a line. A one-off send, such as a broadcast,
 * has one bucket with sends, so it draws the counts as bars, which reads as when it went out.
 */
export function MessageMetricCell({
    value,
    rate,
    counts,
    extra,
    'data-attr': dataAttr,
}: {
    value: string | null
    rate: number[] | null
    counts: number[] | null
    extra?: JSX.Element | null
    'data-attr': string
}): JSX.Element {
    const theme = useChartTheme()
    if (value === null) {
        return <span className="text-tertiary">-</span>
    }
    const line = rate && rate.length > 1 ? rate : null
    const bars = !line && counts?.some((count) => count > 0) ? counts : null
    const data = line ?? bars
    return (
        <div className="flex flex-col gap-1" data-attr={dataAttr}>
            <span className="flex items-baseline gap-1.5">
                <span className="font-semibold tabular-nums">{value}</span>
                {extra}
            </span>
            {data && (
                <div className="w-24" aria-hidden>
                    <Sparkline
                        data={data}
                        type={line ? 'line' : 'bar'}
                        theme={theme}
                        color={theme.colors[0]}
                        height={20}
                        valueDomain={{ include: [0] }}
                    />
                </div>
            )}
        </div>
    )
}
