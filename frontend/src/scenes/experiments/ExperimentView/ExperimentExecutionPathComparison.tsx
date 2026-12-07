import { useValues } from 'kea'
import { useCallback, useState } from 'react'

import { LemonButton, LemonTabs } from '@posthog/lemon-ui'

import { DebugCHQueries } from 'lib/components/Shortcuts/utils/DebugCHQueries'
import { LemonTable, LemonTableColumns } from 'lib/lemon-ui/LemonTable'
import { LemonTag } from 'lib/lemon-ui/LemonTag'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { objectsEqual } from 'lib/utils/objects'
import { runWithLimit } from 'scenes/dashboard/dashboardUtils'
import { teamLogic } from 'scenes/teamLogic'

import { performQuery } from '~/queries/query'
import { setLatestVersionsOnQuery } from '~/queries/schema/query-versions'
import {
    CurrencyCode,
    ExperimentMetric,
    ExperimentQueryResponse,
    ExperimentStatsBaseValidated,
    ExperimentVariantResultBayesian,
    ExperimentVariantResultFrequentist,
    NewExperimentQueryResponse,
    NodeKind,
} from '~/queries/schema/schema-general'

import {
    formatMetricValue,
    getDefaultMetricTitle,
} from 'products/experiments/frontend/components/MetricsView/shared/utils'
import { getExperimentRefreshMode } from 'products/experiments/frontend/metricQueryUtils'
import { type ExperimentSavedMetric, sharedMetricsToExperimentMetrics } from 'products/experiments/frontend/utils'

import { experimentLogic } from '../experimentLogic'

const COMPARISON_CONCURRENCY_LIMIT = 10

interface PathResult {
    response: ExperimentQueryResponse | null
    durationMs: number | null
    error: string | null
    loading: boolean
}

const EMPTY_PATH_RESULT: PathResult = { response: null, durationMs: null, error: null, loading: false }

interface ComparisonRow {
    variant: string
    directCount: number | null
    precomputedCount: number | null
    directValue: string
    precomputedValue: string
    match: boolean | null
}

function isNewResponse(response: ExperimentQueryResponse): response is NewExperimentQueryResponse {
    return 'baseline' in response && response.baseline !== null
}

function buildComparisonRows(
    direct: ExperimentQueryResponse,
    precomputed: ExperimentQueryResponse,
    metric: ExperimentMetric,
    baseCurrency: CurrencyCode
): ComparisonRow[] {
    if (!isNewResponse(direct) || !isNewResponse(precomputed)) {
        return []
    }

    const rows: ComparisonRow[] = []

    const directBaseline = direct.baseline
    const precomputedBaseline = precomputed.baseline
    if (directBaseline && precomputedBaseline) {
        rows.push(buildRow(directBaseline, precomputedBaseline, metric, baseCurrency))
    }

    const directVariants = direct.variant_results || []
    const precomputedVariants = precomputed.variant_results || []

    for (const dv of directVariants) {
        // oxlint-disable-next-line react-doctor/js-index-maps
        const pv = precomputedVariants.find((v) => v.key === dv.key)
        rows.push(buildRow(dv, pv ?? null, metric, baseCurrency))
    }

    return rows
}

function buildRow(
    direct: ExperimentStatsBaseValidated,
    precomputed: ExperimentStatsBaseValidated | null,
    metric: ExperimentMetric,
    baseCurrency: CurrencyCode
): ComparisonRow {
    return {
        variant: direct.key,
        directCount: direct.number_of_samples,
        precomputedCount: precomputed?.number_of_samples ?? null,
        directValue: formatMetricValue(direct, metric, baseCurrency),
        precomputedValue: precomputed ? formatMetricValue(precomputed, metric, baseCurrency) : '—',
        match:
            precomputed != null
                ? direct.number_of_samples === precomputed.number_of_samples &&
                  direct.sum === precomputed.sum &&
                  direct.denominator_sum === precomputed.denominator_sum &&
                  objectsEqual(direct.quantile_grid ?? null, precomputed.quantile_grid ?? null)
                : null,
    }
}

function getSignificance(
    response: ExperimentQueryResponse
): { significant: boolean; pValue?: number; chanceToWin?: number } | null {
    if (!isNewResponse(response)) {
        return null
    }
    const firstVariant = response.variant_results?.[0]
    if (!firstVariant) {
        return null
    }
    if ('p_value' in firstVariant) {
        const v = firstVariant as ExperimentVariantResultFrequentist
        return { significant: !!v.significant, pValue: v.p_value }
    }
    if ('chance_to_win' in firstVariant) {
        const v = firstVariant as ExperimentVariantResultBayesian
        return { significant: !!v.significant, chanceToWin: v.chance_to_win }
    }
    return null
}

async function runPathQuery(
    metric: ExperimentMetric,
    experimentId: number,
    mode: 'direct' | 'precomputed',
    featureFlags: Record<string, boolean | string>
): Promise<PathResult> {
    const query = {
        kind: NodeKind.ExperimentQuery as const,
        metric,
        experiment_id: experimentId,
        precomputation_mode: mode,
    }
    const startTime = performance.now()
    try {
        const response = await performQuery(
            setLatestVersionsOnQuery(query),
            undefined,
            getExperimentRefreshMode(featureFlags, true)
        )
        return {
            response: response as ExperimentQueryResponse,
            durationMs: Math.round(performance.now() - startTime),
            error: null,
            loading: false,
        }
    } catch (e: any) {
        return {
            response: null,
            durationMs: Math.round(performance.now() - startTime),
            error: e?.message || 'Unknown error',
            loading: false,
        }
    }
}

function MetricComparisonResults({
    metric,
    direct,
    precomputed,
}: {
    metric: ExperimentMetric
    direct: PathResult
    precomputed: PathResult
}): JSX.Element | null {
    const { baseCurrency } = useValues(teamLogic)
    if (!direct.loading && !direct.response && !direct.error) {
        return null
    }

    const hasResults = direct.response && precomputed.response
    const comparisonRows = hasResults
        ? buildComparisonRows(direct.response!, precomputed.response!, metric, baseCurrency)
        : []
    const directSig = direct.response ? getSignificance(direct.response) : null
    const precomputedSig = precomputed.response ? getSignificance(precomputed.response) : null

    const columns: LemonTableColumns<ComparisonRow> = [
        {
            title: 'Variant',
            dataIndex: 'variant',
            key: 'variant',
        },
        {
            title: 'Direct count',
            key: 'directCount',
            render: (_, row) => row.directCount ?? '—',
        },
        {
            title: 'Precomputed count',
            key: 'precomputedCount',
            render: (_, row) => row.precomputedCount ?? '—',
        },
        {
            title: 'Direct value',
            key: 'directValue',
            dataIndex: 'directValue',
        },
        {
            title: 'Precomputed value',
            key: 'precomputedValue',
            dataIndex: 'precomputedValue',
        },
        {
            title: 'Match',
            key: 'match',
            render: (_, row) =>
                row.match === null ? (
                    '—'
                ) : row.match ? (
                    <LemonTag type="success">Yes</LemonTag>
                ) : (
                    <LemonTag type="danger">No</LemonTag>
                ),
        },
    ]

    return (
        <div className="mt-2">
            <div className="flex gap-4 mb-2">
                <div className="flex items-center gap-1">
                    <span className="text-muted">Direct:</span>
                    {direct.loading ? (
                        <Spinner />
                    ) : direct.error ? (
                        <LemonTag type="danger">Error</LemonTag>
                    ) : (
                        <LemonTag type="default">{direct.durationMs}ms</LemonTag>
                    )}
                </div>
                <div className="flex items-center gap-1">
                    <span className="text-muted">Precomputed:</span>
                    {precomputed.loading ? (
                        <Spinner />
                    ) : precomputed.error ? (
                        <LemonTag type="danger">Error</LemonTag>
                    ) : (
                        <LemonTag type="default">{precomputed.durationMs}ms</LemonTag>
                    )}
                </div>
                {direct.durationMs && precomputed.durationMs && (
                    <div className="flex items-center gap-1">
                        <span className="text-muted">Speedup:</span>
                        <LemonTag type={precomputed.durationMs < direct.durationMs ? 'success' : 'warning'}>
                            {(direct.durationMs / precomputed.durationMs).toFixed(2)}x
                        </LemonTag>
                    </div>
                )}
            </div>

            {directSig && precomputedSig && (
                <div className="flex gap-4 mb-2">
                    <div className="flex items-center gap-1">
                        <span className="text-muted">Direct significant:</span>
                        <LemonTag type={directSig.significant ? 'success' : 'default'}>
                            {directSig.significant ? 'Yes' : 'No'}
                            {directSig.pValue != null ? ` (p=${directSig.pValue.toFixed(4)})` : ''}
                            {directSig.chanceToWin != null ? ` (${(directSig.chanceToWin * 100).toFixed(1)}%)` : ''}
                        </LemonTag>
                    </div>
                    <div className="flex items-center gap-1">
                        <span className="text-muted">Precomputed significant:</span>
                        <LemonTag type={precomputedSig.significant ? 'success' : 'default'}>
                            {precomputedSig.significant ? 'Yes' : 'No'}
                            {precomputedSig.pValue != null ? ` (p=${precomputedSig.pValue.toFixed(4)})` : ''}
                            {precomputedSig.chanceToWin != null
                                ? ` (${(precomputedSig.chanceToWin * 100).toFixed(1)}%)`
                                : ''}
                        </LemonTag>
                    </div>
                </div>
            )}

            {direct.error && <div className="text-danger text-sm mb-1">Direct error: {direct.error}</div>}
            {precomputed.error && (
                <div className="text-danger text-sm mb-1">Precomputed error: {precomputed.error}</div>
            )}

            {comparisonRows.length > 0 && <LemonTable dataSource={comparisonRows} columns={columns} size="small" />}
        </div>
    )
}

interface MetricEntry {
    metric: ExperimentMetric
    isPrimary: boolean
    index: number
}

function ExperimentExecutionPathComparison({ experimentId }: { experimentId: number }): JSX.Element {
    const { experiment } = useValues(experimentLogic)
    const { featureFlags } = useValues(featureFlagLogic)

    const [results, setResults] = useState<Record<string, { direct: PathResult; precomputed: PathResult }>>({})
    const [runAllInProgress, setRunAllInProgress] = useState(false)

    const savedMetrics = experiment.saved_metrics as ExperimentSavedMetric[] | undefined
    const sharedPrimaryMetrics = sharedMetricsToExperimentMetrics(savedMetrics, 'primary')
    const sharedSecondaryMetrics = sharedMetricsToExperimentMetrics(savedMetrics, 'secondary')

    const primaryMetrics = [...(experiment.metrics || []), ...sharedPrimaryMetrics].filter(
        (m): m is ExperimentMetric => m.kind === NodeKind.ExperimentMetric
    )
    const secondaryMetrics = [...(experiment.metrics_secondary || []), ...sharedSecondaryMetrics].filter(
        (m): m is ExperimentMetric => m.kind === NodeKind.ExperimentMetric
    )

    const allMetrics: MetricEntry[] = [
        ...primaryMetrics.map((metric, i) => ({ metric, isPrimary: true, index: i })),
        ...secondaryMetrics.map((metric, i) => ({ metric, isPrimary: false, index: i })),
    ]

    const metricKey = (entry: MetricEntry): string => `${entry.isPrimary ? 'primary' : 'secondary'}-${entry.index}`

    const runSingleComparison = useCallback(
        async (entry: MetricEntry): Promise<void> => {
            const key = metricKey(entry)
            setResults((prev) => ({
                ...prev,
                [key]: {
                    direct: { ...EMPTY_PATH_RESULT, loading: true },
                    precomputed: { ...EMPTY_PATH_RESULT, loading: true },
                },
            }))

            const [direct, precomputed] = await Promise.all([
                runPathQuery(entry.metric, experimentId, 'direct', featureFlags),
                runPathQuery(entry.metric, experimentId, 'precomputed', featureFlags),
            ])

            setResults((prev) => ({ ...prev, [key]: { direct, precomputed } }))
        },
        [experimentId, featureFlags]
    )

    const runAll = useCallback(async (): Promise<void> => {
        setRunAllInProgress(true)

        // Mark all as loading
        const loadingState: Record<string, { direct: PathResult; precomputed: PathResult }> = {}
        for (const entry of allMetrics) {
            loadingState[metricKey(entry)] = {
                direct: { ...EMPTY_PATH_RESULT, loading: true },
                precomputed: { ...EMPTY_PATH_RESULT, loading: true },
            }
        }
        setResults(loadingState)

        // Each task runs both paths for one metric
        const tasks = allMetrics.map((entry) => async () => {
            const [direct, precomputed] = await Promise.all([
                runPathQuery(entry.metric, experimentId, 'direct', featureFlags),
                runPathQuery(entry.metric, experimentId, 'precomputed', featureFlags),
            ])
            setResults((prev) => ({ ...prev, [metricKey(entry)]: { direct, precomputed } }))
        })

        await runWithLimit(tasks, COMPARISON_CONCURRENCY_LIMIT)
        setRunAllInProgress(false)
    }, [allMetrics, experimentId, featureFlags])

    if (allMetrics.length === 0) {
        return <div className="text-muted">No metrics configured.</div>
    }

    const anyLoading = runAllInProgress || Object.values(results).some((r) => r.direct.loading || r.precomputed.loading)

    return (
        <div>
            <div className="flex items-center justify-between mb-3">
                <div>
                    <h3 className="font-semibold mb-1">Execution path comparison</h3>
                    <p className="text-muted text-sm">
                        Run each metric through both direct scan and precomputed paths to compare timing and results.
                    </p>
                </div>
                <LemonButton
                    type="primary"
                    size="small"
                    onClick={runAll}
                    disabledReason={anyLoading ? 'Running...' : undefined}
                >
                    {runAllInProgress ? <Spinner className="mr-1" /> : null}
                    Run all
                </LemonButton>
            </div>
            {allMetrics.map((entry) => {
                const key = metricKey(entry)
                const result = results[key]
                const title = entry.metric.name || getDefaultMetricTitle(entry.metric)
                const isLoading = result?.direct.loading || result?.precomputed.loading

                return (
                    <div key={key} className="border rounded p-3 mb-3">
                        <div className="flex items-center justify-between mb-2">
                            <span className="font-semibold">
                                {entry.isPrimary ? 'Primary' : 'Secondary'} #{entry.index + 1}: {title}
                            </span>
                            <LemonButton
                                type="secondary"
                                size="small"
                                onClick={() => runSingleComparison(entry)}
                                disabledReason={isLoading ? 'Running...' : undefined}
                            >
                                {isLoading ? <Spinner className="mr-1" /> : null}
                                Compare paths
                            </LemonButton>
                        </div>
                        {result && (
                            <MetricComparisonResults
                                metric={entry.metric}
                                direct={result.direct}
                                precomputed={result.precomputed}
                            />
                        )}
                    </div>
                )
            })}
        </div>
    )
}

export function ExperimentDebugPanel({ experimentId }: { experimentId: number | null }): JSX.Element {
    const [activeTab, setActiveTab] = useState('query-log')

    return (
        <LemonTabs
            activeKey={activeTab}
            onChange={setActiveTab}
            tabs={[
                {
                    key: 'query-log',
                    label: 'Query log',
                    content: <DebugCHQueries experimentId={experimentId} />,
                },
                ...(experimentId != null
                    ? [
                          {
                              key: 'path-comparison',
                              label: 'Path comparison',
                              content: <ExperimentExecutionPathComparison experimentId={experimentId} />,
                          },
                      ]
                    : []),
            ]}
        />
    )
}
