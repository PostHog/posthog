import { useValues } from 'kea'

import { AnalyticsMetricCard } from 'lib/components/AnalyticsMetricCard/AnalyticsMetricCard'
import { percentage } from 'lib/utils/numbers'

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

    const total = currentRun.totalItemsAnalyzed
    const count = anyFiltersActive ? filteredItemCount : total
    const filtering = anyFiltersActive && propertyFilteredItemIdsLoading
    const loadingMetrics = filtering || clusterMetricsLoading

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
                title="Share of run"
                value={total ? count / total : undefined}
                formatValue={percentage}
                loading={filtering}
                emptyMessage="—"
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
            <AnalyticsMetricCard
                compact
                title={
                    <span
                        title={
                            clusteringLevel === 'trace'
                                ? '95th percentile of the longest measured AI event in each visible trace.'
                                : '95th percentile of measured generation latency.'
                        }
                    >
                        P95 latency
                    </span>
                }
                value={visibleItemMetrics.p95Latency ?? undefined}
                formatValue={formatLLMLatency}
                loading={loadingMetrics}
                emptyMessage="—"
            />
        </section>
    )
}
