import { useActions, useValues } from 'kea'
import { ReactNode, useState } from 'react'

import { teamLogic } from 'scenes/teamLogic'

import { DataNodeLogicProps, dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { TrendsQuery } from '~/queries/schema/schema-general'

import type { SignalReportCheckApi } from 'products/signals/frontend/generated/api.schemas'

import { SignalReport } from '../../types'
import { asReportMetricSeriesQuery, reportMetricSeriesPoints } from '../../utils/reportMetrics'
import { monitoringOutcomeQuery } from '../../utils/reportMonitoringChart'
import { ReportMeasureStage } from './stages/ReportMeasureStage'

interface MeasureProps {
    report: SignalReport
    checks: SignalReportCheckApi[]
    children?: ReactNode
}

function MeasureWithSeries({
    query,
    metricId,
    startedAt,
    ...props
}: MeasureProps & { query: TrendsQuery; metricId: string; startedAt: string }): JSX.Element {
    const { timezone } = useValues(teamLogic)
    // Built once: a rolling stored range resolves against now, and a new range on every render would refetch.
    const [outcomeQuery] = useState(() => monitoringOutcomeQuery(query, startedAt, Date.now(), timezone))
    const seriesProps: DataNodeLogicProps = {
        key: `ReportMetricOutcome.${props.report.id}.${metricId}.${startedAt}`,
        query: outcomeQuery,
        dataNodeCollectionId: `report-metrics-${props.report.id}`,
        autoLoad: true,
    }
    const logic = dataNodeLogic(seriesProps)
    const { response, responseLoading, responseError } = useValues(logic)
    const { loadData } = useActions(logic)
    return (
        <ReportMeasureStage
            {...props}
            metricPoints={response ? reportMetricSeriesPoints(response) : null}
            metricLoading={responseLoading}
            metricFailed={!!responseError}
            onMetricRetry={() => loadData('force_blocking')}
        />
    )
}

/**
 * The Measure stage with the primary metric loaded. A report with no metric query, or whose monitoring has
 * not started, shows the checks only.
 */
export function QuillReportMeasureStage(props: MeasureProps): JSX.Element {
    const primaryMetric = props.report.metrics?.find((metric) => metric.role === 'primary') ?? null
    const seriesQuery = primaryMetric ? asReportMetricSeriesQuery(primaryMetric) : null
    const startedAt = props.report.monitoring_started_at

    if (!primaryMetric || !seriesQuery || !startedAt) {
        return <ReportMeasureStage {...props} metricPoints={null} />
    }
    return (
        <MeasureWithSeries
            key={`${primaryMetric.metric_id}.${startedAt}`}
            {...props}
            query={seriesQuery.source}
            metricId={primaryMetric.metric_id}
            startedAt={startedAt}
        />
    )
}
