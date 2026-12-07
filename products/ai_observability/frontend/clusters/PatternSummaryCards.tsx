import { useValues } from 'kea'

import { AnalyticsMetricCard } from 'lib/components/AnalyticsMetricCard/AnalyticsMetricCard'

import { formatErrorRate, formatLLMLatency } from '../utils'
import { clustersLogic } from './clustersLogic'

export function PatternSummaryCards(): JSX.Element | null {
    const {
        currentRun,
        currentRunMatchesLevel,
        clusteringLevel,
        filteredItemCount,
        visibleItemMetrics,
        anyFiltersActive,
        propertyFilteredItemIdsLoading,
        clusterMetricsLoading,
    } = useValues(clustersLogic)
    if (!currentRun || !currentRunMatchesLevel || clusteringLevel === 'evaluation') {
        return null
    }

    const count = anyFiltersActive ? filteredItemCount : currentRun.totalItemsAnalyzed
    const filtering = anyFiltersActive && propertyFilteredItemIdsLoading
    const loadingMetrics = filtering || clusterMetricsLoading
    const latencyDescription =
        clusteringLevel === 'trace'
            ? 'of the longest measured AI event in each visible trace.'
            : 'of measured generation latencies.'

    return (
        <section aria-label="Pattern summary" className="grid grid-cols-2 gap-2 @[540px]:grid-cols-4">
            <AnalyticsMetricCard
                compact
                title={clusteringLevel === 'trace' ? 'Traces' : 'Generations'}
                value={count}
                loading={filtering}
            />
            <AnalyticsMetricCard
                compact
                title={
                    <span title="Percentage of visible items with at least one error, among items with metrics.">
                        Error rate
                    </span>
                }
                value={visibleItemMetrics.errorRate ?? undefined}
                formatValue={formatErrorRate}
                loading={loadingMetrics}
                emptyMessage="—"
            />
            {[
                { label: 'P50 latency', statistic: 'Median', value: visibleItemMetrics.p50Latency },
                { label: 'P95 latency', statistic: '95th percentile', value: visibleItemMetrics.p95Latency },
            ].map(({ label, statistic, value }) => (
                <AnalyticsMetricCard
                    key={label}
                    compact
                    title={<span title={`${statistic} ${latencyDescription}`}>{label}</span>}
                    value={value ?? undefined}
                    formatValue={formatLLMLatency}
                    loading={loadingMetrics}
                    emptyMessage="—"
                />
            ))}
        </section>
    )
}
