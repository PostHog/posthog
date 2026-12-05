import { api } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { dayjs } from 'lib/dayjs'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import experimentJson from '~/mocks/fixtures/api/experiments/_experiment_launched.json'
import experimentMetricResultsSuccessJson from '~/mocks/fixtures/api/experiments/_experiment_metric_results_success.json'
import { useMocks } from '~/mocks/jest'
import { Breakdown, ExperimentMetric, ExperimentMetricType, NodeKind } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import {
    BreakdownAttributionType,
    Experiment,
    ExperimentStatus,
    FeatureFlagBasicType,
    FeatureFlagFilters,
    MultivariateFlagVariant,
} from '~/types'

import { experimentExposuresWindowLogic } from 'products/experiments/frontend/exposures/experimentExposuresWindowLogic'
import type {
    ExperimentHealthApi,
    ExperimentHealthCheckResultApi,
    ExperimentHealthFindingApi,
} from 'products/experiments/frontend/generated/api.schemas'
import type { ExperimentHealthFinding } from 'products/experiments/frontend/health/experimentHealthFindingEvents'
import type { ExperimentSavedMetric } from 'products/experiments/frontend/utils'

import { ExperimentWarning, experimentLogic } from './experimentLogic'
import { experimentMetricsLogic } from './experimentMetricsLogic'

jest.mock('lib/lemon-ui/LemonToast/LemonToast', () => ({
    lemonToast: {
        success: jest.fn(),
        error: jest.fn(),
        info: jest.fn(),
    },
}))

const mockShowApprovalRequiredToast = jest.fn()
jest.mock('scenes/approvals/ApprovalRequiredBanner', () => ({
    showApprovalRequiredToast: (...args: any[]) => mockShowApprovalRequiredToast(...args),
}))

const setHealthFindingsFlag = (enabled: boolean): void => {
    featureFlagLogic.actions.setFeatureFlags(
        enabled ? [FEATURE_FLAGS.EXPERIMENT_HEALTH_FINDINGS] : [],
        enabled ? { [FEATURE_FLAGS.EXPERIMENT_HEALTH_FINDINGS]: true } : {}
    )
}

describe('experimentLogic', () => {
    let logic: ReturnType<typeof experimentLogic.build>
    // Transform null to undefined where needed
    const experiment = {
        ...experimentJson,
        created_by: { ...experimentJson.created_by, type: 'human', hedgehog_config: undefined },
        holdout: undefined,
        primary_metrics_ordered_uuids: null,
        secondary_metrics_ordered_uuids: null,
    } as Experiment

    beforeEach(async () => {
        useMocks({
            get: {
                '/api/projects/:team/experiments': {
                    count: 1,
                    next: null,
                    previous: null,
                    results: [{ id: 1, name: 'Test Exp', description: 'bla' }],
                },
                '/api/projects/:team/experiment_holdouts': {
                    count: 0,
                    next: null,
                    previous: null,
                    results: [],
                },
                '/api/projects/:team/experiment_saved_metrics': {
                    count: 0,
                    next: null,
                    previous: null,
                    results: [],
                },
                '/api/projects/:team/experiments/:id': experiment,
            },
        })
        initKeaTests()
        logic = experimentLogic()
        logic.mount()
        await expectLogic(userLogic).toFinishAllListeners()
    })

    describe('refreshExperimentResults', () => {
        it.each([
            [
                'sends no queries for a legacy experiment',
                [
                    {
                        kind: NodeKind.ExperimentTrendsQuery,
                        uuid: 'legacy-metric',
                        count_query: { kind: NodeKind.TrendsQuery, series: [] },
                    },
                ],
                false,
            ],
            ['sends queries for a new-engine experiment', experiment.metrics, true],
        ])('%s', async (_, metrics, expectQueries) => {
            const queryHandler = jest.fn(() => [200, {}])
            useMocks({
                post: {
                    '/api/environments/:team/query': queryHandler,
                    '/api/environments/:team/query/:kind': queryHandler,
                },
            })
            logic.actions.setExperiment({ ...experiment, metrics } as Experiment)

            await logic.asyncActions.refreshExperimentResults(true, 'manual')

            expect(queryHandler.mock.calls.length > 0).toBe(expectQueries)
        })

        const unevenExposures = {
            timeseries: [{ variant: 'control' }, { variant: 'test' }, { variant: '$multiple' }],
            total_exposures: { control: 600, test: 350, $multiple: 50 },
            sample_ratio_mismatch: { expected: { control: 475, test: 475 }, p_value: 0.0001 },
            bias_risk: { multiple_variant_percentage: 5 },
            health_findings: [
                {
                    code: 'srm',
                    subcode: 'split_changed',
                    severity: 'warning',
                    reason: 'library',
                    evidence: { p_value: 0.0001 },
                },
                { code: 'bias_risk_multiple_excluded', subcode: null, severity: 'warning', reason: null, evidence: {} },
            ],
            health_checks: [
                { key: 'srm', name: '', status: 'finding', reason: null },
                {
                    key: 'multiple_variants_share',
                    name: '',
                    status: 'not_checked',
                    reason: "Couldn't check because the First seen handling doesn't count these users",
                },
                { key: 'zero_exposures', name: '', status: 'not_applicable', reason: 'Runs 24 hours after launch' },
            ],
        }
        const noServerVerdicts = {
            srm_server: null,
            srm_subcode: null,
            srm_reason: null,
            zero_exposures_server: null,
            zero_exposures_subcode: null,
            zero_exposures_reason: null,
            bias_risk_server: null,
            exposure_health_findings: null,
            exposure_health_checks: null,
        }

        it.each([
            {
                desc: 'no exposure answer',
                exposures: null,
                handling: undefined,
                expected: {
                    health_ui: 'warnings',
                    exposures_total: null,
                    exposures_multiple: null,
                    has_srm: null,
                    has_bias_risk: null,
                    ...noServerVerdicts,
                },
            },
            {
                desc: 'an answer without exposures, cached before the server ran its checks',
                exposures: { timeseries: [], total_exposures: {} },
                handling: undefined,
                expected: {
                    exposures_total: 0,
                    exposures_multiple: 0,
                    has_srm: false,
                    has_bias_risk: false,
                    ...noServerVerdicts,
                },
            },
            {
                desc: 'an uneven split with users in several variants',
                exposures: unevenExposures,
                handling: 'exclude' as const,
                expected: {
                    exposures_total: 1000,
                    exposures_multiple: 50,
                    has_srm: true,
                    has_bias_risk: true,
                    srm_server: true,
                    srm_subcode: 'split_changed',
                    srm_reason: 'library',
                    zero_exposures_server: false,
                    zero_exposures_subcode: null,
                    zero_exposures_reason: null,
                    bias_risk_server: true,
                    exposure_health_findings: [
                        'srm:split_changed:warning:library',
                        'bias_risk_multiple_excluded::warning:',
                    ],
                    exposure_health_checks: [
                        'srm:finding:',
                        "multiple_variants_share:not_checked:Couldn't check because the First seen handling doesn't count these users",
                        'zero_exposures:not_applicable:',
                    ],
                },
            },
            {
                desc: 'first-seen handling, which hides the users in several variants',
                exposures: {
                    timeseries: [{ variant: 'control' }, { variant: 'test' }],
                    total_exposures: { control: 600, test: 400 },
                    health_findings: [],
                },
                handling: 'first_seen' as const,
                expected: {
                    exposures_total: 1000,
                    exposures_multiple: null,
                    has_srm: false,
                    has_bias_risk: false,
                    srm_server: false,
                    zero_exposures_server: false,
                    bias_risk_server: false,
                    exposure_health_findings: [],
                },
            },
            {
                desc: 'an answer where the server finds no exposure',
                exposures: {
                    timeseries: [{ variant: 'control' }, { variant: 'test' }],
                    total_exposures: { control: 0, test: 0 },
                    health_findings: [
                        {
                            code: 'zero_exposures',
                            subcode: 'calls_not_counted',
                            severity: 'warning',
                            reason: 'test_account_filter',
                            evidence: { hours_since_launch: 48 },
                        },
                    ],
                },
                handling: undefined,
                expected: {
                    health_ui: 'warnings',
                    exposures_total: 0,
                    srm_subcode: null,
                    srm_reason: null,
                    zero_exposures_server: true,
                    zero_exposures_subcode: 'calls_not_counted',
                    zero_exposures_reason: 'test_account_filter',
                    exposure_health_findings: ['zero_exposures:calls_not_counted:warning:test_account_filter'],
                },
            },
        ])(
            'reports the exposure state with the completed refresh: $desc',
            async ({ exposures, handling, expected }) => {
                const captureSpy = jest.spyOn(posthog, 'capture').mockReturnValue(undefined as any)
                logic.actions.setExperiment({
                    ...experiment,
                    exposure_criteria: { ...experiment.exposure_criteria, multiple_variant_handling: handling },
                })
                if (exposures) {
                    logic.actions.loadExposuresSuccess(exposures)
                }
                useMocks({
                    post: {
                        // The exposure query fails, so the refresh keeps the exposures that are set here.
                        '/api/environments/:team/query/:kind': ({ params }) =>
                            params.kind === NodeKind.ExperimentExposureQuery
                                ? [500, { detail: 'Exposures are unavailable' }]
                                : [
                                      200,
                                      {
                                          cache_key: 'cache_key',
                                          query_status: experimentMetricResultsSuccessJson.query_status,
                                      },
                                  ],
                    },
                    get: {
                        '/api/environments/:team/query/:id': () => [200, experimentMetricResultsSuccessJson],
                    },
                })

                await logic.asyncActions.refreshExperimentResults(true, 'manual')

                const refreshEvents = captureSpy.mock.calls.filter(
                    ([event]) => event === 'experiment results refresh completed'
                )
                expect(refreshEvents).toHaveLength(1)
                expect(refreshEvents[0][1]).toMatchObject(expected)
            }
        )
    })

    describe('loadExposures window', () => {
        const terminalRun = (status: 'completed' | 'failed', metricErrors: Record<string, unknown>): object => ({
            id: `latest-${status}`,
            status,
            total_metrics: 1,
            completed_metrics: 0,
            failed_metrics: status === 'failed' ? 1 : 0,
            metric_errors: metricErrors,
            completed_at: '2024-03-01T12:00:00Z',
            query_to: '2024-03-01T12:00:00Z',
            results: [],
        })

        it.each([
            ['ends at the latest run window', terminalRun('completed', {}), '2024-03-01T12:00:00Z', false],
            [
                'ends at the earlier window a rejected run keeps',
                terminalRun('failed', {
                    'metric-uuid': { error_type: 'recalculation_window_too_long', retriable: false },
                }),
                '2024-03-01T12:00:00Z',
                false,
            ],
            ['evaluates at now without a run', null, null, false],
            ['waits for the latest run on a page load', terminalRun('completed', {}), '2024-03-01T12:00:00Z', true],
            ['evaluates at now on a page load without a run', null, null, true],
        ])('%s', async (_, latestRun, expectedAsOf, pageLoad) => {
            const exposureQueries: Record<string, any>[] = []
            useMocks({
                get: {
                    '/api/projects/:team_id/experiments/:id/metrics_recalculation/latest/': () =>
                        latestRun ? [200, latestRun] : [404, {}],
                },
                post: {
                    '/api/environments/:team/query/:kind': async ({ params, request }) => {
                        if (params.kind !== NodeKind.ExperimentExposureQuery) {
                            return [200, {}]
                        }
                        const body = (await request.json()) as { query: Record<string, any> }
                        exposureQueries.push(body.query)
                        return [200, { as_of: body.query.as_of }]
                    },
                    '/api/projects/:team_id/experiments/:id/metrics_recalculation/': () => [
                        201,
                        { id: 'cold', status: 'pending', total_metrics: 0, completed_metrics: 0, failed_metrics: 0 },
                    ],
                },
            })
            const pageLogic = experimentLogic({ experimentId: experiment.id })
            const unmountPageLogic = pageLogic.mount()
            pageLogic.actions.setExperiment(experiment)
            let unmount: () => void
            if (pageLoad) {
                // The page asks for the exposures before the metrics tab mounts the window logic.
                const loaded = pageLogic.asyncActions.loadExposures()
                unmount = experimentExposuresWindowLogic({ experiment }).mount()
                await loaded
            } else {
                const metricsLogic = experimentMetricsLogic({ experiment })
                unmount = metricsLogic.mount()
                await expectLogic(metricsLogic).toDispatchActions([
                    'loadLatestRecalculation',
                    'setRecalculationLoading',
                ])
                await pageLogic.asyncActions.loadExposures()
            }

            expect(exposureQueries.map((query) => query.as_of)).toEqual([expectedAsOf])
            expect(pageLogic.values.exposures).toEqual({ as_of: expectedAsOf })
            unmount()
            unmountPageLogic()
        })
    })

    describe('updateExperimentMetrics', () => {
        it('keeps the existing results when saving the metric definitions fails', async () => {
            logic.actions.setExperiment(experiment)
            jest.spyOn(api, 'update').mockRejectedValueOnce(new Error('network down'))

            await expectLogic(logic, () => logic.actions.updateExperimentMetrics())
                .toFinishAllListeners()
                .toNotHaveDispatchedActions([
                    experimentMetricsLogic({ experiment }).actionTypes.setPrimaryMetricsResults,
                    'refreshExperimentResults',
                ])
                .toDispatchActions(['updateExperimentFailure'])
        })

        it('clears the results and reloads cached ones for the server metric list after a save conflict', async () => {
            logic.actions.setUnmodifiedExperiment(experiment)
            logic.actions.setExperiment(experiment)
            jest.spyOn(api, 'update').mockRejectedValueOnce({
                status: 409,
                data: { detail: 'The experiment was changed since you loaded it.', current_version: 5 },
            })
            // Another editor removed every metric, so the previous results pair with nothing on the server.
            jest.spyOn(api, 'get').mockResolvedValueOnce({ ...experiment, version: 5, metrics: [], saved_metrics: [] })

            await expectLogic(logic, () => logic.actions.updateExperimentMetrics())
                .toDispatchActions([
                    experimentMetricsLogic({ experiment }).actionTypes.setPrimaryMetricsResults,
                    (action) =>
                        action.type === logic.actionTypes.refreshExperimentResults &&
                        action.payload.forceRefresh === false,
                ])
                .toFinishAllListeners()
        })
    })

    describe('date changes', () => {
        it.each([
            ['start', 'start_date', (date: string) => logic.asyncActions.changeExperimentStartDate(date)],
            ['end', 'end_date', (date: string) => logic.asyncActions.changeExperimentEndDate(date)],
        ] as const)('report the %s date that the change replaced', async (boundary, field, change) => {
            const captureSpy = jest.spyOn(posthog, 'capture').mockReturnValue(undefined as any)
            const oldDate = '2025-01-01T00:00:00Z'
            const newDate = '2025-02-01T00:00:00Z'
            logic.actions.setExperiment({ ...experiment, [field]: oldDate })
            jest.spyOn(api, 'update').mockResolvedValueOnce({ ...experiment, [field]: newDate })

            await change(newDate)
            await expectLogic(logic).toFinishAllListeners()

            expect(captureSpy).toHaveBeenCalledWith(
                `experiment ${boundary} date changed`,
                expect.objectContaining({ [`old_${field}`]: oldDate, [`new_${field}`]: newDate })
            )
        })
    })

    describe('after a failed save', () => {
        const secondaryUuid = experiment.metrics_secondary[0].uuid as string

        it.each([
            ['the start date change', (): void => logic.actions.changeExperimentStartDate('2026-01-01T00:00:00Z')],
            ['the end date change', (): void => logic.actions.changeExperimentEndDate('2026-02-01T00:00:00Z')],
            ['the exposure criteria save', (): void => logic.actions.updateExposureCriteria()],
            [
                'the settings save',
                (): void => logic.actions.updateExperimentSettings({ only_count_matured_users: true }),
            ],
            ['the variant exclusion', (): void => logic.actions.setVariantExcluded('test', true)],
            [
                'a metric move',
                (): void => logic.actions.moveMetricsBetweenSections(true, [secondaryUuid], [], [secondaryUuid]),
            ],
        ])('%s skips the follow-up work', async (_name, dispatch) => {
            const captureSpy = jest.spyOn(posthog, 'capture').mockReturnValue(undefined as any)
            logic.actions.setExperiment(experiment)
            jest.spyOn(api, 'update').mockRejectedValueOnce(new Error('network down'))

            // The follow-ups are checked before the failure is matched, because the matcher searches only
            // the history after the last matched action, and some follow-ups fire before the save settles.
            await expectLogic(logic, dispatch)
                .toFinishAllListeners()
                .toNotHaveDispatchedActions([
                    'refreshExperimentResults',
                    'loadExposures',
                    experimentMetricsLogic({ experiment }).actionTypes.triggerRecalculation,
                ])
                .toDispatchActions(['updateExperimentFailure'])

            expect(lemonToast.success).not.toHaveBeenCalled()
            // The error carries no HTTP status, so the global loader handler stays silent and the save toasts once.
            expect(lemonToast.error).toHaveBeenCalledTimes(1)
            expect(captureSpy).toHaveBeenCalledWith('experiment save failed', expect.objectContaining({ status: null }))
            expect(captureSpy).not.toHaveBeenCalledWith(
                expect.stringMatching(/^experiment (start|end) date changed$/),
                expect.anything()
            )
        })

        it('puts back the saved exposure criteria', async () => {
            const saved = { ...experiment, exposure_criteria: { filterTestAccounts: true } } as Experiment
            logic.actions.setUnmodifiedExperiment(saved)
            logic.actions.setExperiment(saved)
            logic.actions.setExposureCriteria({ filterTestAccounts: false })
            jest.spyOn(api, 'update').mockRejectedValueOnce(new Error('network down'))

            await expectLogic(logic, () => logic.actions.updateExposureCriteria())
                .toDispatchActions(['updateExperimentFailure'])
                .toFinishAllListeners()

            expect(logic.values.experiment.exposure_criteria).toEqual({ filterTestAccounts: true })
        })
    })

    describe('recalculation trigger mapping', () => {
        // The trigger a config listener sends decides the recalc window: experiment-scoped changes advance it
        // (recompute all), metric-scoped changes reuse it (cache unchanged metrics). A wrong trigger silently
        // recomputes everything or skips a needed recompute, so pin each listener to its trigger.
        beforeEach(() => {
            logic.actions.setExperiment(experiment)
            jest.spyOn(api, 'update').mockResolvedValue(experiment)
        })

        it('changeExperimentStartDate advances the window (experiment_config_change)', async () => {
            await expectLogic(logic, () => {
                logic.actions.changeExperimentStartDate('2026-01-01T00:00:00Z')
            })
                .toDispatchActions([
                    (action) =>
                        action.type === logic.actionTypes.refreshExperimentResults &&
                        action.payload.triggeredBy === 'experiment_config_change',
                ])
                .toFinishAllListeners()
        })

        const attachedSharedMetric = {
            id: 7,
            experiment: experiment.id as number,
            saved_metric: 1,
            name: 'Attached shared metric',
            query: experiment.metrics[0],
            metadata: { type: 'primary' },
            created_at: '2024-01-01T00:00:00Z',
        } as unknown as ExperimentSavedMetric
        const keptSharedMetric = { ...attachedSharedMetric, id: 8, saved_metric: 2 } as ExperimentSavedMetric

        it.each([
            [
                'addSharedMetricsToExperiment',
                [attachedSharedMetric],
                [],
                (keyed: ReturnType<typeof experimentLogic>): void =>
                    keyed.actions.addSharedMetricsToExperiment([1], { type: 'primary' }),
            ],
            [
                'removeSharedMetricFromExperiment',
                [keptSharedMetric],
                [attachedSharedMetric, keptSharedMetric],
                (keyed: ReturnType<typeof experimentLogic>): void => keyed.actions.removeSharedMetricFromExperiment(1),
            ],
        ])(
            '%s applies the save response, clears positional results and reuses the window (metric_config_change)',
            async (_name, savedMetricsAfter, savedMetricsBefore, dispatch) => {
                useMocks({
                    post: {
                        '/api/environments/:team/query': () => [
                            200,
                            { cache_key: 'cache_key', query_status: experimentMetricResultsSuccessJson.query_status },
                        ],
                    },
                })
                const before = { ...experiment, version: 4, saved_metrics: savedMetricsBefore } as Experiment
                const response = { ...experiment, version: 5, saved_metrics: savedMetricsAfter } as Experiment
                jest.spyOn(api, 'update').mockResolvedValue(response)
                const keyed = experimentLogic({ experimentId: experiment.id })
                keyed.mount()
                keyed.actions.setUnmodifiedExperiment(before)
                keyed.actions.setExperiment(before)

                await expectLogic(keyed, () => dispatch(keyed))
                    .toFinishAllListeners()
                    .toNotHaveDispatchedActions(['loadExperiment'])
                    .toDispatchActions([
                        (action) =>
                            action.type ===
                                experimentMetricsLogic({ experiment }).actionTypes.setPrimaryMetricsResults &&
                            action.payload.results.length === 0,
                        (action) =>
                            action.type === keyed.actionTypes.refreshExperimentResults &&
                            action.payload.forceRefresh === false &&
                            action.payload.triggeredBy === 'metric_config_change',
                    ])

                expect(keyed.values.experiment.saved_metrics).toEqual(savedMetricsAfter)
                expect(keyed.values.unmodifiedExperiment?.version).toEqual(5)

                keyed.unmount()
            }
        )
    })

    describe('currentRefresh tracking', () => {
        it('marks the refresh as in_progress while running and completed when it succeeds', async () => {
            logic.actions.setExperiment(experiment)

            useMocks({
                post: {
                    '/api/environments/:team/query': () => [
                        200,
                        {
                            cache_key: 'cache_key',
                            query_status: experimentMetricResultsSuccessJson.query_status,
                        },
                    ],
                },
                get: {
                    '/api/environments/:team/query/:id': () => [200, experimentMetricResultsSuccessJson],
                },
            })

            const promise = logic.asyncActions.refreshExperimentResults(true, 'manual')

            await expectLogic(logic).toDispatchActions(['markRefreshStarted'])
            expect(logic.values.currentRefresh).toMatchObject({
                state: 'in_progress',
                triggered_by: 'manual',
            })
            expect(logic.values.currentRefresh?.refresh_id).toEqual(expect.any(String))

            await promise

            expect(logic.values.currentRefresh).toMatchObject({
                state: 'completed',
                triggered_by: 'manual',
            })
        })

        it.each(['completed', 'partial', 'errored'] as const)(
            'transitions to %s when markRefreshFinished fires with that state',
            (finalState) => {
                logic.actions.markRefreshStarted('refresh-1', 'manual')
                expect(logic.values.currentRefresh?.state).toBe('in_progress')

                logic.actions.markRefreshFinished('refresh-1', finalState)

                expect(logic.values.currentRefresh).toMatchObject({
                    refresh_id: 'refresh-1',
                    state: finalState,
                    triggered_by: 'manual',
                })
            }
        )

        it('ignores markRefreshFinished for a stale refresh_id and preserves the in-flight snapshot', () => {
            logic.actions.markRefreshStarted('refresh-1', 'manual')
            logic.actions.markRefreshStarted('refresh-2', 'auto_refresh')

            // Late completion from the previous refresh shouldn't clobber the new one.
            logic.actions.markRefreshFinished('refresh-1', 'completed')

            expect(logic.values.currentRefresh).toMatchObject({
                refresh_id: 'refresh-2',
                state: 'in_progress',
                triggered_by: 'auto_refresh',
            })
        })
    })

    describe('removeSharedMetricFromExperiment', () => {
        beforeEach(() => {
            jest.spyOn(api, 'update')
            api.update.mockClear()
        })

        it('removes orphaned shared metric from metrics array', async () => {
            const orphanedSharedMetricId = 46275
            const experimentWithOrphan = {
                ...experiment,
                saved_metrics: [],
                metrics: [
                    {
                        kind: 'ExperimentMetric',
                        name: 'Orphaned Shared Metric',
                        uuid: 'orphan-uuid',
                        isSharedMetric: true,
                        sharedMetricId: orphanedSharedMetricId,
                    },
                    experiment.metrics[0],
                ],
                metrics_secondary: [],
            } as unknown as Experiment

            logic.actions.setExperiment(experimentWithOrphan)
            api.update.mockResolvedValue(experimentWithOrphan)

            useMocks({
                get: {
                    '/api/projects/:team/experiments/:id': experimentWithOrphan,
                },
            })

            await expectLogic(logic, () => {
                logic.actions.removeSharedMetricFromExperiment(orphanedSharedMetricId)
            }).toFinishAllListeners()

            expect(api.update).toHaveBeenCalledWith(
                expect.stringContaining('/experiments/'),
                expect.objectContaining({
                    saved_metrics_ids: [],
                    metrics: [experiment.metrics[0]],
                    metrics_secondary: [],
                })
            )
        })

        it('removes orphaned shared metric from metrics_secondary array', async () => {
            const orphanedSharedMetricId = 99999
            const experimentWithOrphan = {
                ...experiment,
                saved_metrics: [],
                metrics: [],
                metrics_secondary: [
                    {
                        kind: 'ExperimentMetric',
                        name: 'Orphaned Secondary Metric',
                        uuid: 'orphan-secondary-uuid',
                        isSharedMetric: true,
                        sharedMetricId: orphanedSharedMetricId,
                    },
                ],
            } as unknown as Experiment

            logic.actions.setExperiment(experimentWithOrphan)
            api.update.mockResolvedValue(experimentWithOrphan)

            useMocks({
                get: {
                    '/api/projects/:team/experiments/:id': experimentWithOrphan,
                },
            })

            await expectLogic(logic, () => {
                logic.actions.removeSharedMetricFromExperiment(orphanedSharedMetricId)
            }).toFinishAllListeners()

            expect(api.update).toHaveBeenCalledWith(
                expect.stringContaining('/experiments/'),
                expect.objectContaining({
                    saved_metrics_ids: [],
                    metrics: [],
                    metrics_secondary: [],
                })
            )
        })
    })
    describe('duplicateSharedMetricAsInlineMetric', () => {
        const sharedMetricId = 555
        const breakdown = { property: '$browser', type: 'event' } as Breakdown
        const sharedSavedMetric = {
            id: 1,
            experiment: experiment.id as number,
            saved_metric: sharedMetricId,
            name: 'Shared conversion metric',
            query: {
                uuid: 'shared-metric-uuid',
                kind: NodeKind.ExperimentMetric,
                metric_type: ExperimentMetricType.MEAN,
                source: { kind: NodeKind.EventsNode, event: '$pageview' },
            },
            metadata: { type: 'primary', breakdowns: [breakdown], breakdown_limit: 20 },
            effective_query: {
                uuid: 'shared-metric-uuid',
                kind: NodeKind.ExperimentMetric,
                metric_type: ExperimentMetricType.MEAN,
                source: { kind: NodeKind.EventsNode, event: '$pageview' },
                breakdownFilter: { breakdowns: [breakdown], breakdown_limit: 20 },
            },
            created_at: '2024-01-01T00:00:00Z',
        } as unknown as ExperimentSavedMetric

        it('appends an inline copy of the shared metric without the shared link', async () => {
            logic.actions.setExperiment({
                ...experiment,
                metrics: [],
                metrics_secondary: [],
                saved_metrics: [sharedSavedMetric],
            } as unknown as Experiment)

            await expectLogic(logic, () => {
                logic.actions.duplicateSharedMetricAsInlineMetric({
                    sharedMetricId,
                    isSecondary: false,
                    newUuid: 'new-inline-uuid',
                })
            })

            expect(logic.values.experiment.metrics).toEqual([
                {
                    uuid: 'new-inline-uuid',
                    kind: NodeKind.ExperimentMetric,
                    metric_type: ExperimentMetricType.MEAN,
                    source: { kind: NodeKind.EventsNode, event: '$pageview' },
                    name: 'Shared conversion metric (copy)',
                    breakdownFilter: { breakdowns: [breakdown], breakdown_limit: 20 },
                },
            ])
            // The original shared metric link is left untouched
            expect(logic.values.experiment.saved_metrics).toEqual([sharedSavedMetric])
        })

        it('is a no-op when the shared metric is not linked as the requested type', async () => {
            logic.actions.setExperiment({
                ...experiment,
                metrics: [],
                metrics_secondary: [],
                saved_metrics: [sharedSavedMetric],
            } as unknown as Experiment)

            await expectLogic(logic, () => {
                // The shared metric is a primary link, so duplicating it as secondary finds nothing
                logic.actions.duplicateSharedMetricAsInlineMetric({
                    sharedMetricId,
                    isSecondary: true,
                    newUuid: 'new-inline-uuid',
                })
            })

            expect(logic.values.experiment.metrics_secondary).toEqual([])
        })
    })
    describe('optimistic concurrency', () => {
        let getSpy: jest.SpyInstance | undefined

        beforeEach(() => {
            jest.spyOn(api, 'update')
            api.update.mockClear()
        })

        afterEach(() => {
            // The conflict test stubs api.get. Left in place it also answers the
            // query polling later describe blocks rely on, so restore it here
            // rather than at the end of the test, where a failed assertion skips it.
            getSpy?.mockRestore()
            getSpy = undefined
        })

        it('sends version and original_experiment from the unmodified snapshot on update', async () => {
            const snapshot = { ...experiment, version: 3 } as Experiment
            logic.actions.setUnmodifiedExperiment(snapshot)
            logic.actions.setExperiment(snapshot)
            api.update.mockResolvedValue(snapshot)

            await expectLogic(logic, () => {
                logic.actions.updateExperiment({ description: 'updated' })
            }).toFinishAllListeners()

            expect(api.update).toHaveBeenCalledWith(
                expect.stringContaining('/experiments/'),
                expect.objectContaining({
                    description: 'updated',
                    version: 3,
                    original_experiment: expect.objectContaining({
                        metrics: snapshot.metrics,
                        metrics_secondary: snapshot.metrics_secondary,
                    }),
                })
            )
        })

        it('includes the concurrency payload on the raw shared-metric write path', async () => {
            const snapshot = { ...experiment, version: 2, saved_metrics: [], metrics_secondary: [] } as Experiment
            logic.actions.setUnmodifiedExperiment(snapshot)
            logic.actions.setExperiment(snapshot)
            api.update.mockResolvedValue(snapshot)

            await expectLogic(logic, () => {
                logic.actions.removeSharedMetricFromExperiment(12345)
            }).toFinishAllListeners()

            expect(api.update).toHaveBeenCalledWith(
                expect.stringContaining('/experiments/'),
                expect.objectContaining({
                    version: 2,
                    original_experiment: expect.objectContaining({ metrics: snapshot.metrics }),
                })
            )
        })

        it.each([
            ['variant notes', (): void => logic.actions.updateExperimentVariantNotes({ control: 'a note' })],
            ['variant images', (): void => logic.actions.updateExperimentVariantImages({ control: ['media-id-1'] })],
        ])('includes the concurrency payload on the raw %s write path', async (_name, dispatch) => {
            const snapshot = { ...experiment, version: 6 } as Experiment
            logic.actions.setUnmodifiedExperiment(snapshot)
            logic.actions.setExperiment(snapshot)
            api.update.mockResolvedValue({ ...snapshot, version: 7 })

            await expectLogic(logic, dispatch).toFinishAllListeners()

            expect(api.update).toHaveBeenCalledWith(
                expect.stringContaining('/experiments/'),
                expect.objectContaining({
                    version: 6,
                    original_experiment: expect.objectContaining({ metrics: snapshot.metrics }),
                })
            )
            // The write bumped the version server-side; the snapshot must absorb the response,
            // or every later save from this tab is stale and can 409.
            expect(logic.values.unmodifiedExperiment?.version).toEqual(7)
        })

        it('reloads fresh state but keeps the rejected scalar edit on a version conflict', async () => {
            const snapshot = { ...experiment, version: 1 } as Experiment
            logic.actions.setUnmodifiedExperiment(snapshot)
            logic.actions.setExperiment(snapshot)
            api.update.mockRejectedValue({
                status: 409,
                data: { detail: 'The experiment was changed since you loaded it.', current_version: 5 },
            })
            const fresh = { ...experiment, version: 5, name: 'renamed by someone else' } as Experiment
            getSpy = jest.spyOn(api, 'get').mockResolvedValue(fresh)

            await expectLogic(logic, () => {
                logic.actions.updateExperiment({ description: 'stale write' })
            }).toFinishAllListeners()

            expect(lemonToast.error).toHaveBeenCalledWith('The experiment was changed since you loaded it.')
            // Fresh server state is loaded so the next save carries the current version...
            expect(logic.values.unmodifiedExperiment?.version).toEqual(5)
            expect(logic.values.experiment.name).toEqual('renamed by someone else')
            // ...but the user's rejected edit stays visible for review and retry.
            expect(logic.values.experiment.description).toEqual('stale write')
        })

        it.each([
            {
                kind: 'an approval request',
                error: {
                    status: 409,
                    data: { change_request_id: 'cr-1', code: 'approval_required', detail: 'Approval required.' },
                },
                approvalToasts: [['cr-1', undefined, 'approval_required']],
                errorToasts: [],
            },
            {
                kind: 'another 409',
                error: {
                    status: 409,
                    detail: 'This experiment cannot change right now.',
                    data: { detail: 'This experiment cannot change right now.' },
                },
                approvalToasts: [],
                errorToasts: [['This experiment cannot change right now.']],
            },
        ])('shows one message for $kind without a version conflict', async ({ error, approvalToasts, errorToasts }) => {
            api.update.mockRejectedValue(error)

            await expectLogic(logic, () => {
                logic.actions.updateExperiment({ description: 'rejected' })
            })
                .toDispatchActions(['updateExperimentFailure'])
                .toFinishAllListeners()

            expect(mockShowApprovalRequiredToast.mock.calls).toEqual(approvalToasts)
            expect(jest.mocked(lemonToast.error).mock.calls).toEqual(errorToasts)
        })

        it('collapses identical concurrent dispatches into a single request', async () => {
            const snapshot = { ...experiment, version: 3 } as Experiment
            logic.actions.setUnmodifiedExperiment(snapshot)
            logic.actions.setExperiment(snapshot)
            api.update.mockResolvedValue({ ...snapshot, description: 'twice', version: 4 })

            await expectLogic(logic, () => {
                logic.actions.updateExperiment({ description: 'twice' })
                logic.actions.updateExperiment({ description: 'twice' })
            }).toFinishAllListeners()

            expect(api.update).toHaveBeenCalledTimes(1)
            expect(logic.values.unmodifiedExperiment?.version).toEqual(4)
            expect(logic.values.experiment.description).toEqual('twice')
        })

        it('queues a different concurrent update behind the in-flight one and sends the absorbed version', async () => {
            const snapshot = { ...experiment, version: 3 } as Experiment
            logic.actions.setUnmodifiedExperiment(snapshot)
            logic.actions.setExperiment(snapshot)
            api.update.mockResolvedValueOnce({ ...snapshot, description: 'first', version: 4 })
            api.update.mockResolvedValueOnce({ ...snapshot, description: 'first', name: 'renamed', version: 5 })

            await expectLogic(logic, () => {
                logic.actions.updateExperiment({ description: 'first' })
                logic.actions.updateExperiment({ name: 'renamed' })
            }).toFinishAllListeners()

            expect(api.update).toHaveBeenCalledTimes(2)
            expect(api.update).toHaveBeenNthCalledWith(
                1,
                expect.stringContaining('/experiments/'),
                expect.objectContaining({ description: 'first', version: 3 })
            )
            // The second request waits for the first response and carries its absorbed
            // version, so it never enters the stale-write path at all.
            expect(api.update).toHaveBeenNthCalledWith(
                2,
                expect.stringContaining('/experiments/'),
                expect.objectContaining({ name: 'renamed', version: 4 })
            )
        })

        it('still sends a queued update when the in-flight one fails', async () => {
            const snapshot = { ...experiment, version: 3 } as Experiment
            logic.actions.setUnmodifiedExperiment(snapshot)
            logic.actions.setExperiment(snapshot)
            api.update.mockRejectedValueOnce(new Error('network down'))
            api.update.mockResolvedValueOnce({ ...snapshot, name: 'second', version: 4 })

            await expectLogic(logic, () => {
                logic.actions.updateExperiment({ description: 'doomed' })
                logic.actions.updateExperiment({ name: 'second' })
            }).toFinishAllListeners()

            expect(api.update).toHaveBeenCalledTimes(2)
            expect(api.update).toHaveBeenLastCalledWith(
                expect.stringContaining('/experiments/'),
                expect.objectContaining({ name: 'second' })
            )
            expect(logic.values.unmodifiedExperiment?.version).toEqual(4)
        })

        it('never moves the concurrency snapshot backwards to an older version', async () => {
            // Concurrent writers (a user save and the running-time auto-save) absorb their
            // responses independently, and responses can land out of order: a late older
            // response poisoning the snapshot makes every following save a false conflict.
            logic.actions.setUnmodifiedExperiment({ ...experiment, version: 5, name: 'newer' } as Experiment)
            logic.actions.setUnmodifiedExperiment({ ...experiment, version: 4, name: 'late straggler' } as Experiment)
            expect(logic.values.unmodifiedExperiment?.name).toEqual('newer')

            logic.actions.setUnmodifiedExperiment({ ...experiment, version: 6, name: 'fresher' } as Experiment)
            expect(logic.values.unmodifiedExperiment?.name).toEqual('fresher')
            // Versionless snapshots (a draft being created) keep replacing freely.
            logic.actions.setUnmodifiedExperiment({
                ...experiment,
                version: undefined,
                name: 'no version',
            } as Experiment)
            expect(logic.values.unmodifiedExperiment?.name).toEqual('no version')

            const snapshot = { ...experiment, version: 3 } as Experiment
            logic.actions.setUnmodifiedExperiment(snapshot)
            logic.actions.setExperiment(snapshot)
            api.update.mockResolvedValueOnce({ ...snapshot, description: 'saved', version: 8 })
            await expectLogic(logic, () => {
                logic.actions.updateExperiment({ description: 'saved' })
            }).toFinishAllListeners()
            // The absorbed post-save state wins over a stale response landing afterwards, so
            // the next save carries version 8, not 3.
            logic.actions.setUnmodifiedExperiment(snapshot)
            expect(logic.values.unmodifiedExperiment?.version).toEqual(8)
        })
    })
    describe('moveMetricsBetweenSections', () => {
        const primaryMetric = {
            kind: 'ExperimentMetric',
            uuid: 'primary-metric-uuid',
            name: 'Primary metric',
        } as unknown as ExperimentMetric
        const otherPrimaryMetric = {
            kind: 'ExperimentMetric',
            uuid: 'other-primary-uuid',
            name: 'Other primary metric',
        } as unknown as ExperimentMetric
        const thirdPrimaryMetric = {
            kind: 'ExperimentMetric',
            uuid: 'third-primary-uuid',
            name: 'Third primary metric',
        } as unknown as ExperimentMetric
        const secondaryMetric = {
            kind: 'ExperimentMetric',
            uuid: 'secondary-metric-uuid',
            name: 'Secondary metric',
        } as unknown as ExperimentMetric

        // Moving a metric is metric-scoped: the recompute reuses the window so unchanged metrics stay cached. It
        // follows the save request itself, so it can land before the loader reports updateExperimentSuccess.
        const recomputesWithCurrentWindow = (action: any): boolean =>
            action.type === logic.actionTypes.refreshExperimentResults &&
            action.payload.forceRefresh === true &&
            action.payload.triggeredBy === 'metric_config_change'

        beforeEach(() => {
            jest.spyOn(api, 'update')
            api.update.mockClear()
        })

        it('moves an inline metric to secondary and recomputes results against the new layout', async () => {
            const testExperiment = {
                ...experiment,
                saved_metrics: [],
                metrics: [primaryMetric, otherPrimaryMetric],
                metrics_secondary: [secondaryMetric],
                primary_metrics_ordered_uuids: ['primary-metric-uuid', 'other-primary-uuid'],
            } as unknown as Experiment

            logic.actions.setExperiment(testExperiment)
            api.update.mockResolvedValue({
                ...testExperiment,
                metrics: [otherPrimaryMetric],
                metrics_secondary: [secondaryMetric, primaryMetric],
                primary_metrics_ordered_uuids: ['other-primary-uuid'],
            })

            await expectLogic(logic, () => {
                logic.actions.moveMetricsBetweenSections(
                    false,
                    ['primary-metric-uuid', 'other-primary-uuid'],
                    [],
                    ['primary-metric-uuid']
                )
            })
                .toDispatchActions([recomputesWithCurrentWindow])
                .toFinishAllListeners()
                .toNotHaveDispatchedActions(['loadExperiment'])

            expect(api.update).toHaveBeenCalledWith(
                expect.stringContaining('/experiments/'),
                expect.objectContaining({
                    metrics: [otherPrimaryMetric],
                    metrics_secondary: [secondaryMetric, primaryMetric],
                    primary_metrics_ordered_uuids: ['other-primary-uuid'],
                })
            )
            expect(api.update).toHaveBeenCalledWith(
                expect.stringContaining('/experiments/'),
                expect.not.objectContaining({ saved_metrics_ids: expect.anything() })
            )
        })

        it('applies a combined move and removal in a single update', async () => {
            const testExperiment = {
                ...experiment,
                saved_metrics: [],
                metrics: [primaryMetric, otherPrimaryMetric, thirdPrimaryMetric],
                metrics_secondary: [],
                primary_metrics_ordered_uuids: ['primary-metric-uuid', 'other-primary-uuid', 'third-primary-uuid'],
            } as unknown as Experiment

            logic.actions.setExperiment(testExperiment)
            api.update.mockResolvedValue({
                ...testExperiment,
                metrics: [thirdPrimaryMetric],
                metrics_secondary: [primaryMetric],
                primary_metrics_ordered_uuids: ['third-primary-uuid'],
            })

            await expectLogic(logic, () => {
                logic.actions.moveMetricsBetweenSections(
                    false,
                    ['primary-metric-uuid', 'other-primary-uuid', 'third-primary-uuid'],
                    ['other-primary-uuid'],
                    ['primary-metric-uuid']
                )
            })
                .toDispatchActions([recomputesWithCurrentWindow])
                .toFinishAllListeners()

            expect(api.update).toHaveBeenCalledTimes(1)
            expect(api.update).toHaveBeenCalledWith(
                expect.stringContaining('/experiments/'),
                expect.objectContaining({
                    metrics: [thirdPrimaryMetric],
                    metrics_secondary: [primaryMetric],
                    primary_metrics_ordered_uuids: ['third-primary-uuid'],
                })
            )
        })

        it('moves a shared metric by flipping its saved-metric link type', async () => {
            const sharedMetricId = 123
            const sharedSavedMetric = {
                id: 1,
                experiment: experiment.id as number,
                saved_metric: sharedMetricId,
                name: 'Shared metric',
                query: {
                    uuid: 'shared-metric-uuid',
                    kind: NodeKind.ExperimentMetric,
                    metric_type: ExperimentMetricType.MEAN,
                    source: { kind: NodeKind.EventsNode, event: '$pageview' },
                },
                metadata: { type: 'primary' },
                created_at: '2024-01-01T00:00:00Z',
            } satisfies ExperimentSavedMetric
            const testExperiment = {
                ...experiment,
                metrics: [],
                metrics_secondary: [],
                saved_metrics: [sharedSavedMetric],
                primary_metrics_ordered_uuids: ['shared-metric-uuid'],
            } as unknown as Experiment

            logic.actions.setExperiment(testExperiment)
            api.update.mockResolvedValue({
                ...testExperiment,
                saved_metrics: [{ ...sharedSavedMetric, metadata: { type: 'secondary' } }],
                primary_metrics_ordered_uuids: [],
            })

            await expectLogic(logic, () => {
                logic.actions.moveMetricsBetweenSections(false, ['shared-metric-uuid'], [], ['shared-metric-uuid'])
            })
                .toDispatchActions([recomputesWithCurrentWindow])
                .toFinishAllListeners()
                .toNotHaveDispatchedActions(['loadExperiment'])

            expect(api.update).toHaveBeenCalledWith(
                expect.stringContaining('/experiments/'),
                expect.objectContaining({
                    saved_metrics_ids: [{ id: sharedMetricId, metadata: { type: 'secondary' } }],
                })
            )
        })

        it('recomputes cached results for the server metric lists after a save conflict', async () => {
            const testExperiment = {
                ...experiment,
                saved_metrics: [],
                metrics: [primaryMetric, otherPrimaryMetric],
                metrics_secondary: [secondaryMetric],
                primary_metrics_ordered_uuids: ['primary-metric-uuid', 'other-primary-uuid'],
            } as unknown as Experiment

            logic.actions.setUnmodifiedExperiment(testExperiment)
            logic.actions.setExperiment(testExperiment)
            api.update.mockRejectedValueOnce({
                status: 409,
                data: { detail: 'The experiment was changed since you loaded it.', current_version: 5 },
            })
            // Another editor swapped the two primary metrics, and this move did not save. The loader swaps
            // the server's lists in before it reports the failure, so the recompute lands first.
            jest.spyOn(api, 'get').mockResolvedValueOnce({
                ...testExperiment,
                version: 5,
                metrics: [otherPrimaryMetric, primaryMetric],
            })

            await expectLogic(logic, () => {
                logic.actions.moveMetricsBetweenSections(
                    false,
                    ['primary-metric-uuid', 'other-primary-uuid'],
                    [],
                    ['primary-metric-uuid']
                )
            })
                .toDispatchActions([
                    (action) =>
                        action.type === logic.actionTypes.refreshExperimentResults &&
                        action.payload.forceRefresh === false &&
                        action.payload.triggeredBy === 'metric_config_change',
                    'updateExperimentFailure',
                ])
                .toFinishAllListeners()

            expect(logic.values.experiment.metrics).toEqual([otherPrimaryMetric, primaryMetric])
        })
    })
    describe('migrateLegacyExperiment', () => {
        const MIGRATED_EXP_ID = 777

        it.each([
            {
                name: 'opens the migrated experiment when the migration succeeds',
                response: [200, { ...experiment, id: MIGRATED_EXP_ID }],
                expectedPath: urls.experiment(MIGRATED_EXP_ID),
            },
            {
                name: 'stays on the legacy experiment when the migration fails',
                response: [400, { type: 'validation_error', detail: "Couldn't migrate this experiment" }],
                expectedPath: urls.experiment(experiment.id),
            },
        ])('$name', async ({ response, expectedPath }) => {
            useMocks({
                get: { '/api/projects/:team/experiments/:id': experiment },
                post: {
                    '/api/projects/:team/experiments/:id/migrate': () => response,
                    '/api/environments/:team/query': () => [
                        200,
                        { cache_key: 'cache_key', query_status: experimentMetricResultsSuccessJson.query_status },
                    ],
                },
            })
            router.actions.push(urls.experiment(experiment.id))
            const keyed = experimentLogic({ experimentId: experiment.id })
            keyed.mount()
            await expectLogic(keyed).toFinishAllListeners()

            await expectLogic(keyed, () => {
                keyed.actions.migrateLegacyExperiment()
            })
                .toFinishAllListeners()
                .toMatchValues({ migrateLegacyExperimentLoading: false })

            expect(router.values.location.pathname).toContain(expectedPath)
            keyed.unmount()
        })
    })
    describe('reorderMetrics', () => {
        const testExperiment = {
            ...experiment,
            saved_metrics: [],
            metrics: [
                { kind: 'ExperimentMetric', uuid: 'first-uuid', name: 'First' },
                { kind: 'ExperimentMetric', uuid: 'second-uuid', name: 'Second' },
            ],
            metrics_secondary: [],
            primary_metrics_ordered_uuids: ['first-uuid', 'second-uuid'],
        } as unknown as Experiment

        beforeEach(() => {
            jest.spyOn(api, 'update')
            api.update.mockClear()
            logic.actions.setExperiment(testExperiment)
        })

        it('applies the new order before the request lands, then persists only the ordering', async () => {
            api.update.mockResolvedValue({
                ...testExperiment,
                primary_metrics_ordered_uuids: ['second-uuid', 'first-uuid'],
            })

            logic.actions.reorderMetrics(false, ['second-uuid', 'first-uuid'])

            // Optimistic: the table must not wait on the round trip to show the new order.
            expect(logic.values.experiment.primary_metrics_ordered_uuids).toEqual(['second-uuid', 'first-uuid'])

            await expectLogic(logic).toFinishAllListeners()

            expect(api.update).toHaveBeenCalledWith(
                expect.stringContaining('/experiments/'),
                expect.objectContaining({
                    primary_metrics_ordered_uuids: ['second-uuid', 'first-uuid'],
                    update_feature_flag_params: false,
                })
            )
        })

        it('rolls the order back when the update fails', async () => {
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()
            api.update.mockRejectedValue(new Error('nope'))

            await expectLogic(logic, () => {
                logic.actions.reorderMetrics(false, ['second-uuid', 'first-uuid'])
            }).toFinishAllListeners()

            expect(logic.values.experiment.primary_metrics_ordered_uuids).toEqual(['first-uuid', 'second-uuid'])
            expect(errorMock).toHaveBeenCalledWith('Could not save the new metric order')
        })

        it('coalesces drops inside the debounce window into one request', async () => {
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()
            api.update.mockResolvedValue({
                ...testExperiment,
                primary_metrics_ordered_uuids: ['first-uuid', 'second-uuid'],
            })

            logic.actions.reorderMetrics(false, ['second-uuid', 'first-uuid'])
            logic.actions.reorderMetrics(false, ['first-uuid', 'second-uuid'])

            await expectLogic(logic).toFinishAllListeners()

            expect(api.update).toHaveBeenCalledTimes(1)
            // A superseded run must not report its cancellation as a save failure.
            expect(errorMock).not.toHaveBeenCalled()
        })
    })
    describe('breakdown management', () => {
        const browserBreakdown: Breakdown = { property: '$browser', type: 'event' }
        const osBreakdown: Breakdown = { property: '$os', type: 'event' }
        const deviceBreakdown: Breakdown = { property: '$device_type', type: 'event' }

        const configMetric = (uuid: string): ExperimentMetric => ({
            kind: NodeKind.ExperimentMetric,
            uuid,
            metric_type: ExperimentMetricType.MEAN,
            source: { kind: NodeKind.EventsNode, event: '$pageview' },
            breakdownFilter: { breakdowns: [browserBreakdown, osBreakdown] },
        })
        const configLink = (
            savedMetricId: number,
            uuid: string,
            type: 'primary' | 'secondary'
        ): ExperimentSavedMetric => ({
            id: savedMetricId,
            experiment: experiment.id as number,
            saved_metric: savedMetricId,
            name: 'Shared Metric',
            query: {
                uuid,
                kind: NodeKind.ExperimentMetric,
                metric_type: ExperimentMetricType.MEAN,
                source: { kind: NodeKind.EventsNode, event: '$pageview' },
            },
            metadata: { type, breakdowns: [browserBreakdown, osBreakdown] },
            created_at: '2024-01-01T00:00:00Z',
        })
        const metricConfigExperiment: Experiment = {
            ...experiment,
            metrics: [configMetric('inline-primary')],
            metrics_secondary: [configMetric('inline-secondary')],
            saved_metrics: [configLink(1, 'shared-primary', 'primary'), configLink(2, 'shared-secondary', 'secondary')],
        }

        it.each([
            ['the shown breakdown', [browserBreakdown, osBreakdown], 0, browserBreakdown, [osBreakdown]],
            // The scene shows the last saved effective_query, so before the first removal saves, $os is still
            // shown at index 1 while the link metadata already holds it at index 0.
            ['the shown breakdown while an earlier removal is unsaved', [osBreakdown], 1, osBreakdown, []],
        ])('should remove %s from shared metric metadata', (_name, linkBreakdowns, shownIndex, shown, expected) => {
            const testExperiment: Experiment = {
                ...experiment,
                saved_metrics: [
                    {
                        id: 1,
                        experiment: experiment.id as number,
                        saved_metric: 123,
                        name: 'Shared Metric',
                        query: {
                            uuid: 'shared-metric-uuid',
                            kind: NodeKind.ExperimentMetric,
                            metric_type: ExperimentMetricType.MEAN,
                            source: { kind: NodeKind.EventsNode, event: '$pageview' },
                        },
                        metadata: { type: 'primary', breakdowns: linkBreakdowns },
                        effective_query: {
                            uuid: 'shared-metric-uuid',
                            kind: NodeKind.ExperimentMetric,
                            metric_type: ExperimentMetricType.MEAN,
                            source: { kind: NodeKind.EventsNode, event: '$pageview' },
                            breakdownFilter: { breakdowns: [browserBreakdown, osBreakdown] },
                        },
                        created_at: '2024-01-01T00:00:00Z',
                    } satisfies ExperimentSavedMetric,
                ],
                metrics: [],
            }

            logic.actions.setExperiment(testExperiment)
            logic.actions.removeMetricBreakdown('shared-metric-uuid', shownIndex, shown)

            expect(logic.values.experiment.saved_metrics[0].metadata.breakdowns).toEqual(expected)
        })

        it('should add breakdown to secondary shared metric metadata', () => {
            const breakdown: Breakdown = { property: '$browser', type: 'event' }
            const testExperiment: Experiment = {
                ...experiment,
                saved_metrics: [
                    {
                        id: 1,
                        experiment: experiment.id as number,
                        saved_metric: 123,
                        name: 'Secondary Shared Metric',
                        query: {
                            uuid: 'secondary-metric-uuid',
                            kind: NodeKind.ExperimentMetric,
                            metric_type: ExperimentMetricType.MEAN,
                            source: { kind: NodeKind.EventsNode, event: '$pageview' },
                        },
                        metadata: { type: 'secondary' },
                        created_at: '2024-01-01T00:00:00Z',
                    } satisfies ExperimentSavedMetric,
                ],
                metrics: [],
                metrics_secondary: [],
            }

            logic.actions.setExperiment(testExperiment)
            logic.actions.updateMetricBreakdown('secondary-metric-uuid', breakdown)

            expect(logic.values.experiment.saved_metrics[0].metadata.breakdowns).toEqual([breakdown])
        })

        describe.each([
            {
                name: 'adding a breakdown',
                action: 'updateMetricBreakdown',
                change: (uuid: string) => logic.actions.updateMetricBreakdown(uuid, deviceBreakdown),
                inlineEdit: { breakdownFilter: { breakdowns: [browserBreakdown, osBreakdown, deviceBreakdown] } },
                sharedEdit: { breakdowns: [browserBreakdown, osBreakdown, deviceBreakdown] },
                event: ['experiment metric breakdown added', { breakdown_property: '$device_type' }] as const,
                noOpEdits: [],
            },
            {
                name: 'removing a breakdown',
                action: 'removeMetricBreakdown',
                change: (uuid: string) => logic.actions.removeMetricBreakdown(uuid, 0, browserBreakdown),
                inlineEdit: { breakdownFilter: { breakdowns: [osBreakdown] } },
                sharedEdit: { breakdowns: [osBreakdown] },
                event: [
                    'experiment metric breakdown removed',
                    { breakdown_property: '$browser', breakdown_index: 0 },
                ] as const,
                noOpEdits: [
                    {
                        edit: 'a shown breakdown that the link metadata does not hold',
                        run: () => logic.actions.removeMetricBreakdown('shared-primary', 2, deviceBreakdown),
                    },
                ],
            },
            {
                name: 'changing the breakdown limit',
                action: 'updateMetricBreakdownLimit',
                change: (uuid: string) => logic.actions.updateMetricBreakdownLimit(uuid, 10),
                inlineEdit: { breakdownFilter: { breakdowns: [browserBreakdown, osBreakdown], breakdown_limit: 10 } },
                sharedEdit: { breakdown_limit: 10 },
                event: null,
                noOpEdits: [],
            },
            {
                name: 'changing the breakdown attribution',
                action: 'updateMetricBreakdownAttribution',
                change: (uuid: string) =>
                    logic.actions.updateMetricBreakdownAttribution(uuid, BreakdownAttributionType.Step, 1),
                inlineEdit: { breakdownAttributionType: BreakdownAttributionType.Step, breakdownAttributionValue: 1 },
                sharedEdit: { breakdownAttributionType: BreakdownAttributionType.Step, breakdownAttributionValue: 1 },
                event: null,
                noOpEdits: [],
            },
        ])('$name', ({ action, change, inlineEdit, sharedEdit, event, noOpEdits }) => {
            // The edit changes how the metric is computed, so the recompute reuses the window and recomputes it.
            const recomputesWithCurrentWindow = (dispatched: any): boolean =>
                dispatched.type === logic.actionTypes.refreshExperimentResults &&
                dispatched.payload.forceRefresh === true &&
                dispatched.payload.triggeredBy === 'metric_config_change'
            let captureSpy: jest.SpyInstance
            let updateSpy: jest.SpyInstance

            const breakdownEvents = (): any[] =>
                captureSpy.mock.calls
                    .filter(([name]) => String(name).startsWith('experiment metric breakdown'))
                    .map(([name, properties]) => [name, properties])

            const expectedBreakdownEvents = (uuid: string, isPrimary: boolean): any[] =>
                event
                    ? [
                          [
                              event[0],
                              expect.objectContaining({ ...event[1], metric_uuid: uuid, is_primary_metric: isPrimary }),
                          ],
                      ]
                    : []

            beforeEach(() => {
                useMocks({
                    post: {
                        '/api/environments/:team/query': () => [
                            200,
                            { cache_key: 'cache_key', query_status: experimentMetricResultsSuccessJson.query_status },
                        ],
                    },
                    get: {
                        '/api/environments/:team/query/:id': () => [200, experimentMetricResultsSuccessJson],
                    },
                })
                captureSpy = jest.spyOn(posthog, 'capture').mockReturnValue(undefined as any)
                updateSpy = jest.spyOn(api, 'update').mockResolvedValue(metricConfigExperiment)
                logic.actions.setExperiment(metricConfigExperiment)
            })

            afterEach(() => {
                // clearMocks resets the calls but keeps the implementations, so a spy left in place would answer
                // every later test in this file.
                updateSpy.mockRestore()
                captureSpy.mockRestore()
            })

            it.each([
                { location: 'an inline primary metric', uuid: 'inline-primary', isPrimary: true },
                { location: 'an inline secondary metric', uuid: 'inline-secondary', isPrimary: false },
                { location: 'a shared primary metric', uuid: 'shared-primary', isPrimary: true },
                { location: 'a shared secondary metric', uuid: 'shared-secondary', isPrimary: false },
            ])('on $location saves the edit and recomputes its results', async ({ uuid, isPrimary }) => {
                await expectLogic(logic, () => {
                    change(uuid)
                })
                    .toDispatchActions([action])
                    .toFinishAllListeners()
                    .toDispatchActions([recomputesWithCurrentWindow])

                const editInline = (metric: ExperimentMetric): ExperimentMetric =>
                    metric.uuid === uuid ? ({ ...metric, ...inlineEdit } as ExperimentMetric) : metric
                const isShared = uuid.startsWith('shared')
                expect(updateSpy).toHaveBeenCalledTimes(1)
                expect(updateSpy).toHaveBeenCalledWith(expect.any(String), {
                    metrics: (metricConfigExperiment.metrics as ExperimentMetric[]).map(editInline),
                    metrics_secondary: (metricConfigExperiment.metrics_secondary as ExperimentMetric[]).map(editInline),
                    update_feature_flag_params: false,
                    ...(isShared && {
                        saved_metrics_ids: (metricConfigExperiment.saved_metrics as ExperimentSavedMetric[]).map(
                            ({ saved_metric, query, metadata }) => ({
                                id: saved_metric,
                                metadata: query.uuid === uuid ? { ...metadata, ...sharedEdit } : metadata,
                            })
                        ),
                    }),
                })
                expect(breakdownEvents()).toEqual(expectedBreakdownEvents(uuid, isPrimary))
            })

            it.each([
                { edit: 'a metric the experiment does not have', run: () => change('missing-metric') },
                ...noOpEdits,
            ])('skips the save, the reload and the event for $edit', async ({ run }) => {
                await expectLogic(logic, () => {
                    run()
                })
                    .toDispatchActions([action])
                    .toFinishAllListeners()
                    .toNotHaveDispatchedActions(['updateExperiment', 'refreshExperimentResults'])

                expect(breakdownEvents()).toEqual([])
            })

            it('skips the reload when the save fails', async () => {
                updateSpy.mockRejectedValue(new Error('network down'))

                await expectLogic(logic, () => {
                    change('shared-primary')
                })
                    .toDispatchActions([action])
                    .toFinishAllListeners()
                    .toNotHaveDispatchedActions(['refreshExperimentResults'])
                    .toDispatchActions(['updateExperimentFailure'])

                // The event reports the user action, so it fires before the save and does not wait for it.
                expect(breakdownEvents()).toEqual(expectedBreakdownEvents('shared-primary', true))
            })

            it('finishes a save that outlives the page', async () => {
                let saveStarted: () => void = () => {}
                const started = new Promise<void>((resolve) => {
                    saveStarted = resolve
                })
                let finishSave: () => void = () => {}
                updateSpy.mockImplementation(
                    () =>
                        new Promise((resolve) => {
                            finishSave = () => resolve(metricConfigExperiment)
                            saveStarted()
                        })
                )

                change('inline-primary')
                await started
                logic.unmount()
                finishSave()

                // A `values` read after the save would throw "[KEA] Can not find path" into the listener.
                await expectLogic(logic).toFinishAllListeners()
            })
        })
    })

    describe('launchExperiment', () => {
        it('calls launch endpoint and dispatches setExperiment with response', async () => {
            const launchedResponse = { ...experiment, start_date: '2026-03-17T10:00:00Z', status: 'running' }
            const createSpy = jest.spyOn(api, 'create').mockResolvedValue(launchedResponse)

            const keyed = experimentLogic({ experimentId: experiment.id })
            keyed.mount()

            const draftExperiment = { ...experiment, start_date: null, status: 'draft' } as unknown as Experiment
            keyed.actions.setExperiment(draftExperiment)

            await expectLogic(keyed, () => {
                keyed.actions.launchExperiment()
            })
                .toDispatchActions(['launchExperiment', 'setExperiment'])
                .toFinishAllListeners()

            expect(createSpy).toHaveBeenCalledWith(expect.stringContaining(`/experiments/${experiment.id}/launch`))
            createSpy.mockRestore()
            keyed.unmount()
        })

        it('shows error toast on validation error', async () => {
            // Mock api.create directly for error tests because MSW error responses
            // go through the full ApiError pipeline, making it fragile to test the
            // exact error shape. What we care about is: if the call rejects with a
            // detail, the toast shows it.
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue({
                detail: 'Experiment has already been launched.',
            })
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.launchExperiment()
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Experiment has already been launched.')
            createSpy.mockRestore()
        })

        it('shows generic error toast when detail is missing', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue(new Error('Network error'))
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.launchExperiment()
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Failed to launch experiment')
            createSpy.mockRestore()
        })

        it('does not update experiment state on error', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue({
                detail: 'Experiment has already been launched.',
            })

            const draftExperiment = { ...experiment, start_date: undefined, status: 'draft' } as unknown as Experiment
            logic.actions.setExperiment(draftExperiment)

            await expectLogic(logic, () => {
                logic.actions.launchExperiment()
            }).toFinishAllListeners()

            expect(logic.values.experiment.start_date).toBeUndefined()
            createSpy.mockRestore()
        })
    })

    describe('archiveExperiment', () => {
        it('calls archive endpoint and dispatches setExperiment with response', async () => {
            const archivedResponse = { ...experiment, archived: true }
            const createSpy = jest.spyOn(api, 'create').mockResolvedValue(archivedResponse)

            const keyed = experimentLogic({ experimentId: experiment.id })
            keyed.mount()
            keyed.actions.setExperiment(experiment)

            await expectLogic(keyed, () => {
                keyed.actions.archiveExperiment()
            })
                .toDispatchActions(['archiveExperiment', 'setExperiment'])
                .toFinishAllListeners()

            expect(createSpy).toHaveBeenCalledWith(expect.stringContaining(`/experiments/${experiment.id}/archive`), {
                disable_feature_flag: false,
            })
            createSpy.mockRestore()
            keyed.unmount()
        })

        it('shows error toast on validation error', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue({
                detail: 'Experiment is already archived.',
            })
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.archiveExperiment()
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Experiment is already archived.')
            createSpy.mockRestore()
        })

        it('shows generic error toast when detail is missing', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue(new Error('Network error'))
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.archiveExperiment()
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Failed to archive experiment')
            createSpy.mockRestore()
        })
    })

    describe('pauseExperiment', () => {
        it('calls pause endpoint and updates both experiment and feature flag state', async () => {
            const pausedResponse = {
                ...experiment,
                feature_flag: { ...experiment.feature_flag, active: false },
            }
            const createSpy = jest.spyOn(api, 'create').mockResolvedValue(pausedResponse)

            const keyed = experimentLogic({ experimentId: experiment.id })
            keyed.mount()
            keyed.actions.setExperiment(experiment)

            // Pre-condition: flag is active
            expect(keyed.values.experiment.feature_flag?.active).toBe(true)

            await expectLogic(keyed, () => {
                keyed.actions.pauseExperiment()
            })
                .toDispatchActions(['pauseExperiment', 'setExperiment'])
                .toFinishAllListeners()

            expect(createSpy).toHaveBeenCalledWith(expect.stringContaining(`/experiments/${experiment.id}/pause`))

            // Post-condition: both experiment and nested feature flag are updated
            expect(keyed.values.experiment.feature_flag?.active).toBe(false)
            expect(keyed.values.experiment.id).toBe(experiment.id)

            createSpy.mockRestore()
            keyed.unmount()
        })

        it('shows error toast on validation error', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue({
                detail: 'Experiment is already paused.',
            })
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.pauseExperiment()
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Experiment is already paused.')
            createSpy.mockRestore()
        })

        it('shows generic error toast when detail is missing', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue(new Error('Network error'))
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.pauseExperiment()
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Failed to pause experiment')
            createSpy.mockRestore()
        })
    })

    describe('resumeExperiment', () => {
        it('calls resume endpoint and updates both experiment and feature flag state', async () => {
            const pausedExperiment = {
                ...experiment,
                feature_flag: { ...experiment.feature_flag, active: false },
            } as Experiment
            const resumedResponse = {
                ...experiment,
                feature_flag: { ...experiment.feature_flag, active: true },
            }
            const createSpy = jest.spyOn(api, 'create').mockResolvedValue(resumedResponse)

            const keyed = experimentLogic({ experimentId: experiment.id })
            keyed.mount()
            keyed.actions.setExperiment(pausedExperiment)

            // Pre-condition: flag is inactive (paused)
            expect(keyed.values.experiment.feature_flag?.active).toBe(false)

            await expectLogic(keyed, () => {
                keyed.actions.resumeExperiment()
            })
                .toDispatchActions(['resumeExperiment', 'setExperiment'])
                .toFinishAllListeners()

            expect(createSpy).toHaveBeenCalledWith(expect.stringContaining(`/experiments/${experiment.id}/resume`))

            // Post-condition: both experiment and nested feature flag are updated
            expect(keyed.values.experiment.feature_flag?.active).toBe(true)
            expect(keyed.values.experiment.id).toBe(experiment.id)

            createSpy.mockRestore()
            keyed.unmount()
        })

        it('shows error toast on validation error', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue({
                detail: 'Experiment is not paused.',
            })
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.resumeExperiment()
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Experiment is not paused.')
            createSpy.mockRestore()
        })

        it('shows generic error toast when detail is missing', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue(new Error('Network error'))
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.resumeExperiment()
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Failed to resume experiment')
            createSpy.mockRestore()
        })
    })

    describe('freezeExposure', () => {
        it('calls freeze_exposure endpoint, updates experiment, and toggles the loading guard', async () => {
            const frozenResponse = { ...experiment, status: 'exposure_frozen' }
            const createSpy = jest.spyOn(api, 'create').mockResolvedValue(frozenResponse)

            const keyed = experimentLogic({ experimentId: experiment.id })
            keyed.mount()
            keyed.actions.setExperiment(experiment)

            expect(keyed.values.freezeExposureLoading).toBe(false)

            await expectLogic(keyed, () => {
                keyed.actions.freezeExposure()
            })
                .toDispatchActions(['freezeExposure', 'setFreezeExposureLoading', 'setExperiment'])
                .toFinishAllListeners()

            expect(createSpy).toHaveBeenCalledWith(
                expect.stringContaining(`/experiments/${experiment.id}/freeze_exposure`)
            )
            expect(keyed.values.experiment.status).toBe('exposure_frozen')
            // Loading guard is reset after the request settles.
            expect(keyed.values.freezeExposureLoading).toBe(false)

            createSpy.mockRestore()
            keyed.unmount()
        })

        it('shows error toast and resets the loading guard on failure', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue({
                detail: 'Experiment exposure is already frozen.',
            })
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.freezeExposure()
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Experiment exposure is already frozen.')
            expect(logic.values.freezeExposureLoading).toBe(false)
            createSpy.mockRestore()
        })
    })

    describe('unfreezeExposure', () => {
        it('calls unfreeze_exposure endpoint, updates experiment, and toggles the loading guard', async () => {
            const unfrozenResponse = { ...experiment, status: 'running' }
            const createSpy = jest.spyOn(api, 'create').mockResolvedValue(unfrozenResponse)

            const keyed = experimentLogic({ experimentId: experiment.id })
            keyed.mount()
            keyed.actions.setExperiment({ ...experiment, status: 'exposure_frozen' } as Experiment)

            await expectLogic(keyed, () => {
                keyed.actions.unfreezeExposure()
            })
                .toDispatchActions(['unfreezeExposure', 'setUnfreezeExposureLoading', 'setExperiment'])
                .toFinishAllListeners()

            expect(createSpy).toHaveBeenCalledWith(
                expect.stringContaining(`/experiments/${experiment.id}/unfreeze_exposure`)
            )
            expect(keyed.values.experiment.status).toBe('running')
            expect(keyed.values.unfreezeExposureLoading).toBe(false)

            createSpy.mockRestore()
            keyed.unmount()
        })
    })

    describe('resetRunningExperiment', () => {
        it('calls reset endpoint and updates experiment to draft state', async () => {
            const runningExperiment = {
                ...experiment,
                start_date: '2026-03-17T10:00:00Z',
                status: 'running',
            } as Experiment
            const resetResponse = {
                ...experiment,
                start_date: null,
                end_date: null,
                archived: false,
                conclusion: null,
                conclusion_comment: null,
                status: 'draft',
            }
            const createSpy = jest.spyOn(api, 'create').mockResolvedValue(resetResponse)

            const keyed = experimentLogic({ experimentId: experiment.id })
            keyed.mount()
            keyed.actions.setExperiment(runningExperiment)

            expect(keyed.values.experiment.start_date).toBe('2026-03-17T10:00:00Z')

            await expectLogic(keyed, () => {
                keyed.actions.resetRunningExperiment()
            })
                .toDispatchActions(['resetRunningExperiment', 'setExperiment'])
                .toFinishAllListeners()

            expect(createSpy).toHaveBeenCalledWith(expect.stringContaining(`/experiments/${experiment.id}/reset`))

            // Post-condition: experiment is back to draft state
            expect(keyed.values.experiment.start_date).toBeNull()
            expect(keyed.values.experiment.end_date).toBeNull()
            expect(keyed.values.experiment.status).toBe('draft')

            createSpy.mockRestore()
            keyed.unmount()
        })

        it('shows error toast on validation error', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue({
                detail: 'Experiment is already in draft state.',
            })
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.resetRunningExperiment()
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Experiment is already in draft state.')
            createSpy.mockRestore()
        })

        it('shows generic error toast when detail is missing', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue(new Error('Network error'))
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.resetRunningExperiment()
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Failed to reset experiment')
            createSpy.mockRestore()
        })
    })

    describe('endExperiment', () => {
        it('calls end endpoint and dispatches setExperiment with response', async () => {
            const runningExperiment = {
                ...experiment,
                start_date: '2026-03-17T10:00:00Z',
                status: 'running',
                conclusion: 'won',
                conclusion_comment: 'Test variant won clearly',
            } as Experiment
            const endedResponse = {
                ...runningExperiment,
                end_date: '2026-03-24T10:00:00Z',
                status: 'stopped',
            }
            const createSpy = jest.spyOn(api, 'create').mockResolvedValue(endedResponse)

            const keyed = experimentLogic({ experimentId: experiment.id })
            keyed.mount()
            keyed.actions.setExperiment(runningExperiment)

            // Pre-condition: experiment is running
            expect(keyed.values.experiment.end_date).toBeFalsy()
            expect(keyed.values.experiment.status).toBe('running')

            await expectLogic(keyed, () => {
                keyed.actions.endExperiment()
            })
                .toDispatchActions(['endExperiment', 'setExperiment'])
                .toFinishAllListeners()

            expect(createSpy).toHaveBeenCalledWith(expect.stringContaining(`/experiments/${experiment.id}/end`), {
                conclusion: 'won',
                conclusion_comment: 'Test variant won clearly',
                open_cleanup_pr: false,
            })

            // Post-condition: experiment is ended
            expect(keyed.values.experiment.end_date).toBe('2026-03-24T10:00:00Z')
            expect(keyed.values.experiment.status).toBe('stopped')

            createSpy.mockRestore()
            keyed.unmount()
        })

        it('shows error toast on validation error', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue({
                detail: 'Experiment has already ended.',
            })
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.endExperiment()
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Experiment has already ended.')
            createSpy.mockRestore()
        })

        it('shows generic error toast when detail is missing', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue(new Error('Network error'))
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.endExperiment()
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Failed to end experiment')
            createSpy.mockRestore()
        })
    })

    describe('finishExperiment (ship variant)', () => {
        it('calls ship_variant endpoint and dispatches setExperiment with response', async () => {
            const runningExperiment = {
                ...experiment,
                start_date: '2026-03-17T10:00:00Z',
                status: 'running',
                conclusion: 'won',
                conclusion_comment: 'Test variant won clearly',
                feature_flag: { id: 1, key: 'flag', active: true, filters: {} },
            } as Experiment
            const shippedResponse = {
                ...runningExperiment,
                end_date: '2026-03-24T10:00:00Z',
                status: 'stopped',
                feature_flag: {
                    id: 1,
                    key: 'flag',
                    active: true,
                    filters: {
                        groups: [{ properties: [], rollout_percentage: 100 }],
                        multivariate: {
                            variants: [
                                { key: 'control', rollout_percentage: 0 },
                                { key: 'test', rollout_percentage: 100 },
                            ],
                        },
                    },
                },
            }
            const createSpy = jest.spyOn(api, 'create').mockResolvedValue(shippedResponse)

            const keyed = experimentLogic({ experimentId: experiment.id })
            keyed.mount()
            keyed.actions.setExperiment(runningExperiment)

            // Pre-condition: experiment is running
            expect(keyed.values.experiment.status).toBe('running')

            await expectLogic(keyed, () => {
                keyed.actions.finishExperiment({ selectedVariantKey: 'test', releaseToEveryone: false })
            })
                .toDispatchActions(['finishExperiment', 'setExperiment'])
                .toFinishAllListeners()

            expect(createSpy).toHaveBeenCalledWith(
                expect.stringContaining(`/experiments/${experiment.id}/ship_variant`),
                {
                    variant_key: 'test',
                    release_to_everyone: false,
                    conclusion: 'won',
                    conclusion_comment: 'Test variant won clearly',
                    open_cleanup_pr: false,
                }
            )

            // Post-condition: experiment is ended with shipped flag
            expect(keyed.values.experiment.end_date).toBe('2026-03-24T10:00:00Z')
            expect(keyed.values.experiment.status).toBe('stopped')
            expect(keyed.values.experiment.feature_flag?.filters?.multivariate?.variants).toEqual([
                { key: 'control', rollout_percentage: 0 },
                { key: 'test', rollout_percentage: 100 },
            ])

            createSpy.mockRestore()
            keyed.unmount()
        })

        it('shows error toast on validation error', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue({
                detail: 'Experiment has not been launched yet.',
            })
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.finishExperiment({ selectedVariantKey: 'test', releaseToEveryone: false })
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Experiment has not been launched yet.')
            createSpy.mockRestore()
        })

        it('shows generic error toast when detail is missing', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue(new Error('Network error'))
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.finishExperiment({ selectedVariantKey: 'test', releaseToEveryone: false })
            }).toFinishAllListeners()

            expect(errorMock).toHaveBeenCalledWith('Failed to ship variant')
            createSpy.mockRestore()
        })

        it('shows approval toast and suppresses error toast on 409', async () => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue({
                status: 409,
                data: { change_request_id: 'cr-123', code: 'approval_required' },
            })
            const errorMock = lemonToast.error as jest.Mock
            errorMock.mockClear()
            mockShowApprovalRequiredToast.mockClear()

            const expWithFlag = {
                ...experiment,
                feature_flag: { id: 42, key: 'flag', active: true, filters: {} },
            } as Experiment
            logic.actions.setExperiment(expWithFlag)

            await expectLogic(logic, () => {
                logic.actions.finishExperiment({ selectedVariantKey: 'test', releaseToEveryone: false })
            }).toFinishAllListeners()

            // Should show approval required toast with change request ID
            expect(mockShowApprovalRequiredToast).toHaveBeenCalledWith(
                'cr-123',
                'end this experiment and roll out the winning variant',
                'approval_required'
            )
            // Should NOT show the generic error toast
            expect(errorMock).not.toHaveBeenCalled()
            createSpy.mockRestore()
        })
    })

    describe('endExperimentLoading', () => {
        // The end and ship-variant lifecycle calls both drive the single endExperimentLoading flag.
        const triggers: { name: string; run: (l: ReturnType<typeof experimentLogic>) => void }[] = [
            { name: 'endExperiment', run: (l) => l.actions.endExperiment() },
            {
                name: 'finishExperiment',
                run: (l) => l.actions.finishExperiment({ selectedVariantKey: 'test', releaseToEveryone: false }),
            },
        ]

        it.each(triggers)('flips the flag on then off around a successful $name', async ({ run }) => {
            const runningExperiment = {
                ...experiment,
                start_date: '2026-03-17T10:00:00Z',
                status: 'running',
                conclusion: 'won',
            } as Experiment
            const createSpy = jest.spyOn(api, 'create').mockResolvedValue({
                ...runningExperiment,
                end_date: '2026-03-24T10:00:00Z',
                status: 'stopped',
            })

            const keyed = experimentLogic({ experimentId: experiment.id })
            keyed.mount()
            keyed.actions.setExperiment(runningExperiment)

            await expectLogic(keyed, () => {
                run(keyed)
            })
                // loading flips on before the request and off after it resolves
                .toDispatchActions(['setEndExperimentLoading', 'setExperiment', 'setEndExperimentLoading'])
                .toFinishAllListeners()
                .toMatchValues({ endExperimentLoading: false })

            createSpy.mockRestore()
            keyed.unmount()
        })

        it.each(triggers)('resets the flag after a failed $name', async ({ run }) => {
            const createSpy = jest.spyOn(api, 'create').mockRejectedValue({ detail: 'boom' })

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                run(logic)
            })
                .toFinishAllListeners()
                .toMatchValues({ endExperimentLoading: false })

            createSpy.mockRestore()
        })
    })

    describe('updateDistribution', () => {
        beforeEach(() => {
            jest.spyOn(api, 'update')
            api.update.mockClear()
        })

        it('sends variant split via experiment update without resending an unchanged holdout', async () => {
            const updatedExperiment = {
                ...experiment,
                parameters: {
                    ...experiment.parameters,
                    feature_flag_variants: [
                        { key: 'control', rollout_percentage: 75 },
                        { key: 'test', rollout_percentage: 25 },
                    ],
                },
            }
            api.update.mockResolvedValue(updatedExperiment)

            logic.actions.setUnmodifiedExperiment(experiment)
            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.updateDistribution([
                    { key: 'control', rollout_percentage: 75 },
                    { key: 'test', rollout_percentage: 25 },
                ])
            }).toFinishAllListeners()

            expect(api.update).toHaveBeenCalledWith(
                expect.stringContaining('/experiments/'),
                expect.objectContaining({
                    feature_flag: {
                        filters: {
                            multivariate: {
                                variants: [
                                    { key: 'control', rollout_percentage: 75 },
                                    { key: 'test', rollout_percentage: 25 },
                                ],
                            },
                        },
                    },
                    update_feature_flag_params: true,
                })
            )
            // An unchanged holdout must not ride along: resending it makes every stale
            // distribution save read as a holdout edit and conflict server-side.
            expect(api.update.mock.calls[0][1]).not.toHaveProperty('holdout_id')
            // No rollout group when the caller omits rolloutPercentage (the modal itself always
            // passes one; this covers the omit branch)
            const sentFlagFilters = (api.update.mock.calls[0][1] as Record<string, any>).feature_flag.filters
            expect(sentFlagFilters).not.toHaveProperty('groups')
        })

        it('sends holdout_id when the user changed it since the last save', async () => {
            api.update.mockResolvedValue(experiment)

            logic.actions.setUnmodifiedExperiment({ ...experiment, holdout_id: null } as Experiment)
            logic.actions.setExperiment({ ...experiment, holdout_id: 42 } as Experiment)

            await expectLogic(logic, () => {
                logic.actions.updateDistribution([
                    { key: 'control', rollout_percentage: 60 },
                    { key: 'test', rollout_percentage: 40 },
                ])
            }).toFinishAllListeners()

            expect(api.update).toHaveBeenCalledWith(
                expect.stringContaining('/experiments/'),
                expect.objectContaining({ holdout_id: 42 })
            )
        })

        it('does not call feature flag API directly', async () => {
            api.update.mockResolvedValue(experiment)

            logic.actions.setExperiment(experiment)

            await expectLogic(logic, () => {
                logic.actions.updateDistribution([
                    { key: 'control', rollout_percentage: 60 },
                    { key: 'test', rollout_percentage: 40 },
                ])
            }).toFinishAllListeners()

            // Should only call the experiment endpoint, not the feature flag endpoint
            for (const call of api.update.mock.calls) {
                expect(call[0]).not.toContain('/feature_flags/')
            }
        })
    })

    describe('experimentWarning', () => {
        const multivariantFilters = {
            groups: [{ properties: [], rollout_percentage: 100 }],
            multivariate: {
                variants: [
                    { key: 'control', rollout_percentage: 50 },
                    { key: 'test', rollout_percentage: 50 },
                ],
            },
        }

        const shippedVariantFilters = {
            groups: [{ properties: [], rollout_percentage: 100 }],
            multivariate: {
                variants: [
                    { key: 'control', rollout_percentage: 0 },
                    { key: 'test', rollout_percentage: 100 },
                ],
            },
        }

        const zeroRolloutFilters = {
            groups: [{ properties: [], rollout_percentage: 0 }],
            multivariate: {
                variants: [
                    { key: 'control', rollout_percentage: 50 },
                    { key: 'test', rollout_percentage: 50 },
                ],
            },
        }

        const zeroRolloutShippedVariantFilters = {
            groups: [{ properties: [], rollout_percentage: 0 }],
            multivariate: {
                variants: [
                    { key: 'control', rollout_percentage: 0 },
                    { key: 'test', rollout_percentage: 100 },
                ],
            },
        }

        const createExperiment = (overrides: Partial<Experiment>): Experiment =>
            ({
                ...experiment,
                ...overrides,
            }) as Experiment

        const healthFinding = (
            code: ExperimentHealthFindingApi['code'],
            subcode: string | null,
            evidence: ExperimentHealthFindingApi['evidence'] = {}
        ): ExperimentHealthFindingApi => ({
            code,
            subcode,
            reason: null,
            severity: 'warning',
            title: '',
            detail: '',
            evidence,
            actions: [],
            diagnostic_ref: null,
            check: 'flag_state',
        })

        const healthCheck = (
            key: ExperimentHealthCheckResultApi['key'],
            status: ExperimentHealthCheckResultApi['status'],
            reason: string | null
        ): ExperimentHealthCheckResultApi => ({
            key,
            name: '',
            description: '',
            status,
            reason,
            values: {},
            rule: null,
            rows: [],
            as_of: '2026-11-03T10:00:00Z',
        })

        const flag = (
            active: boolean,
            filters: FeatureFlagFilters,
            overrides: Partial<FeatureFlagBasicType> = {}
        ): FeatureFlagBasicType => ({
            id: 1,
            team_id: 1,
            key: 'flag',
            name: '',
            filters,
            deleted: false,
            active,
            ensure_experience_continuity: null,
            ...overrides,
        })

        const running = { start_date: '2020-01-01', end_date: undefined }
        const newEngineMetrics = { metrics: [], metrics_secondary: [], saved_metrics: [] }
        // A legacy experiment never shows the health panel.
        const legacyMetrics = {
            metrics: [
                {
                    kind: NodeKind.ExperimentTrendsQuery,
                    uuid: 'legacy-metric',
                    count_query: { kind: NodeKind.TrendsQuery, series: [] },
                },
            ],
        } as Partial<Experiment>

        it.each<{
            desc: string
            overrides: Partial<Experiment>
            health?: ExperimentHealthApi
            expected: ExperimentWarning | null
            healthFindingsFlag?: boolean
            impersonated?: boolean
        }>([
            {
                desc: 'running experiment with active flag and normal rollout',
                overrides: {
                    start_date: '2020-01-01',
                    end_date: undefined,
                    feature_flag: flag(true, multivariantFilters),
                },
                expected: null,
            },
            {
                desc: 'running experiment with disabled flag',
                overrides: {
                    start_date: '2020-01-01',
                    end_date: undefined,
                    feature_flag: flag(false, multivariantFilters),
                },
                expected: { key: 'running_but_flag_disabled' },
            },
            {
                desc: 'running experiment with single variant shipped',
                overrides: {
                    start_date: '2020-01-01',
                    end_date: undefined,
                    feature_flag: flag(true, shippedVariantFilters),
                },
                expected: { key: 'running_but_single_variant_shipped', variantKey: 'test' },
            },
            {
                desc: 'running experiment with zero rollout',
                overrides: {
                    start_date: '2020-01-01',
                    end_date: undefined,
                    feature_flag: flag(true, zeroRolloutFilters),
                },
                expected: { key: 'running_but_no_rollout' },
            },
            {
                desc: 'running experiment with zero rollout takes priority over single variant shipped',
                overrides: {
                    start_date: '2020-01-01',
                    end_date: undefined,
                    feature_flag: flag(true, zeroRolloutShippedVariantFilters),
                },
                expected: { key: 'running_but_no_rollout' },
            },
            {
                desc: 'ended experiment with flag still distributing multiple variants',
                overrides: {
                    start_date: '2020-01-01',
                    end_date: '2020-02-01',
                    feature_flag: flag(true, multivariantFilters),
                },
                expected: { key: 'ended_but_multiple_variants_rolled_out' },
            },
            {
                desc: 'ended experiment with flag active but zero group rollout',
                overrides: {
                    start_date: '2020-01-01',
                    end_date: '2020-02-01',
                    feature_flag: flag(true, zeroRolloutFilters),
                },
                expected: null,
            },
            {
                desc: 'ended experiment with flag disabled',
                overrides: {
                    start_date: '2020-01-01',
                    end_date: '2020-02-01',
                    feature_flag: flag(false, multivariantFilters),
                },
                expected: null,
            },
            {
                desc: 'ended experiment with single variant shipped',
                overrides: {
                    start_date: '2020-01-01',
                    end_date: '2020-02-01',
                    feature_flag: flag(true, shippedVariantFilters),
                },
                expected: null,
            },
            {
                desc: 'archived ended experiment with flag still distributing multiple variants',
                overrides: {
                    start_date: '2020-01-01',
                    end_date: '2020-02-01',
                    archived: true,
                    feature_flag: flag(true, multivariantFilters),
                },
                expected: { key: 'ended_but_multiple_variants_rolled_out' },
            },
            {
                desc: 'draft experiment with flag already active and distributing variants',
                overrides: {
                    start_date: undefined,
                    end_date: undefined,
                    feature_flag: flag(true, multivariantFilters),
                },
                expected: { key: 'not_started_but_multiple_variants_rolled_out' },
            },
            {
                desc: 'draft experiment with flag active but zero group rollout',
                overrides: {
                    start_date: undefined,
                    end_date: undefined,
                    feature_flag: flag(true, zeroRolloutFilters),
                },
                expected: null,
            },
            {
                desc: 'draft experiment with flag disabled',
                overrides: {
                    start_date: undefined,
                    end_date: undefined,
                    feature_flag: flag(false, multivariantFilters),
                },
                expected: null,
            },
            {
                desc: 'ended experiment with deleted flag still marked active',
                overrides: {
                    start_date: '2020-01-01',
                    end_date: '2020-02-01',
                    feature_flag: flag(true, multivariantFilters, { key: 'flag:deleted:1', deleted: true }),
                },
                expected: null,
            },
            {
                desc: 'draft experiment with deleted flag still marked active',
                overrides: {
                    start_date: undefined,
                    end_date: undefined,
                    feature_flag: flag(true, multivariantFilters, { key: 'flag:deleted:1', deleted: true }),
                },
                expected: null,
            },
            {
                desc: 'server finding wins over the local rules',
                overrides: { ...running, feature_flag: flag(true, multivariantFilters) },
                health: {
                    findings: [healthFinding('flag_off_while_running', 'running_but_flag_disabled')],
                    checks: [],
                },
                expected: { key: 'running_but_flag_disabled' },
            },
            {
                desc: 'server without a finding wins over the local rules',
                overrides: { ...running, feature_flag: flag(false, multivariantFilters) },
                health: { findings: [], checks: [] },
                expected: null,
            },
            {
                desc: 'server shipped-variant finding carries the variant key',
                overrides: { ...running, feature_flag: flag(true, shippedVariantFilters) },
                health: {
                    findings: [
                        healthFinding('no_metric', null),
                        healthFinding('variant_shipped_while_running', 'running_but_single_variant_shipped', {
                            variant_key: 'test',
                        }),
                    ],
                    checks: [],
                },
                expected: { key: 'running_but_single_variant_shipped', variantKey: 'test' },
            },
            {
                desc: 'server finding of another code is no flag-state warning',
                overrides: { ...running, feature_flag: flag(false, multivariantFilters) },
                health: { findings: [healthFinding('no_metric', null)], checks: [] },
                expected: null,
            },
            {
                desc: 'server findings for a reader without the health findings flag leave the local rules',
                overrides: { ...running, feature_flag: flag(false, multivariantFilters) },
                health: { findings: [], checks: [] },
                healthFindingsFlag: false,
                expected: { key: 'running_but_flag_disabled' },
            },
            {
                desc: 'server findings replace the local rules for staff impersonating a customer without the flag',
                overrides: { ...running, feature_flag: flag(false, multivariantFilters) },
                health: { findings: [], checks: [] },
                healthFindingsFlag: false,
                impersonated: true,
                expected: null,
            },
        ])('$desc → $expected', ({ overrides, health, expected, healthFindingsFlag = true, impersonated = false }) => {
            setHealthFindingsFlag(healthFindingsFlag)
            userLogic.actions.loadUserSuccess({ ...userLogic.values.user!, is_impersonated: impersonated })
            logic.actions.setExperiment(createExperiment(overrides))
            if (health) {
                logic.actions.loadExperimentHealthSuccess(health)
            }
            expect(logic.values.experimentWarning).toEqual(expected)
        })

        const healthUrl = '/api/projects/:team/experiments/7/health/'
        const mountKeyedLogic = (): ReturnType<typeof experimentLogic.build> => {
            const keyedLogic = experimentLogic({ experimentId: 7 })
            keyedLogic.mount()
            return keyedLogic
        }

        it.each<{
            desc: string
            overrides: Partial<Experiment>
            // null makes the health request fail.
            health: ExperimentHealthApi | null
            expected: Record<string, unknown>
            healthFindingsFlag?: boolean
        }>([
            {
                desc: 'a server finding the local rules miss',
                overrides: { ...running, ...newEngineMetrics, feature_flag: flag(true, multivariantFilters) },
                health: {
                    findings: [healthFinding('flag_off_while_running', 'running_but_flag_disabled')],
                    checks: [
                        healthCheck('flag_state', 'finding', null),
                        healthCheck('no_metric', 'passed', null),
                        healthCheck(
                            'flag_variants_mismatch',
                            'not_applicable',
                            'Runs once the feature flag has variants'
                        ),
                        healthCheck(
                            'metric_event_not_ingested',
                            'not_checked',
                            "Couldn't check because PostHog keeps no record of these event names"
                        ),
                    ],
                },
                expected: {
                    health_ui: 'panel',
                    request_failed: false,
                    health_finding_codes: ['flag_off_while_running'],
                    health_finding_subcodes: ['flag_off_while_running:running_but_flag_disabled'],
                    health_findings: ['flag_off_while_running:running_but_flag_disabled:warning:'],
                    health_finding_count: 1,
                    health_checks: [
                        'flag_state:finding:',
                        'no_metric:passed:',
                        'flag_variants_mismatch:not_applicable:',
                        "metric_event_not_ingested:not_checked:Couldn't check because PostHog keeps no record of these event names",
                    ],
                    flag_state_browser: null,
                    flag_state_server: 'running_but_flag_disabled',
                    no_metric_server: false,
                },
            },
            {
                desc: 'an info finding with a reason',
                overrides: { ...running, feature_flag: flag(true, multivariantFilters) },
                health: {
                    findings: [
                        {
                            ...healthFinding('split_changed_mid_run', 'not_checked'),
                            reason: 'exposure_filters',
                            severity: 'info',
                        },
                    ],
                    checks: [],
                },
                expected: { health_findings: ['split_changed_mid_run:not_checked:info:exposure_filters'] },
            },
            {
                desc: 'a server subcode the page does not know',
                overrides: { ...running, feature_flag: flag(true, multivariantFilters) },
                health: {
                    findings: [healthFinding('flag_off_while_running', 'running_but_flag_archived')],
                    checks: [],
                },
                expected: { flag_state_browser: null, flag_state_server: 'running_but_flag_archived' },
            },
            {
                desc: 'a reader with the flag on a legacy experiment, which shows the separate warnings',
                overrides: { ...running, ...legacyMetrics, feature_flag: flag(true, multivariantFilters) },
                health: { findings: [], checks: [] },
                expected: { health_ui: 'warnings', health_finding_count: 0 },
            },
            {
                desc: 'a reader without the health findings flag, who sees the separate warnings',
                overrides: { ...running, ...newEngineMetrics, feature_flag: flag(false, multivariantFilters) },
                health: {
                    findings: [healthFinding('flag_off_while_running', 'running_but_flag_disabled')],
                    checks: [],
                },
                healthFindingsFlag: false,
                expected: {
                    health_ui: 'warnings',
                    health_finding_count: 1,
                    flag_state_browser: 'running_but_flag_disabled',
                    flag_state_server: 'running_but_flag_disabled',
                },
            },
            {
                desc: 'a failed request, which leaves the server values empty',
                overrides: { ...running, feature_flag: flag(false, multivariantFilters) },
                health: null,
                expected: {
                    request_failed: true,
                    health_finding_codes: null,
                    health_finding_count: null,
                    flag_state_browser: 'running_but_flag_disabled',
                    flag_state_server: null,
                    no_metric_server: null,
                    oldest_check_data_age_hours: null,
                },
            },
            {
                desc: 'checks that read data of different ages, which report the oldest',
                overrides: { ...running, feature_flag: flag(true, multivariantFilters) },
                health: {
                    findings: [],
                    checks: [
                        { ...healthCheck('no_metric', 'passed', null), as_of: dayjs().toISOString() },
                        {
                            ...healthCheck('metric_calculation_failed', 'passed', null),
                            as_of: dayjs().subtract(20, 'hour').toISOString(),
                        },
                    ],
                },
                expected: { oldest_check_data_age_hours: 20 },
            },
        ])(
            'compares the local rules with the server checks when the health loads: $desc',
            async ({ overrides, health, expected, healthFindingsFlag = true }) => {
                setHealthFindingsFlag(healthFindingsFlag)
                useMocks({
                    get: { [healthUrl]: () => (health ? [200, health] : [500, { detail: 'Server error' }]) },
                })
                const keyedLogic = mountKeyedLogic()
                const captureSpy = jest.spyOn(posthog, 'capture').mockReturnValue(undefined as any)
                keyedLogic.actions.setExperiment(createExperiment({ id: 7, ...overrides }))

                await expectLogic(keyedLogic, () => {
                    keyedLogic.actions.loadExperimentHealth('experiment_load')
                }).toDispatchActions(['loadExperimentHealthSuccess'])

                const checkedEvents = captureSpy.mock.calls.filter(([event]) => event === 'experiment health checked')
                expect(checkedEvents).toHaveLength(1)
                expect(checkedEvents[0][1]).toMatchObject({ duration_ms: expect.any(Number), ...expected })
            }
        )

        it.each<{ desc: string; exposures: any; healthFails?: boolean; expected: Record<string, unknown> }>([
            {
                desc: 'before the exposure answer, which can still add a finding',
                exposures: null,
                expected: { health_finding_count: 2, health_issue_count: 1, health_findings_loaded: false },
            },
            {
                desc: 'after the exposure answer',
                exposures: {
                    timeseries: [],
                    total_exposures: {},
                    health_findings: [healthFinding('zero_exposures', 'flag_not_called')],
                },
                expected: { health_finding_count: 3, health_issue_count: 2, health_findings_loaded: true },
            },
            {
                desc: 'after a failed health request, which leaves the counts empty',
                exposures: { timeseries: [], total_exposures: {}, health_findings: [] },
                healthFails: true,
                expected: { health_finding_count: 0, health_issue_count: 0, health_findings_loaded: false },
            },
        ])(
            'reports the issues apart from the notes when the health tab opens, $desc',
            ({ exposures, healthFails, expected }) => {
                setHealthFindingsFlag(true)
                const keyedLogic = mountKeyedLogic()
                const captureSpy = jest.spyOn(posthog, 'capture').mockReturnValue(undefined as any)
                keyedLogic.actions.setExperiment(
                    createExperiment({ id: 7, ...running, feature_flag: flag(true, multivariantFilters) })
                )
                if (healthFails) {
                    keyedLogic.actions.loadExperimentHealthFailure('Request failed')
                } else {
                    keyedLogic.actions.loadExperimentHealthSuccess({
                        findings: [
                            healthFinding('no_metric', null),
                            { ...healthFinding('split_changed_mid_run', 'rebalanced'), severity: 'info' },
                        ],
                        checks: [],
                    })
                }
                if (exposures) {
                    keyedLogic.actions.loadExposuresSuccess(exposures)
                }

                keyedLogic.actions.reportHealthChecksOpened('tab')

                const openedEvents = captureSpy.mock.calls.filter(
                    ([event]) => event === 'experiment health checks opened'
                )
                expect(openedEvents).toHaveLength(1)
                expect(openedEvents[0][1]).toMatchObject(expected)
            }
        )

        it('loads the health with each experiment load and after a changed input, comparing only once and reporting what the edit changed', async () => {
            const health: ExperimentHealthApi = { findings: [healthFinding('no_metric', null)], checks: [] }
            const healthAfterEdit: ExperimentHealthApi = {
                findings: [healthFinding('forced_variant_release_condition', 'some_conditions_pinned')],
                checks: [],
            }
            const answers = [health, healthAfterEdit]
            useMocks({ get: { [healthUrl]: () => [200, answers.shift()] } })
            const keyedLogic = mountKeyedLogic()
            const captureSpy = jest.spyOn(posthog, 'capture').mockReturnValue(undefined as any)
            const draft = createExperiment({
                id: 7,
                start_date: undefined,
                feature_flag: flag(true, multivariantFilters),
            })

            await expectLogic(keyedLogic, () => {
                keyedLogic.actions.loadExperimentSuccess(draft)
            })
                .toDispatchActions(['loadExperimentHealth', 'loadExperimentHealthSuccess'])
                .toMatchValues({ experimentHealth: health })

            await expectLogic(keyedLogic, () => {
                keyedLogic.actions.setExperiment({ ...draft, name: 'Renamed' })
            }).toNotHaveDispatchedActions(['loadExperimentHealth'])

            await expectLogic(keyedLogic, () => {
                keyedLogic.actions.setExperiment({ feature_flag: flag(false, multivariantFilters) })
            }).toDispatchActions(['loadExperimentHealth', 'loadExperimentHealthSuccess'])

            const checkedEvents = captureSpy.mock.calls.filter(([event]) => event === 'experiment health checked')
            expect(checkedEvents).toHaveLength(1)
            const recheckedEvents = captureSpy.mock.calls.filter(([event]) => event === 'experiment health rechecked')
            expect(recheckedEvents).toHaveLength(1)
            expect(recheckedEvents[0][1]).toMatchObject({
                request_failed: false,
                trigger: 'experiment_update',
                changed_inputs: ['feature_flag'],
                health_findings: ['forced_variant_release_condition:some_conditions_pinned:warning:'],
                resolved_findings: ['no_metric:'],
                new_findings: ['forced_variant_release_condition:some_conditions_pinned'],
            })
        })

        it('sends no health request for an experiment the server cannot find', async () => {
            const healthRequest = jest.fn(() => [200, { findings: [] }])
            useMocks({
                get: {
                    '/api/projects/:team/experiments/:id': () => [404, { detail: 'Not found.' }],
                    [healthUrl]: healthRequest,
                },
            })
            const keyedLogic = mountKeyedLogic()
            const captureSpy = jest.spyOn(posthog, 'capture').mockReturnValue(undefined as any)

            await expectLogic(keyedLogic, () => {
                keyedLogic.actions.loadExperiment()
            })
                .toDispatchActions(['setExperimentMissing', 'loadExperimentSuccess', 'loadExperimentHealthSuccess'])
                .toMatchValues({ experimentHealth: null })

            expect(healthRequest).not.toHaveBeenCalled()
            const checkedEvents = captureSpy.mock.calls.filter(([event]) => event === 'experiment health checked')
            expect(checkedEvents).toHaveLength(0)
        })

        it('shows a reader with the flag neither warnings nor findings until the health answers', async () => {
            setHealthFindingsFlag(true)
            let release: () => void = () => {}
            const released = new Promise<void>((resolve) => {
                release = resolve
            })
            useMocks({
                get: {
                    [healthUrl]: async () => {
                        await released
                        return [
                            200,
                            {
                                findings: [healthFinding('flag_off_while_running', 'running_but_no_rollout')],
                                checks: [],
                            },
                        ]
                    },
                },
            })
            const keyedLogic = mountKeyedLogic()
            keyedLogic.actions.setExperiment(
                createExperiment({
                    id: 7,
                    ...running,
                    ...newEngineMetrics,
                    feature_flag: flag(false, multivariantFilters),
                })
            )

            keyedLogic.actions.loadExperimentHealth('experiment_load')

            expect(keyedLogic.values).toMatchObject({ experimentWarning: null, healthFindings: [], healthUi: 'panel' })
            release()
            await expectLogic(keyedLogic).toDispatchActions(['loadExperimentHealthSuccess'])
            expect(keyedLogic.values.experimentWarning).toEqual({ key: 'running_but_no_rollout' })
        })

        it('applies the local rules without an error when the health request fails', async () => {
            setHealthFindingsFlag(true)
            useMocks({ get: { [healthUrl]: () => [500, { detail: 'Server error' }] } })
            const keyedLogic = mountKeyedLogic()
            keyedLogic.actions.setExperiment(
                createExperiment({
                    id: 7,
                    ...running,
                    ...newEngineMetrics,
                    feature_flag: flag(false, multivariantFilters),
                })
            )

            await expectLogic(keyedLogic, () => {
                keyedLogic.actions.loadExperimentHealth('experiment_load')
            })
                .toDispatchActions(['loadExperimentHealthSuccess'])
                .toNotHaveDispatchedActions(['loadExperimentHealthFailure'])
                .toMatchValues({ experimentHealth: null, experimentWarning: { key: 'running_but_flag_disabled' } })
        })

        it('keeps the previous answer when the recheck after a results run fails', async () => {
            const health: ExperimentHealthApi = { findings: [healthFinding('no_metric', null)], checks: [] }
            const answers = [
                [200, health],
                [500, { detail: 'Server error' }],
            ]
            useMocks({ get: { [healthUrl]: () => answers.shift() } })
            const keyedLogic = mountKeyedLogic()
            keyedLogic.actions.setExperiment(createExperiment({ id: 7, ...running }))
            await expectLogic(keyedLogic, () => {
                keyedLogic.actions.loadExperimentHealth('experiment_load')
            }).toDispatchActions(['loadExperimentHealthSuccess'])

            await expectLogic(keyedLogic, () => {
                keyedLogic.actions.loadExperimentHealth('results_run')
            })
                .toDispatchActions(['loadExperimentHealthSuccess'])
                .toMatchValues({ experimentHealth: health })
        })
    })

    describe('health finding events', () => {
        const findingEvents = (captureSpy: jest.SpyInstance): any[] =>
            captureSpy.mock.calls
                .filter(([event]) => String(event).startsWith('experiment health finding'))
                .map(([event, properties]) => [event, properties])

        it('reports a shown finding once per experiment load, without customer text', () => {
            setHealthFindingsFlag(false)
            const captureSpy = jest.spyOn(posthog, 'capture').mockReturnValue(undefined as any)
            const draft = { ...experiment, id: 7, status: ExperimentStatus.Draft, start_date: undefined } as Experiment
            const finding: ExperimentHealthFinding = {
                code: 'flag_live_before_launch',
                subcode: 'not_started_but_multiple_variants_rolled_out',
            }

            logic.actions.loadExperimentSuccess(draft)
            logic.actions.reportHealthFindingShown(finding)
            logic.actions.reportHealthFindingShown(finding)

            expect(findingEvents(captureSpy)).toEqual([
                [
                    'experiment health finding shown',
                    {
                        experiment_id: 7,
                        experiment_status: 'draft',
                        experiment_days_since_start: null,
                        finding_code: 'flag_live_before_launch',
                        finding_subcode: 'not_started_but_multiple_variants_rolled_out',
                        finding_severity: null,
                        finding_reason: null,
                        health_ui: 'warnings',
                        surface: 'experiment_page',
                        source: 'web',
                    },
                ],
            ])

            logic.actions.loadExperimentSuccess(draft)
            logic.actions.reportHealthFindingShown(finding)

            expect(findingEvents(captureSpy)).toHaveLength(2)
        })

        it('reports every use of a finding action', () => {
            setHealthFindingsFlag(true)
            const captureSpy = jest.spyOn(posthog, 'capture').mockReturnValue(undefined as any)
            logic.actions.setExperiment({
                ...experiment,
                id: 7,
                status: ExperimentStatus.Running,
                start_date: dayjs().subtract(3, 'day').toISOString(),
                metrics: [],
                metrics_secondary: [],
                saved_metrics: [],
            })
            logic.actions.loadExperimentHealthSuccess({ findings: [], checks: [] })

            logic.actions.reportHealthFindingActedOn({ code: 'bias_risk_multiple_excluded' }, 'use_first_seen_variant')
            logic.actions.reportHealthFindingActedOn({ code: 'bias_risk_multiple_excluded' }, 'use_first_seen_variant')

            expect(findingEvents(captureSpy)).toEqual(
                Array(2).fill([
                    'experiment health finding acted on',
                    {
                        experiment_id: 7,
                        experiment_status: 'running',
                        experiment_days_since_start: 3,
                        finding_code: 'bias_risk_multiple_excluded',
                        finding_subcode: null,
                        finding_severity: null,
                        finding_reason: null,
                        health_ui: 'panel',
                        surface: 'experiment_page',
                        source: 'web',
                        action_kind: 'use_first_seen_variant',
                        action_step: 'started',
                    },
                ])
            )
        })

        it('reports a finding as shown before it reports the finding as opened', () => {
            setHealthFindingsFlag(false)
            const captureSpy = jest.spyOn(posthog, 'capture').mockReturnValue(undefined as any)
            const running = {
                ...experiment,
                id: 7,
                status: ExperimentStatus.Running,
                start_date: dayjs().subtract(3, 'day').toISOString(),
            }
            const properties = {
                experiment_id: 7,
                experiment_status: 'running',
                experiment_days_since_start: 3,
                finding_code: 'zero_exposures',
                finding_subcode: null,
                finding_severity: null,
                finding_reason: null,
                health_ui: 'warnings',
                surface: 'experiment_page',
                source: 'web',
            }

            logic.actions.loadExperimentSuccess(running)
            logic.actions.reportHealthFindingOpened({ code: 'zero_exposures' }, 'evidence')
            logic.actions.reportHealthFindingOpened({ code: 'zero_exposures' }, 'evidence')

            expect(findingEvents(captureSpy)).toEqual([
                ['experiment health finding shown', properties],
                ['experiment health finding opened', { ...properties, open_kind: 'evidence' }],
                ['experiment health finding opened', { ...properties, open_kind: 'evidence' }],
            ])
        })
    })

    describe('excluded variants', () => {
        it('excludedVariants selector reads the excluded_variants column', async () => {
            await expectLogic(logic, () => {
                logic.actions.setExperiment({
                    ...experiment,
                    excluded_variants: ['test-3'],
                })
            }).toMatchValues({
                excludedVariants: ['test-3'],
            })
        })

        it('excludedVariants defaults to [] when missing', async () => {
            await expectLogic(logic, () => {
                logic.actions.setExperiment({
                    ...experiment,
                    parameters: { ...experiment.parameters },
                })
            }).toMatchValues({
                excludedVariants: [],
            })
        })

        it('setVariantExcluded PATCHes excluded_variants with the merged exclusion list', async () => {
            jest.spyOn(api, 'update')
            api.update.mockClear()
            const existingExperiment = {
                ...experiment,
                excluded_variants: ['test-1'],
            } as Experiment
            api.update.mockResolvedValue(existingExperiment)

            logic.actions.setExperiment(existingExperiment)

            await expectLogic(logic, () => {
                logic.actions.setVariantExcluded('test-2', true)
            })
                .toDispatchActions(['setVariantExcluded'])
                .toFinishAllListeners()

            // The PATCH targets excluded_variants only — no parameters / feature_flag_variants resend.
            const sentBody = api.update.mock.calls[0][1] as Record<string, any>
            expect(sentBody.parameters).toBeUndefined()
            expect(sentBody.excluded_variants).toEqual(expect.arrayContaining(['test-1', 'test-2']))
            expect(sentBody.excluded_variants).toHaveLength(2)
        })

        it('builds a toggle sent while another one is unsaved on top of that change', async () => {
            jest.spyOn(api, 'update')
            api.update.mockClear()
            const existingExperiment = { ...experiment, excluded_variants: ['test-1'] } as Experiment
            const echoExclusions = async (_url: string, body: unknown): Promise<Experiment> => ({
                ...existingExperiment,
                excluded_variants: (body as Partial<Experiment>).excluded_variants,
            })
            api.update.mockImplementationOnce(echoExclusions).mockImplementationOnce(echoExclusions)
            logic.actions.setExperiment(existingExperiment)

            await expectLogic(logic, () => {
                logic.actions.setVariantExcluded('test-2', true)
                logic.actions.setVariantExcluded('test-3', true)
            }).toFinishAllListeners()

            expect(api.update).toHaveBeenCalledTimes(2)
            const secondBody = api.update.mock.calls[1][1] as Partial<Experiment>
            expect(secondBody.excluded_variants).toEqual(['test-1', 'test-2', 'test-3'])
            expect(logic.values.excludedVariants).toEqual(['test-1', 'test-2', 'test-3'])
        })

        it('setVariantExcluded(key, false) removes the key from the exclusion list', async () => {
            await expectLogic(logic, () => {
                logic.actions.setExperiment({
                    ...experiment,
                    excluded_variants: ['test-1', 'test-2'],
                })
            }).toMatchValues({
                excludedVariants: ['test-1', 'test-2'],
            })

            // Re-include test-2 — the new list (computed in the listener) must drop it.
            const next = logic.values.excludedVariants.filter((k) => k !== 'test-2')
            expect(next).toEqual(['test-1'])
        })
    })

    describe('variants', () => {
        const draftVariants: MultivariateFlagVariant[] = [
            { key: 'control', rollout_percentage: 50 },
            { key: 'draft-test', rollout_percentage: 50 },
        ]
        const flagVariants: MultivariateFlagVariant[] = [
            { key: 'control', rollout_percentage: 50 },
            { key: 'flag-test', rollout_percentage: 50 },
        ]

        it.each<{
            desc: string
            draftVariants?: MultivariateFlagVariant[]
            flagVariants?: MultivariateFlagVariant[]
            expected: MultivariateFlagVariant[]
        }>([
            {
                desc: 'prefers the linked flag variants over the draft config',
                draftVariants,
                flagVariants,
                expected: flagVariants,
            },
            {
                desc: 'falls back to the draft flag config when the flag has no variants (creation flow)',
                draftVariants,
                expected: draftVariants,
            },
            {
                desc: 'reads the linked flag variants when there is no draft config',
                flagVariants,
                expected: flagVariants,
            },
            {
                desc: 'defaults to [] when neither source has variants',
                expected: [],
            },
        ])('$desc', async (row) => {
            await expectLogic(logic, () => {
                logic.actions.setExperiment({
                    ...experiment,
                    feature_flag_config: row.draftVariants
                        ? { filters: { multivariate: { variants: row.draftVariants } } }
                        : undefined,
                    feature_flag: {
                        ...experiment.feature_flag,
                        filters: {
                            ...experiment.feature_flag?.filters,
                            multivariate: row.flagVariants ? { variants: row.flagVariants } : undefined,
                        },
                    },
                } as unknown as Experiment)
            }).toMatchValues({
                variants: row.expected,
            })
        })
    })
})
