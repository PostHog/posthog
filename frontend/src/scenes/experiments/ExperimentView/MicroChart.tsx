import { useMemo } from 'react'

import { LineChart, type LineChartConfig } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'

import { ExperimentExposureQueryResponse } from '~/queries/schema/schema-general'

import { buildExposureSeries } from './exposuresTransforms'

interface MicroChartProps {
    exposures: ExperimentExposureQueryResponse
}

const CHART_CONFIG: LineChartConfig = {
    hideXAxis: true,
    hideYAxis: true,
    showGrid: false,
    showCrosshair: false,
    curve: 'monotone',
    margins: { top: 1, right: 0, bottom: 1, left: 0 },
    tooltip: { enabled: false },
}

export function MicroChart({ exposures }: MicroChartProps): JSX.Element | null {
    const theme = useChartTheme()
    const timeseries = exposures?.timeseries
    const { labels, series } = useMemo(() => buildExposureSeries(timeseries ?? []), [timeseries])

    if (!timeseries?.length) {
        return null
    }

    return (
        <div className="inline-flex flex-col w-[60px] h-[20px] pointer-events-none border-b border-r border-primary">
            <LineChart series={series} labels={labels} theme={theme} config={CHART_CONFIG} />
        </div>
    )
}
