import { useActions, useValues } from 'kea'

import { IconClock } from '@posthog/icons'
import { LemonButton, LemonTable, LemonTag, Link, Tooltip } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import type { GenerationTrendDayApi } from '../generated/api.schemas'
import { formatErrorRate, formatLLMCost, formatLLMLatency } from '../utils'
import { compareClusterDays, type GroupComparison, percentagePoints } from './clusterComparison'
import { getClusterColor } from './clusterMapSeries'
import { ClusterMemberTable } from './ClusterMemberTable'
import { clustersLogic } from './clustersLogic'
import { OUTLIER_COLOR } from './constants'
import type { Cluster, ClusterMetrics } from './types'

interface ClusterRow {
    id: string
    title: string
    description?: string
    size: number
    cluster?: Cluster
    trend?: GroupComparison
}

export function ClustersTable({
    today,
    previous,
    onHistory,
    historyOnly = false,
}: {
    today?: GenerationTrendDayApi
    previous?: GenerationTrendDayApi
    historyOnly?: boolean
    onHistory?: (id: string) => void
}): JSX.Element {
    const { filteredSortedClusters, currentRun, expandedClusterIds, clusterMetrics, clusteringLevel, effectiveRunId } =
        useValues(clustersLogic)
    const { toggleClusterExpanded, setHoveredClusterId } = useActions(clustersLogic)
    const changes = today ? compareClusterDays(today, previous) : []
    const byId = new Map(changes.map((record) => [record.group.id, record]))
    const rows: ClusterRow[] = (historyOnly ? [] : filteredSortedClusters).map((cluster) => ({
        id: String(cluster.cluster_id),
        title: cluster.title,
        description:
            cluster.description || (cluster.trend_id ? byId.get(cluster.trend_id)?.group.description : undefined),
        size: cluster.size,
        cluster,
        trend: cluster.trend_id ? byId.get(cluster.trend_id) : undefined,
    }))
    for (const trend of changes.filter((record) => historyOnly || record.status === 'Disappeared')) {
        rows.push({
            id: trend.group.id,
            title: trend.group.title,
            description: trend.group.description,
            size: trend.count,
            trend,
        })
    }
    const metrics = (row: ClusterRow): ClusterMetrics | undefined =>
        row.cluster ? clusterMetrics[row.cluster.cluster_id] : undefined
    return (
        <div onMouseLeave={() => setHoveredClusterId(null)}>
            <LemonTable<ClusterRow>
                size="small"
                dataSource={rows}
                rowKey="id"
                expandable={{
                    rowExpandable: (row) => !!row.cluster,
                    isRowExpanded: ({ cluster }) => !!cluster && expandedClusterIds.has(cluster.cluster_id),
                    onRowExpand: ({ cluster }) => cluster && toggleClusterExpanded(cluster.cluster_id),
                    onRowCollapse: ({ cluster }) => cluster && toggleClusterExpanded(cluster.cluster_id),
                    expandedRowRender: ({ cluster }) => (cluster ? <ClusterMemberTable cluster={cluster} /> : null),
                }}
                onRow={({ cluster }) => ({
                    onMouseEnter: () => setHoveredClusterId(cluster?.cluster_id ?? null),
                    onMouseLeave: () => setHoveredClusterId(null),
                    'data-attr': 'clusters-card-header',
                })}
                columns={[
                    {
                        title: 'Cluster',
                        key: 'cluster',
                        render: (_, { cluster, title, description, trend }) => (
                            <div className="flex items-start gap-2 py-1 min-w-32">
                                <span
                                    className="mt-1.5 size-2 shrink-0 rounded-full"
                                    style={{
                                        backgroundColor: cluster ? getClusterColor(cluster) : OUTLIER_COLOR,
                                    }}
                                />
                                <div className="min-w-0">
                                    <div className="flex items-baseline flex-wrap gap-x-2 gap-y-1">
                                        {cluster ? (
                                            <Link
                                                className="font-semibold"
                                                to={urls.aiObservabilityCluster(
                                                    effectiveRunId || '',
                                                    cluster.cluster_id
                                                )}
                                                data-attr="clusters-card-title-link"
                                            >
                                                {title}
                                            </Link>
                                        ) : (
                                            <span className="text-muted">{title}</span>
                                        )}
                                        {trend?.status && trend.status !== 'Continuing' && (
                                            <LemonTag
                                                size="small"
                                                type={
                                                    trend.status === 'New'
                                                        ? 'completion'
                                                        : trend.status === 'Returning'
                                                          ? 'option'
                                                          : 'muted'
                                                }
                                            >
                                                {trend.status}
                                            </LemonTag>
                                        )}
                                    </div>
                                    {description && (
                                        <Tooltip title={description}>
                                            <div className="text-xs text-muted line-clamp-1">{description}</div>
                                        </Tooltip>
                                    )}
                                </div>
                            </div>
                        ),
                    },
                    {
                        title: 'Count',
                        key: 'size',
                        align: 'right',
                        sorter: (a, b) => a.size - b.size,
                        render: (_, cluster) => (
                            <div className="tabular-nums">
                                <div>{cluster.size.toLocaleString()}</div>
                                <div className="text-xs text-muted">
                                    {(
                                        (100 * cluster.size) /
                                        (today?.sampled || currentRun?.totalItemsAnalyzed || 1)
                                    ).toFixed(today ? 1 : 0)}
                                    %
                                </div>
                            </div>
                        ),
                    },
                    ...(today
                        ? [
                              {
                                  title: (
                                      <Tooltip title="Change in share of the whole sample, in percentage points">
                                          <span>Change</span>
                                      </Tooltip>
                                  ),
                                  key: 'change',
                                  align: 'right' as const,
                                  sorter: (a: ClusterRow, b: ClusterRow) =>
                                      (a.trend?.change ?? -Infinity) - (b.trend?.change ?? -Infinity),
                                  render: (_: unknown, { trend }: ClusterRow) =>
                                      trend ? (
                                          <LemonButton
                                              className="ml-auto whitespace-nowrap tabular-nums"
                                              size="xsmall"
                                              type="tertiary"
                                              aria-label={`History of ${trend.group.title}`}
                                              icon={<IconClock />}
                                              tooltip={`${trend.previousShare === null ? 'First clustered day' : `${trend.previousShare.toFixed(1)}% → ${trend.share.toFixed(1)}%`}. View history`}
                                              onClick={() => onHistory?.(trend.group.id)}
                                          >
                                              {percentagePoints(trend.change)}
                                          </LemonButton>
                                      ) : (
                                          <span className="text-muted">—</span>
                                      ),
                              },
                          ]
                        : []),
                    {
                        title: 'Avg. cost',
                        key: 'cost',
                        align: 'right',
                        sorter: (a, b) => (metrics(a)?.avgCost ?? -1) - (metrics(b)?.avgCost ?? -1),
                        render: (_, cluster) => {
                            const value = metrics(cluster)?.avgCost
                            return value != null ? formatLLMCost(value) : '—'
                        },
                    },
                    {
                        title: 'Avg. latency',
                        key: 'latency',
                        align: 'right',
                        sorter: (a, b) => (metrics(a)?.avgLatency ?? -1) - (metrics(b)?.avgLatency ?? -1),
                        render: (_, cluster) => {
                            const value = metrics(cluster)?.avgLatency
                            return value != null ? formatLLMLatency(value) : '—'
                        },
                    },
                    {
                        title: clusteringLevel === 'evaluation' ? 'Pass rate' : 'Errors',
                        key: 'errors',
                        align: 'right',
                        render: (_, cluster) => {
                            const itemMetrics = metrics(cluster)
                            const value =
                                clusteringLevel === 'evaluation' ? itemMetrics?.passRate : itemMetrics?.errorRate
                            return value != null ? (
                                <LemonTag
                                    type={clusteringLevel !== 'evaluation' && value > 0 ? 'danger' : 'muted'}
                                    size="small"
                                >
                                    {formatErrorRate(value)}
                                </LemonTag>
                            ) : (
                                '—'
                            )
                        },
                    },
                ]}
            />
        </div>
    )
}
