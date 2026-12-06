import { useMemo } from 'react'

import { Sparkline } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'

import { partialSparklineSeries } from '../../shared/partialBucket'

export interface TrendSparklineProps {
    series: number[]
    /** Whether the last bucket is still filling, so the line dashes into it. */
    lastBucketPartial: boolean
}

// Hidden from assistive technology, because the occurrences and the change next to it carry the same facts as text.
export function TrendSparkline({ series, lastBucketPartial }: TrendSparklineProps): JSX.Element {
    const theme = useChartTheme()
    const sparklineSeries = useMemo(
        () => partialSparklineSeries(series, theme.colors[0], lastBucketPartial),
        [series, theme, lastBucketPartial]
    )
    return (
        <div className="w-24" aria-hidden>
            <Sparkline series={sparklineSeries} theme={theme} height={24} />
        </div>
    )
}
