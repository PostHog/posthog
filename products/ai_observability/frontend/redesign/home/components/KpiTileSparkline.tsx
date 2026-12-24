import { useMemo } from 'react'

import { Sparkline } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'

import { partialSparklineSeries } from '../../shared/partialBucket'

export interface KpiTileSparklineProps {
    series: (number | null)[]
    lastBucketPartial: boolean
}

export function KpiTileSparkline({ series, lastBucketPartial }: KpiTileSparklineProps): JSX.Element {
    const theme = useChartTheme()
    const sparklineSeries = useMemo(
        () =>
            partialSparklineSeries(
                series.map((value) => value ?? NaN),
                theme.colors[0],
                lastBucketPartial
            ),
        [series, theme, lastBucketPartial]
    )
    return <Sparkline series={sparklineSeries} theme={theme} height={32} />
}
