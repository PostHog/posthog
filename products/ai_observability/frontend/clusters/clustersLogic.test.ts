import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import api from 'lib/api'
import { urls } from 'scenes/urls'

import { initKeaTests } from '~/test/init'

import { traceDrawerLogic } from '../redesign/trace/traceDrawerLogic'
import { clustersLogic } from './clustersLogic'
import { NOISE_CLUSTER_ID } from './constants'
import { EvaluationItemAttributes } from './traceSummaryLoader'
import { Cluster, ClusterMetrics, ClusteringLevel, ClusteringRun } from './types'

describe('cluster level navigation', () => {
    it('opens historical evaluation links and returns to traces on the clusters landing page', async () => {
        initKeaTests()
        const evaluationRunId = '1_evaluation_20260107_120000'
        const traceRunId = '1_trace_20260107_120000'
        const query = jest.spyOn(api, 'queryHogQL').mockImplementation(async (sql) => {
            const level = String(sql).includes('$ai_evaluation_clusters') ? 'evaluation' : 'trace'
            const runId = level === 'evaluation' ? evaluationRunId : traceRunId
            return {
                results: String(sql).includes('$ai_clusters')
                    ? [[runId, '2026-01-01', '2026-01-07', 0, '[]', '2026-01-07T12:00:00Z', null, level]]
                    : [[runId, '2026-01-07', '2026-01-07T12:00:00Z']],
            }
        })
        const logic = clustersLogic()
        logic.mount()
        try {
            router.actions.push(urls.aiObservabilityClusters(evaluationRunId))
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.currentRun?.runId).toBe(evaluationRunId)

            router.actions.push(urls.aiObservabilityClusters())
            await expectLogic(logic).toFinishAllListeners()
            expect(logic.values.clusteringLevel).toBe('trace')
            expect(logic.values.currentRun?.runId).toBe(traceRunId)
        } finally {
            logic.unmount()
            query.mockRestore()
        }
    })

    it('closes the open trace when changing the clustering level', async () => {
        initKeaTests()
        router.actions.push(urls.aiObservabilityClusters(), { order: '-size' })
        const query = jest.spyOn(api, 'queryHogQL').mockResolvedValue({ results: [] })
        const logic = clustersLogic()
        const drawer = traceDrawerLogic({ listId: 'clusters' })
        logic.mount()
        drawer.mount()
        try {
            drawer.actions.openRow({ traceId: 'trace-1', timestamp: '2026-01-01', stepId: 'generation-1' })
            expect(drawer.values.openRef?.traceId).toBe('trace-1')

            logic.actions.setClusteringLevel('generation')

            expect(drawer.values.openRef).toBeNull()
            expect(router.values.searchParams).toEqual({ order: '-size' })
            await expectLogic(logic).toFinishAllListeners()
        } finally {
            drawer.unmount()
            logic.unmount()
            query.mockRestore()
        }
    })

    it.each(['list', 'run'])('ignores a late generation %s response after switching back to traces', async (stage) => {
        initKeaTests()
        let releaseGeneration: () => void = () => {}
        const traceJob = '019cb7f3-a126-7809-bffc-7f13bffe1325'
        const generationJob = '019cb7f3-a126-7809-bffc-7f13bffe1326'
        const generationGate = new Promise<void>((resolve) => {
            releaseGeneration = resolve
        })
        let startedGeneration: () => void = () => {}
        const generationStarted = new Promise<void>((resolve) => {
            startedGeneration = resolve
        })
        const query = jest.spyOn(api, 'queryHogQL').mockImplementation(async (sql) => {
            const isRun = String(sql).includes('$ai_clusters')
            const level = String(sql).includes(generationJob) ? 'generation' : 'trace'
            if (level === 'generation' && isRun === (stage === 'run')) {
                startedGeneration()
                await generationGate
            }
            const jobId = level === 'generation' ? generationJob : traceJob
            const runId = `1_${level}_20260107_120000_${jobId}`
            return {
                results: isRun
                    ? [[runId, '2026-01-01', '2026-01-07', 0, '[]', '2026-01-07T12:00:00Z', null, level]]
                    : [[runId, '2026-01-07', '2026-01-07T12:00:00Z', jobId]],
            }
        })
        const logic = clustersLogic()
        logic.mount()
        try {
            await expectLogic(logic).toFinishAllListeners()
            logic.actions.setSelectedRunId(`1_trace_20260107_120000_${traceJob}`)
            await expectLogic(logic).toFinishAllListeners()
            logic.actions.setClusteringLevel('generation', generationJob)
            await generationStarted
            await expectLogic(logic, () => logic.actions.setClusteringLevel('trace', traceJob)).toDispatchActions([
                'loadClusteringRunsSuccess',
                'loadClusteringRunSuccess',
            ])
            releaseGeneration()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.clusteringLevel).toBe('trace')
            expect(logic.values.currentRun?.runId).toBe(`1_trace_20260107_120000_${traceJob}`)
            expect(logic.values.visibleRuns.map(({ runId }) => runId)).toEqual([`1_trace_20260107_120000_${traceJob}`])
            expect(router.values.location.pathname).toBe(`/project/997${urls.aiObservabilityClusters()}`)
            expect(logic.values.selectedRunId).toBeNull()
        } finally {
            releaseGeneration()
            logic.unmount()
            query.mockRestore()
        }
    })
})

describe('clustersLogic', () => {
    let logic: ReturnType<typeof clustersLogic.build>

    beforeEach(() => {
        initKeaTests()
        logic = clustersLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
    })

    describe('reducers', () => {
        describe('selectedRunId', () => {
            it('sets selected run ID', async () => {
                await expectLogic(logic, () => {
                    logic.actions.setSelectedRunId('test-run-123')
                }).toMatchValues({
                    selectedRunId: 'test-run-123',
                })
            })

            it('clears selected run ID with null', async () => {
                logic.actions.setSelectedRunId('test-run-123')

                await expectLogic(logic, () => {
                    logic.actions.setSelectedRunId(null)
                }).toMatchValues({
                    selectedRunId: null,
                })
            })
        })

        describe('expandedClusterIds', () => {
            it('toggles cluster expansion', async () => {
                await expectLogic(logic, () => {
                    logic.actions.toggleClusterExpanded(0)
                }).toMatchValues({
                    expandedClusterIds: new Set([0]),
                })

                await expectLogic(logic, () => {
                    logic.actions.toggleClusterExpanded(0)
                }).toMatchValues({
                    expandedClusterIds: new Set(),
                })
            })

            it('handles multiple expanded clusters', async () => {
                await expectLogic(logic, () => {
                    logic.actions.toggleClusterExpanded(0)
                    logic.actions.toggleClusterExpanded(1)
                    logic.actions.toggleClusterExpanded(2)
                }).toMatchValues({
                    expandedClusterIds: new Set([0, 1, 2]),
                })

                await expectLogic(logic, () => {
                    logic.actions.toggleClusterExpanded(1)
                }).toMatchValues({
                    expandedClusterIds: new Set([0, 2]),
                })
            })
        })

        describe('traceSummaries', () => {
            it('sets trace summaries', async () => {
                const summaries = {
                    'trace-1': {
                        traceId: 'trace-1',
                        title: 'Test Trace',
                        flowDiagram: 'diagram',
                        bullets: 'bullets',
                        interestingNotes: 'notes',
                        timestamp: '2025-01-05T10:00:00Z',
                    },
                }

                await expectLogic(logic, () => {
                    logic.actions.setTraceSummaries(summaries)
                }).toMatchValues({
                    traceSummaries: summaries,
                })
            })

            it('merges new summaries with existing', async () => {
                const summary1 = {
                    'trace-1': {
                        traceId: 'trace-1',
                        title: 'Trace 1',
                        flowDiagram: '',
                        bullets: '',
                        interestingNotes: '',
                        timestamp: '',
                    },
                }
                const summary2 = {
                    'trace-2': {
                        traceId: 'trace-2',
                        title: 'Trace 2',
                        flowDiagram: '',
                        bullets: '',
                        interestingNotes: '',
                        timestamp: '',
                    },
                }

                logic.actions.setTraceSummaries(summary1)

                await expectLogic(logic, () => {
                    logic.actions.setTraceSummaries(summary2)
                }).toMatchValues({
                    traceSummaries: { ...summary1, ...summary2 },
                })
            })
        })

        describe('isScatterPlotExpanded', () => {
            it('defaults to expanded', () => {
                expect(logic.values.isScatterPlotExpanded).toBe(true)
            })

            it('toggles scatter plot expansion', async () => {
                await expectLogic(logic, () => {
                    logic.actions.toggleScatterPlotExpanded()
                }).toMatchValues({
                    isScatterPlotExpanded: false,
                })

                await expectLogic(logic, () => {
                    logic.actions.toggleScatterPlotExpanded()
                }).toMatchValues({
                    isScatterPlotExpanded: true,
                })
            })
        })

        describe('clusterMetrics', () => {
            it('defaults to empty object', () => {
                expect(logic.values.clusterMetrics).toEqual({})
            })

            it('sets cluster metrics', async () => {
                const metrics: Record<number, ClusterMetrics> = {
                    0: {
                        avgCost: 0.05,
                        avgLatency: 1.5,
                        avgTokens: 500,
                        totalCost: 0.5,
                        errorRate: 0.1,
                        errorCount: 1,
                        itemCount: 10,
                    },
                    1: {
                        avgCost: 0.02,
                        avgLatency: 0.8,
                        avgTokens: 200,
                        totalCost: 0.2,
                        errorRate: 0,
                        errorCount: 0,
                        itemCount: 10,
                    },
                }

                await expectLogic(logic, () => {
                    logic.actions.setClusterMetrics(metrics)
                }).toMatchValues({
                    clusterMetrics: metrics,
                })
            })

            it('clears metrics when clustering level changes', async () => {
                const metrics: Record<number, ClusterMetrics> = {
                    0: {
                        avgCost: 0.05,
                        avgLatency: 1.5,
                        avgTokens: 500,
                        totalCost: 0.5,
                        errorRate: 0.1,
                        errorCount: 1,
                        itemCount: 10,
                    },
                }

                logic.actions.setClusterMetrics(metrics)
                expect(logic.values.clusterMetrics).toEqual(metrics)

                await expectLogic(logic, () => {
                    logic.actions.setClusteringLevel('generation')
                }).toMatchValues({
                    clusterMetrics: {},
                })
            })
        })

        describe('clusterMetricsLoading', () => {
            it('defaults to false', () => {
                expect(logic.values.clusterMetricsLoading).toBe(false)
            })

            it('sets loading state', async () => {
                await expectLogic(logic, () => {
                    logic.actions.setClusterMetricsLoading(true)
                }).toMatchValues({
                    clusterMetricsLoading: true,
                })

                await expectLogic(logic, () => {
                    logic.actions.setClusterMetricsLoading(false)
                }).toMatchValues({
                    clusterMetricsLoading: false,
                })
            })
        })
    })

    describe('selectors', () => {
        it('counts affected items once and takes p50 and p95 across visible measured latencies', () => {
            const metrics = Array.from({ length: 21 }, (_, i) => ({
                itemId: String(i),
                cost: null,
                inputTokens: null,
                outputTokens: null,
                latency: i === 20 ? null : i,
                errorCount: i === 0 ? 3 : 0,
            }))
            logic.actions.setItemMetrics(Object.fromEntries(metrics.map((m) => [m.itemId, m])))
            expect(logic.values.visibleItemMetrics).toEqual({ errorRate: 1 / 21, p50Latency: 9.5, p95Latency: 18 })

            logic.actions.setShouldFilterTestAccounts(true)
            logic.actions.loadPropertyFilteredItemIdsSuccess(new Set(['0', '20']))
            expect(logic.values.visibleItemMetrics).toEqual({ errorRate: 0.5, p50Latency: 0, p95Latency: 0 })
            logic.actions.loadPropertyFilteredItemIdsSuccess(new Set(['missing']))
            expect(logic.values.visibleItemMetrics).toEqual({ errorRate: null, p50Latency: null, p95Latency: null })
        })

        describe('breadcrumbs', () => {
            it('returns clusters breadcrumb with icon type', () => {
                expect(logic.values.breadcrumbs).toEqual([
                    {
                        key: 'AIObservabilityClusters',
                        name: 'Patterns',
                        path: '/ai-observability/clusters',
                        iconType: 'llm_clusters',
                    },
                ])
            })
        })

        const mockCluster1: Cluster = {
            cluster_id: 0,
            size: 10,
            title: 'Cluster A',
            description: 'Description A',
            traces: {
                'trace-1': {
                    distance_to_centroid: 0.1,
                    rank: 0,
                    x: 0.0,
                    y: 0.0,
                    timestamp: '2025-01-05T10:00:00Z',
                    trace_id: 'trace-1',
                },
                'trace-2': {
                    distance_to_centroid: 0.2,
                    rank: 1,
                    x: 0.1,
                    y: 0.1,
                    timestamp: '2025-01-05T11:00:00Z',
                    trace_id: 'trace-2',
                },
            },
            centroid: [1.0],
            centroid_x: 0.05,
            centroid_y: 0.05,
        }

        const mockCluster2: Cluster = {
            cluster_id: 1,
            size: 20,
            title: 'Cluster B',
            description: 'Description B',
            traces: {
                'trace-3': {
                    distance_to_centroid: 0.1,
                    rank: 0,
                    x: 1.0,
                    y: 1.0,
                    timestamp: '2025-01-05T12:00:00Z',
                    trace_id: 'trace-3',
                },
            },
            centroid: [2.0],
            centroid_x: 1.0,
            centroid_y: 1.0,
        }

        const mockNoiseCluster: Cluster = {
            cluster_id: NOISE_CLUSTER_ID,
            size: 5,
            title: 'Outliers',
            description: 'Noise points',
            traces: {
                'trace-noise-1': {
                    distance_to_centroid: 0.9,
                    rank: 0,
                    x: 5.0,
                    y: 5.0,
                    timestamp: '',
                    trace_id: 'trace-noise-1',
                },
            },
            centroid: [],
            centroid_x: 5.0,
            centroid_y: 5.0,
        }

        describe('sortedClusters', () => {
            it('returns empty array when no current run', () => {
                expect(logic.values.sortedClusters).toEqual([])
            })

            it('sorts clusters by size descending', async () => {
                const mockRun: ClusteringRun = {
                    runId: 'test-run',
                    windowStart: '2025-01-01T00:00:00Z',
                    windowEnd: '2025-01-08T00:00:00Z',
                    totalItemsAnalyzed: 30,
                    clusters: [mockCluster1, mockCluster2],
                    timestamp: '2025-01-08T00:00:00Z',
                    clusteringParams: undefined,
                }

                // Set the current run via loader success action
                logic.actions.loadClusteringRunSuccess(mockRun)

                expect(logic.values.sortedClusters[0].cluster_id).toBe(1) // Size 20
                expect(logic.values.sortedClusters[1].cluster_id).toBe(0) // Size 10
            })
        })

        describe('isClusterExpanded', () => {
            it('returns false for non-expanded cluster', () => {
                expect(logic.values.isClusterExpanded(0)).toBe(false)
            })

            it('returns true for expanded cluster', () => {
                logic.actions.toggleClusterExpanded(0)
                expect(logic.values.isClusterExpanded(0)).toBe(true)
            })
        })

        describe('scatterPlotSeries', () => {
            it('creates only item series for regular clusters', async () => {
                const mockRun: ClusteringRun = {
                    runId: 'test-run',
                    windowStart: '2025-01-01T00:00:00Z',
                    windowEnd: '2025-01-08T00:00:00Z',
                    totalItemsAnalyzed: 15,
                    clusters: [mockCluster1, mockCluster2],
                    timestamp: '2025-01-08T00:00:00Z',
                    clusteringParams: undefined,
                }

                logic.actions.loadClusteringRunSuccess(mockRun)

                const series = logic.values.scatterPlotSeries
                expect(series.length).toBe(2)

                const itemSeries = series.filter((d) => !d.label.includes('(centroid)'))
                expect(itemSeries.length).toBe(2)
                expect(itemSeries[0].shape).toBe('circle')
            })

            it('uses cross shape for outlier cluster', async () => {
                const mockRun: ClusteringRun = {
                    runId: 'test-run',
                    windowStart: '2025-01-01T00:00:00Z',
                    windowEnd: '2025-01-08T00:00:00Z',
                    totalItemsAnalyzed: 15,
                    clusters: [mockCluster1, mockNoiseCluster],
                    timestamp: '2025-01-08T00:00:00Z',
                    clusteringParams: undefined,
                }

                logic.actions.loadClusteringRunSuccess(mockRun)

                const series = logic.values.scatterPlotSeries
                const outlierSeries = series.find((d) => d.label === 'Outliers')

                expect(outlierSeries).toMatchObject({ shape: 'cross' })
            })

            it('does not add centroid markers alongside regular clusters or outliers', async () => {
                const mockRun: ClusteringRun = {
                    runId: 'test-run',
                    windowStart: '2025-01-01T00:00:00Z',
                    windowEnd: '2025-01-08T00:00:00Z',
                    totalItemsAnalyzed: 15,
                    clusters: [mockCluster1, mockNoiseCluster],
                    timestamp: '2025-01-08T00:00:00Z',
                    clusteringParams: undefined,
                }

                logic.actions.loadClusteringRunSuccess(mockRun)

                const series = logic.values.scatterPlotSeries
                const centroidSeries = series.filter((d) => d.label.includes('(centroid)'))

                expect(centroidSeries).toEqual([])
            })

            it('carries trace metadata into item points', async () => {
                const mockRun: ClusteringRun = {
                    runId: 'test-run',
                    windowStart: '2025-01-01T00:00:00Z',
                    windowEnd: '2025-01-08T00:00:00Z',
                    totalItemsAnalyzed: 10,
                    clusters: [mockCluster1],
                    timestamp: '2025-01-08T00:00:00Z',
                    clusteringParams: undefined,
                }

                logic.actions.loadClusteringRunSuccess(mockRun)

                const series = logic.values.scatterPlotSeries
                const itemSeries = series.find((d) => d.label === 'Cluster A')

                expect(itemSeries).toMatchObject({
                    points: [
                        { x: 0.0, y: 0.0, meta: { traceId: 'trace-1', timestamp: '2025-01-05T10:00:00Z' } },
                        { x: 0.1, y: 0.1, meta: { traceId: 'trace-2', timestamp: '2025-01-05T11:00:00Z' } },
                    ],
                })
            })
        })

        describe('effectiveRunId', () => {
            it('returns selected run ID when set', async () => {
                logic.actions.setSelectedRunId('selected-run')
                logic.actions.loadClusteringRunsSuccess([
                    { runId: 'first-run', windowEnd: '2025-01-08', label: 'First Run' },
                ])

                expect(logic.values.effectiveRunId).toBe('selected-run')
            })

            it('returns first run ID when none selected', async () => {
                logic.actions.loadClusteringRunsSuccess([
                    { runId: 'first-run', windowEnd: '2025-01-08', label: 'First Run' },
                    { runId: 'second-run', windowEnd: '2025-01-07', label: 'Second Run' },
                ])

                expect(logic.values.effectiveRunId).toBe('first-run')
            })

            it('returns null when no runs available', () => {
                expect(logic.values.effectiveRunId).toBe(null)
            })
        })

        describe('currentRunMatchesLevel', () => {
            it('is false when no run is loaded', () => {
                expect(logic.values.currentRunMatchesLevel).toBe(false)
            })

            it('is true when the loaded run matches the active level', () => {
                logic.actions.setClusteringLevel('generation')
                logic.actions.loadClusteringRunSuccess({
                    runId: 'r',
                    clusters: [],
                    level: 'generation',
                } as unknown as ClusteringRun)

                expect(logic.values.currentRunMatchesLevel).toBe(true)
            })

            it('is false when the loaded run is from a different level (level switch in flight)', () => {
                logic.actions.setClusteringLevel('trace')
                logic.actions.loadClusteringRunSuccess({
                    runId: 'r',
                    clusters: [],
                    level: 'trace',
                } as unknown as ClusteringRun)
                expect(logic.values.currentRunMatchesLevel).toBe(true)

                // Simulate the user switching tabs — the previous run is still in state
                // until the new level's first run resolves. The guard should suppress it.
                logic.actions.setClusteringLevel('generation')
                expect(logic.values.currentRunMatchesLevel).toBe(false)
            })

            it('gates sortedClusters during a level switch', () => {
                logic.actions.setClusteringLevel('trace')
                logic.actions.loadClusteringRunSuccess({
                    runId: 'r',
                    clusters: [
                        {
                            cluster_id: 0,
                            size: 1,
                            title: 'T',
                            description: '',
                            traces: {},
                            centroid: [],
                            centroid_x: 0,
                            centroid_y: 0,
                        },
                    ] as Cluster[],
                    level: 'trace',
                } as unknown as ClusteringRun)
                expect(logic.values.sortedClusters).toHaveLength(1)

                logic.actions.setClusteringLevel('generation')
                expect(logic.values.sortedClusters).toEqual([])
            })
        })

        describe('evaluation filter logic', () => {
            const sampleAttrs: Record<string, EvaluationItemAttributes> = {
                'id-pass-a': { evaluatorName: 'Accuracy', verdict: 'pass' },
                'id-pass-b': { evaluatorName: 'Accuracy', verdict: 'pass' },
                'id-fail-a': { evaluatorName: 'Accuracy', verdict: 'fail' },
                'id-fail-b': { evaluatorName: 'Relevance', verdict: 'fail' },
                'id-na-a': { evaluatorName: 'Relevance', verdict: 'n/a' },
            }

            const setEvalLevelAndAttrs = (): void => {
                logic.actions.syncClusteringLevelFromRun('evaluation')
                logic.actions.setEvaluationItemAttributes(sampleAttrs)
            }

            describe('availableEvaluatorNames', () => {
                it('returns empty when no attributes are loaded', () => {
                    expect(logic.values.availableEvaluatorNames).toEqual([])
                })

                it('aggregates counts by evaluator name, descending', () => {
                    setEvalLevelAndAttrs()
                    expect(logic.values.availableEvaluatorNames).toEqual([
                        { name: 'Accuracy', count: 3 },
                        { name: 'Relevance', count: 2 },
                    ])
                })
            })

            describe('availableVerdictCounts', () => {
                it('returns zero for every verdict when no attributes are loaded', () => {
                    expect(logic.values.availableVerdictCounts).toEqual({
                        pass: 0,
                        fail: 0,
                        'n/a': 0,
                        unknown: 0,
                    })
                })

                it('counts verdicts across loaded attributes', () => {
                    setEvalLevelAndAttrs()
                    expect(logic.values.availableVerdictCounts).toEqual({
                        pass: 2,
                        fail: 2,
                        'n/a': 1,
                        unknown: 0,
                    })
                })
            })

            describe('evalFilterPredicate', () => {
                it('returns true for everything when clustering level is not evaluation', () => {
                    logic.actions.setClusteringLevel('trace')
                    logic.actions.setEvaluationItemAttributes(sampleAttrs)
                    logic.actions.setEvalEvaluatorNamesFilter(['Accuracy'])
                    logic.actions.setEvalVerdictsFilter(['pass'])

                    const predicate = logic.values.evalFilterPredicate
                    for (const id of Object.keys(sampleAttrs)) {
                        expect(predicate(id)).toBe(true)
                    }
                })

                it('returns true for everything when no filters are active', () => {
                    setEvalLevelAndAttrs()

                    const predicate = logic.values.evalFilterPredicate
                    for (const id of Object.keys(sampleAttrs)) {
                        expect(predicate(id)).toBe(true)
                    }
                })

                it('returns true while attributes have not loaded yet (avoid empty flash)', () => {
                    // Eval level + active filter, but attrs map is empty — attrs are in-flight
                    logic.actions.syncClusteringLevelFromRun('evaluation')
                    logic.actions.setEvalEvaluatorNamesFilter(['Accuracy'])

                    // Any id — including ids that would later not match — is accepted in the loading state
                    expect(logic.values.evalFilterPredicate('any-id')).toBe(true)
                    expect(logic.values.evalFilterPredicate('id-fail-b')).toBe(true)
                })

                it('filters by evaluator name', () => {
                    setEvalLevelAndAttrs()
                    logic.actions.setEvalEvaluatorNamesFilter(['Accuracy'])

                    const predicate = logic.values.evalFilterPredicate
                    expect(predicate('id-pass-a')).toBe(true)
                    expect(predicate('id-pass-b')).toBe(true)
                    expect(predicate('id-fail-a')).toBe(true)
                    expect(predicate('id-fail-b')).toBe(false) // Relevance
                    expect(predicate('id-na-a')).toBe(false) // Relevance
                })

                it('filters by verdict', () => {
                    setEvalLevelAndAttrs()
                    logic.actions.setEvalVerdictsFilter(['pass', 'n/a'])

                    const predicate = logic.values.evalFilterPredicate
                    expect(predicate('id-pass-a')).toBe(true)
                    expect(predicate('id-pass-b')).toBe(true)
                    expect(predicate('id-fail-a')).toBe(false)
                    expect(predicate('id-fail-b')).toBe(false)
                    expect(predicate('id-na-a')).toBe(true)
                })

                it('combines evaluator-name and verdict filters with AND', () => {
                    setEvalLevelAndAttrs()
                    logic.actions.setEvalEvaluatorNamesFilter(['Accuracy'])
                    logic.actions.setEvalVerdictsFilter(['pass'])

                    const predicate = logic.values.evalFilterPredicate
                    expect(predicate('id-pass-a')).toBe(true)
                    expect(predicate('id-pass-b')).toBe(true)
                    expect(predicate('id-fail-a')).toBe(false) // Accuracy but fail
                    expect(predicate('id-fail-b')).toBe(false) // Relevance
                    expect(predicate('id-na-a')).toBe(false) // Relevance
                })

                it('rejects ids that are missing from attributes when filters are active', () => {
                    setEvalLevelAndAttrs()
                    logic.actions.setEvalEvaluatorNamesFilter(['Accuracy'])

                    expect(logic.values.evalFilterPredicate('unknown-id')).toBe(false)
                })
            })

            describe('filteredSortedClusters', () => {
                const buildTrace = (
                    id: string
                ): {
                    distance_to_centroid: number
                    rank: number
                    x: number
                    y: number
                    timestamp: string
                    trace_id: string
                    generation_id: string
                } => ({
                    distance_to_centroid: 0,
                    rank: 0,
                    x: 0,
                    y: 0,
                    timestamp: '2026-04-20T00:00:00Z',
                    trace_id: id,
                    generation_id: id,
                })
                const sampleClusters: Cluster[] = [
                    {
                        cluster_id: 0,
                        size: 3,
                        title: 'Accuracy cluster',
                        description: '',
                        traces: {
                            'id-pass-a': buildTrace('id-pass-a'),
                            'id-pass-b': buildTrace('id-pass-b'),
                            'id-fail-a': buildTrace('id-fail-a'),
                        },
                        centroid: [],
                        centroid_x: 0,
                        centroid_y: 0,
                    },
                    {
                        cluster_id: 1,
                        size: 2,
                        title: 'Relevance cluster',
                        description: '',
                        traces: {
                            'id-fail-b': buildTrace('id-fail-b'),
                            'id-na-a': buildTrace('id-na-a'),
                        },
                        centroid: [],
                        centroid_x: 0,
                        centroid_y: 0,
                    },
                ]

                const loadClustersAsCurrentRun = (level?: ClusteringLevel): void => {
                    // filteredSortedClusters reads off the currentRun; seed a run and hydrate the cache.
                    // We pass the run's level so the level-mismatch guard in `sortedClusters` (which
                    // exists to suppress stale cards during a level switch) treats the seed as live.
                    // Window bounds must be real strings — the summary/metrics loaders interpolate
                    // them into hogql templates, which reject undefined.
                    logic.actions.loadClusteringRunSuccess({
                        runId: 'test-run',
                        // Without window bounds the success listeners interpolate undefined
                        // into hogql templates and log load failures.
                        windowStart: '2026-04-13T00:00:00Z',
                        windowEnd: '2026-04-20T00:00:00Z',
                        clusters: sampleClusters,
                        level: level ?? logic.values.clusteringLevel,
                    } as ClusteringRun)
                }

                it('returns clusters unchanged when no filter is active', async () => {
                    setEvalLevelAndAttrs()
                    loadClustersAsCurrentRun()

                    const result = logic.values.filteredSortedClusters
                    expect(result).toHaveLength(2)
                    const byId = Object.fromEntries(result.map((c) => [c.cluster_id, c]))
                    expect(byId[0].size).toBe(3)
                    expect(byId[1].size).toBe(2)

                    // Let the run-triggered background loads settle before unmount.
                    await expectLogic(logic).toFinishAllListeners()
                })

                it('drops non-matching traces, rewrites size, and prunes clusters that empty out', async () => {
                    setEvalLevelAndAttrs()
                    loadClustersAsCurrentRun()
                    logic.actions.setEvalVerdictsFilter(['pass'])

                    // Cluster 0 keeps its two pass traces; cluster 1's items are all fail/n/a so it's pruned.
                    const result = logic.values.filteredSortedClusters
                    expect(result).toHaveLength(1)
                    expect(result[0].cluster_id).toBe(0)
                    expect(Object.keys(result[0].traces).sort()).toEqual(['id-pass-a', 'id-pass-b'])
                    expect(result[0].size).toBe(2)

                    // Let the run-triggered background loads settle before unmount.
                    await expectLogic(logic).toFinishAllListeners()
                })

                it('narrows clusters by propertyFilteredItemIds (cohort / property filter)', () => {
                    loadClustersAsCurrentRun()
                    // Property filter alone — the eval-level branch isn't relevant here.
                    logic.actions.loadPropertyFilteredItemIdsSuccess(new Set(['id-pass-a', 'id-fail-b']))

                    // Without an active filter declared, anyFiltersActive is false, so
                    // filteredSortedClusters short-circuits to the unfiltered list. Set
                    // a property filter to make the gate true.
                    logic.actions.setPropertyFilters([
                        {
                            type: 'person' as any,
                            key: 'email',
                            value: '@example.com',
                            operator: 'icontains' as any,
                        } as any,
                    ])

                    const result = logic.values.filteredSortedClusters
                    expect(result).toHaveLength(2)
                    const byId = Object.fromEntries(result.map((c) => [c.cluster_id, c]))
                    // Cluster 0 keeps only id-pass-a; size becomes 1.
                    expect(Object.keys(byId[0].traces).sort()).toEqual(['id-pass-a'])
                    expect(byId[0].size).toBe(1)
                    // Cluster 1 keeps only id-fail-b; size becomes 1.
                    expect(Object.keys(byId[1].traces).sort()).toEqual(['id-fail-b'])
                    expect(byId[1].size).toBe(1)
                })

                it('combines property and eval filters (intersection)', async () => {
                    setEvalLevelAndAttrs()
                    loadClustersAsCurrentRun()
                    // Property filter narrows to {id-pass-a, id-pass-b, id-fail-b}, eval verdict
                    // narrows to {id-pass-a, id-pass-b}; the intersection should be {id-pass-a,
                    // id-pass-b}, so cluster 1 (only id-fail-b survives the property filter,
                    // but verdict 'pass' rules it out) drops entirely.
                    logic.actions.loadPropertyFilteredItemIdsSuccess(new Set(['id-pass-a', 'id-pass-b', 'id-fail-b']))
                    logic.actions.setEvalVerdictsFilter(['pass'])

                    const result = logic.values.filteredSortedClusters
                    expect(result).toHaveLength(1)
                    expect(result[0].cluster_id).toBe(0)
                    expect(Object.keys(result[0].traces).sort()).toEqual(['id-pass-a', 'id-pass-b'])

                    // Let the run-triggered background loads settle before unmount.
                    await expectLogic(logic).toFinishAllListeners()
                })

                it('treats null propertyFilteredItemIds as "no property filter applied"', () => {
                    loadClustersAsCurrentRun()
                    // Property filter set but loader returned null — e.g. cluster too large
                    // for the row cap. We must show every cluster rather than empty out.
                    logic.actions.setPropertyFilters([
                        {
                            type: 'person' as any,
                            key: 'email',
                            value: '@example.com',
                            operator: 'icontains' as any,
                        } as any,
                    ])
                    logic.actions.loadPropertyFilteredItemIdsSuccess(null)

                    const result = logic.values.filteredSortedClusters
                    expect(result).toHaveLength(2)
                })
            })

            describe('propertyFiltersActive / anyFiltersActive', () => {
                it('propertyFiltersActive flips with property filters and the test-accounts toggle', () => {
                    expect(logic.values.propertyFiltersActive).toBe(false)

                    logic.actions.setShouldFilterTestAccounts(true)
                    expect(logic.values.propertyFiltersActive).toBe(true)

                    logic.actions.setShouldFilterTestAccounts(false)
                    logic.actions.setPropertyFilters([
                        { type: 'cohort' as any, key: 'id', value: 7, operator: 'in' as any } as any,
                    ])
                    expect(logic.values.propertyFiltersActive).toBe(true)
                })

                it('anyFiltersActive is true when either filter family is active', () => {
                    expect(logic.values.anyFiltersActive).toBe(false)

                    logic.actions.setShouldFilterTestAccounts(true)
                    expect(logic.values.anyFiltersActive).toBe(true)
                })
            })
        })
    })
})
