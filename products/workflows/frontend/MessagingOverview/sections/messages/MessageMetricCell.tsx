import { Sparkline } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'

/**
 * A value with the counts behind it over the range. A one-off send, such as a broadcast, has one bucket with
 * sends, so its counts draw as bars, which reads as when it went out.
 */
export function MessageMetricCell({
    value,
    counts,
    oneOff,
    extra,
    'data-attr': dataAttr,
}: {
    value: string | null
    counts: number[] | null
    oneOff: boolean
    extra?: JSX.Element | null
    'data-attr': string
}): JSX.Element {
    const theme = useChartTheme()
    if (value === null) {
        return <span className="text-tertiary">-</span>
    }
    const data = counts && counts.length > (oneOff ? 0 : 1) && counts.some((count) => count > 0) ? counts : null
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
                        type={oneOff ? 'bar' : 'line'}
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
