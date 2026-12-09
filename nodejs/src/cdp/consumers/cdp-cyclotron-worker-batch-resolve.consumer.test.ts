import { DateTime } from 'luxon'
import { register } from 'prom-client'

import { HogFlow } from '~/cdp/schema/hogflow'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { RedisV2 } from '~/common/redis/redis-v2'
import { PostgresRouter } from '~/common/utils/db/postgres'
import { parseJSON } from '~/common/utils/json-parse'
import { Team } from '~/types'

import { FixtureHogFlowBuilder } from '../_tests/builders/hogflow.builder'
import { HOG_FLOW_MASK_EXAMPLES } from '../_tests/examples'
import { CdpOutput } from '../cdp-services'
import {
    BatchResolverState,
    MAX_RESOLVER_ATTEMPTS,
    deserializeResolverState,
    serializeResolverState,
} from '../services/hogflows/batch-resolver.types'
import { AudienceFetchTimeoutError } from '../services/hogflows/hogflow-batch-person-query.service'
import {
    HogInvocationResultRow,
    HogInvocationResultsService,
} from '../services/monitoring/hog-invocation-results.service'
import { HogMaskerService } from '../services/monitoring/hog-masker.service'
import {
    DEACTIVATED_RUN_CANCELED,
    DeactivatedOrganizationsMode,
    OrganizationAdmission,
} from '../services/organization-admission'
import { CyclotronJobInvocationHogFlow } from '../types'
import * as hogExec from '../utils/hog-exec'
import {
    CdpCyclotronWorkerBatchResolve,
    buildAccountHogFlowInvocation,
} from './cdp-cyclotron-worker-batch-resolve.consumer'

describe('CdpCyclotronWorkerBatchResolve', () => {
    const team = { id: 123, name: 'Test team' } as Team
    // A non-default version, so the flowVersion assertion can't pass by accident.
    const hogFlow: HogFlow = { ...new FixtureHogFlowBuilder().withTeamId(team.id).build(), version: 4 }

    describe('buildAccountHogFlowInvocation', () => {
        it('carries the account group key and no person', () => {
            const invocation = buildAccountHogFlowInvocation({
                siteUrl: 'https://us.posthog.com',
                parentRunId: 'batch-job-1',
                team,
                hogFlow,
                externalId: 'acme-1',
                groupType: 'customer',
                defaultVariables: { greeting: 'hi' },
            })

            const state = invocation.state as CyclotronJobInvocationHogFlow['state']

            expect(state.event.event).toEqual('$batch_hog_flow_invocation')
            // distinct_id doubles as the per-account key for invocation_results; it must NOT
            // resolve to a person (the hogflow worker skips the lookup for account audiences).
            expect(state.event.distinct_id).toEqual('acme-1')
            expect(state.event.properties['$groups']).toEqual({ customer: 'acme-1' })
            expect(state.personId).toBeUndefined()
            // The stamp is what the hogflow worker trusts when the live trigger has been
            // edited to a person audience while these children were still queued.
            expect(state.accountAudience).toBe(true)
            // Account broadcasts convert long after the send, so the run has to carry the version
            // that sent or the conversion is credited to whatever is published by then.
            expect(state.flowVersion).toBe(4)
            expect(state.customerTaskIdempotencyVersion).toBe(1)
            expect(state.variables).toEqual({ greeting: 'hi' })
            expect(state.sensitive).toBeUndefined()
            expect(invocation.parentRunId).toEqual('batch-job-1')
            expect(invocation.queue).toEqual('hogflow')
            expect((invocation as any).person).toBeUndefined()
        })

        // Two things key off this object. HogMaskerService.filterByMasking() only recognizes an
        // invocation as a hog flow invocation (and applies trigger_masking) when it carries a
        // `hogFlow`, and the invocation-results service classifies rows by the same shape — so a
        // regression here silently stops masking batch runs and drops their rows out of the
        // workflow invocations list, which filters on hog_flow.
        it('attaches the hogFlow so trigger_masking can be applied by the batch resolver', () => {
            const maskedHogFlow: HogFlow = new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withTriggerMasking(HOG_FLOW_MASK_EXAMPLES.everyTime.trigger_masking)
                .build()

            const invocation = buildAccountHogFlowInvocation({
                siteUrl: 'https://us.posthog.com',
                parentRunId: 'batch-job-1',
                team,
                hogFlow: maskedHogFlow,
                externalId: 'acme-1',
                groupType: 'customer',
                defaultVariables: {},
            })

            expect(invocation.hogFlow).toBe(maskedHogFlow)
            expect(invocation.hogFlow.trigger_masking).toEqual(HOG_FLOW_MASK_EXAMPLES.everyTime.trigger_masking)
        })

        it('stamps a protected message step on the run so a recovery path with only the workflow id keeps it out of the snapshot', () => {
            const protectedFlow: HogFlow = {
                ...hogFlow,
                actions: [
                    ...hogFlow.actions,
                    {
                        id: 'message',
                        type: 'function_push',
                        config: { template_id: 'template-native-push', sensitive: true, inputs: {} },
                    } as any,
                ],
            }

            const invocation = buildAccountHogFlowInvocation({
                siteUrl: 'https://us.posthog.com',
                parentRunId: 'batch-job-1',
                team,
                hogFlow: protectedFlow,
                externalId: 'acme-1',
                groupType: 'customer',
                defaultVariables: {},
            })

            expect(invocation.state.sensitive).toBe(true)
        })
    })

    describe('processOnePage run-level monitoring', () => {
        const BATCH_JOB_ID = 'batch-job-1'

        let consumer: CdpCyclotronWorkerBatchResolve
        let queueAppMetrics: jest.Mock
        let outputs: jest.Mocked<IngestionOutputs<CdpOutput>>
        let rowsService: HogInvocationResultsService
        let bulkCreateAndCheckIn: jest.Mock
        let filterByMasking: jest.Mock
        let release: jest.Mock

        const state: BatchResolverState = {
            batchJobId: BATCH_JOB_ID,
            teamId: team.id,
            hogFlowId: hogFlow.id,
            cursor: null,
            filters: { properties: [] },
            audienceSnapshot: { waitUntil: '2026-08-11T02:00:00.000Z', requested: true, ready: true },
            maxAudienceSize: 100,
            totalEnqueued: 0,
            pagesProcessed: 0,
            attempts: 0,
            variables: {},
            startedAt: '2026-08-11T00:00:00.000Z',
        }

        const processPage = async (): Promise<void> =>
            await (consumer as any).processOnePage({ bulkCreateAndCheckIn, reschedule: jest.fn() }, state)

        // The rows the real service produced on flush. Asserting on these rather than on mock
        // call args is what catches a misclassification: function_kind is derived structurally
        // inside the service ('hogFlow' in invocation), which a mocked service never evaluates.
        const producedRows = (): HogInvocationResultRow[] =>
            outputs.produce.mock.calls.map(
                ([, message]) => parseJSON(message.value!.toString('utf8')) as HogInvocationResultRow
            )

        const triggeredMetrics = (): any[] =>
            queueAppMetrics.mock.calls.flatMap(([metrics]) => metrics).filter((m) => m.metric_name === 'triggered')

        beforeEach(() => {
            queueAppMetrics = jest.fn()
            bulkCreateAndCheckIn = jest.fn().mockResolvedValue({ newJobIds: [] })
            release = jest.fn().mockResolvedValue(undefined)
            // Masking itself is covered by hog-masker.service.test.ts; stubbing the partition
            // here is what lets each case fix which runs are masked and assert how the consumer
            // routes them.
            filterByMasking = jest.fn((invocations) => ({ masked: [], notMasked: invocations, release }))
            outputs = {
                produce: jest.fn().mockResolvedValue(undefined),
            } as unknown as jest.Mocked<IngestionOutputs<CdpOutput>>
            rowsService = new HogInvocationResultsService(outputs, { HOG_INVOCATION_RESULTS_ENABLED: true })

            // The base constructor builds redis/valkey-backed services, so assemble the
            // instance directly — this exercises processOnePage without any live boundary.
            // The rows service is real (only its produce boundary is mocked) because the
            // regressions to catch live inside it: how it classifies and stamps the
            // invocations this consumer builds.
            consumer = Object.create(CdpCyclotronWorkerBatchResolve.prototype)
            Object.assign(consumer, {
                config: { SITE_URL: 'https://us.posthog.com' },
                deps: { teamManager: { getTeam: jest.fn().mockResolvedValue(team) } },
                hogFlowManager: { getHogFlowCheckingPrimaryOnMiss: jest.fn().mockResolvedValue(hogFlow) },
                hogFlowBatchPersonQueryService: {
                    getAudienceSnapshotPage: jest.fn().mockResolvedValue({
                        users_affected: ['person-1', 'person-2'],
                        cursor: null,
                        has_more: false,
                    }),
                },
                hogMasker: { filterByMasking },
                hogFunctionMonitoringService: { queueAppMetrics, queueLogs: jest.fn() },
                invocationResultsService: { invocationResultsRowsService: rowsService },
                organizationAdmission: new OrganizationAdmission('off', {} as PostgresRouter),
            })
        })

        describe('a resolver of a deactivated organization', () => {
            const deactivatedWorkCount = async (): Promise<number> => {
                const values = (await register.getSingleMetric('cdp_deactivated_organization_work_total')?.get())
                    ?.values
                return values?.find((v) => v.labels.stage === 'hog_flow_trigger')?.value ?? 0
            }

            // Answers the admission's snapshot query, the last of its three statements, with these team ids.
            const admissionDeactivating = (mode: DeactivatedOrganizationsMode, teamIds: number[]) =>
                new OrganizationAdmission(mode, {
                    connect: () =>
                        Promise.resolve({
                            on: () => undefined,
                            removeListener: () => undefined,
                            release: () => undefined,
                            query: () =>
                                Promise.resolve([{ rows: [] }, { rows: [] }, { rows: teamIds.map((id) => ({ id })) }]),
                        }),
                } as unknown as PostgresRouter)

            const queueLogs = jest.fn()
            const cancel = jest.fn()
            const reschedule = jest.fn()
            const endedAsDeactivated = (): boolean =>
                cancel.mock.calls.length === 0 &&
                reschedule.mock.calls.some(([{ state: next }]) => {
                    const terminal = next && deserializeResolverState(next)
                    return (
                        terminal?.pendingTerminal === 'failed' && terminal.terminalReason === 'organization_deactivated'
                    )
                }) &&
                queueLogs.mock.calls
                    .flatMap(([logs]) => logs.map((log: any) => log.message))
                    .includes(DEACTIVATED_RUN_CANCELED)

            const runResolverJob = async (
                admission: OrganizationAdmission,
                jobState: BatchResolverState = state
            ): Promise<void> => {
                Object.assign(consumer, {
                    hogFunctionMonitoringService: {
                        queueAppMetrics,
                        queueLogs,
                        flush: jest.fn().mockResolvedValue(undefined),
                    },
                    organizationAdmission: admission,
                })
                await (consumer as any).processResolverJob({
                    id: 'job-deactivated',
                    teamId: team.id,
                    functionId: hogFlow.id,
                    parentRunId: BATCH_JOB_ID,
                    cancelRequestedAt: null,
                    state: serializeResolverState(jobState),
                    heartbeat: jest.fn().mockResolvedValue(undefined),
                    bulkCreateAndCheckIn,
                    reschedule,
                    cancel,
                    ack: jest.fn().mockResolvedValue(undefined),
                })
            }

            beforeEach(() => {
                queueLogs.mockReset()
                cancel.mockReset().mockResolvedValue(undefined)
                reschedule.mockReset().mockResolvedValue(undefined)
            })

            it.each<
                [
                    string,
                    DeactivatedOrganizationsMode,
                    'is deactivated before the page' | 'is deactivated while its audience page loads' | 'is active',
                    { fetched: boolean; masked: boolean; canceled: boolean; counted: number },
                ]
            >([
                [
                    'cancels it',
                    'enforce',
                    'is deactivated before the page',
                    { fetched: false, masked: false, canceled: true, counted: 1 },
                ],
                [
                    'cancels it',
                    'enforce',
                    'is deactivated while its audience page loads',
                    { fetched: true, masked: false, canceled: true, counted: 1 },
                ],
                ['pages it', 'enforce', 'is active', { fetched: true, masked: true, canceled: false, counted: 0 }],
                [
                    'pages and counts it',
                    'shadow',
                    'is deactivated before the page',
                    { fetched: true, masked: true, canceled: false, counted: 1 },
                ],
            ])('%s in %s mode when the organization %s', async (_name, mode, when, expected) => {
                const deactivatedTeamIds: number[] = when === 'is deactivated before the page' ? [team.id] : []
                const admission = admissionDeactivating(mode, deactivatedTeamIds)
                await admission.refreshSnapshot()
                const getAudienceSnapshotPage = jest.fn(async () => {
                    if (when === 'is deactivated while its audience page loads') {
                        deactivatedTeamIds.push(team.id)
                        await admission.refreshSnapshot()
                    }
                    return { users_affected: ['person-1'], cursor: null, has_more: false }
                })
                Object.assign(consumer, {
                    deps: {
                        teamManager: {
                            getTeam: jest
                                .fn()
                                .mockResolvedValue({ ...team, organization_active: when === 'is active' }),
                        },
                    },
                    hogFlowBatchPersonQueryService: { getAudienceSnapshotPage },
                })
                const countBefore = await deactivatedWorkCount()

                await runResolverJob(admission)

                expect({
                    fetched: getAudienceSnapshotPage.mock.calls.length > 0,
                    masked: filterByMasking.mock.calls.length > 0,
                    canceled: endedAsDeactivated(),
                    counted: (await deactivatedWorkCount()) - countBefore,
                }).toEqual(expected)
                expect(bulkCreateAndCheckIn.mock.calls.length > 0).toBe(!expected.canceled)
            })

            it.each<[string, Partial<BatchResolverState>]>([
                [
                    'its realtime cohort',
                    {
                        audienceSnapshot: undefined,
                        realtimeCohort: { id: 7, teamId: team.id, waitUntil: '2999-01-01T00:00:00.000Z' },
                    },
                ],
                ['its audience snapshot', { audienceSnapshot: { waitUntil: '2999-01-01T00:00:00.000Z' } }],
            ])(
                'in enforce mode, cancels a job that waits on %s once its organization is deactivated, without waiting again or asking for the audience',
                async (_name, waiting) => {
                    const admission = admissionDeactivating('enforce', [team.id])
                    await admission.refreshSnapshot()
                    const requestAudienceSnapshot = jest.fn().mockResolvedValue({ ready: false })
                    Object.assign(consumer, { hogFlowBatchPersonQueryService: { requestAudienceSnapshot } })

                    await runResolverJob(admission, { ...state, ...waiting })

                    expect({
                        canceled: endedAsDeactivated(),
                        rescheduled: reschedule.mock.calls.length,
                        audienceRequested: requestAudienceSnapshot.mock.calls.length,
                    }).toEqual({ canceled: true, rescheduled: 1, audienceRequested: 0 })
                }
            )

            it('writes the ended run to Django as failed and counts it as canceled, so it pages nobody', async () => {
                const admission = admissionDeactivating('enforce', [team.id])
                await admission.refreshSnapshot()
                await runResolverJob(admission)
                const [[{ state: terminalState }]] = reschedule.mock.calls
                const fetch = jest.fn().mockResolvedValue({ fetchResponse: { status: 200 } })
                Object.assign(consumer, { internalFetchService: { fetch } })
                const outcomes = async (): Promise<Record<string, number>> =>
                    Object.fromEntries(
                        ((await register.getSingleMetric('cdp_batch_hog_flow_resolver_jobs')?.get())?.values ?? []).map(
                            (v) => [`${v.labels.outcome}:${v.labels.reason}`, v.value]
                        )
                    )
                const before = await outcomes()

                await runResolverJob(admission, deserializeResolverState(terminalState))

                const after = await outcomes()
                expect({
                    status: parseJSON(fetch.mock.calls[0][0].fetchParams.body).status,
                    canceled: (after['canceled:'] ?? 0) - (before['canceled:'] ?? 0),
                    failed: Object.keys(after)
                        .filter((key) => key.startsWith('failed:'))
                        .reduce((sum, key) => sum + after[key] - (before[key] ?? 0), 0),
                }).toEqual({ status: 'failed', canceled: 1, failed: 0 })
            })

            // Each recipient's masking program waits for the VM, the only wait between two recipients.
            it.each<
                [
                    (
                        | "the first recipient's masking program waits for the VM"
                        | "the second recipient's masking program waits for the VM"
                        | 'the mask claims are written'
                    ),
                    { maskingRuns: boolean[]; claimed: number },
                ]
            >([
                ["the first recipient's masking program waits for the VM", { maskingRuns: [false], claimed: 0 }],
                ["the second recipient's masking program waits for the VM", { maskingRuns: [true, false], claimed: 0 }],
                ['the mask claims are written', { maskingRuns: [true, true], claimed: 4 }],
            ])(
                'in enforce mode, stops masking and queues nothing once the organization is deactivated while %s',
                async (when, expected) => {
                    const deactivatedTeamIds: number[] = []
                    const admission = admissionDeactivating('enforce', deactivatedTeamIds)
                    await admission.refreshSnapshot()
                    const deactivate = async (): Promise<void> => {
                        deactivatedTeamIds.push(team.id)
                        await admission.refreshSnapshot()
                    }
                    const counters = new Map<string, number>()
                    let claimed = 0
                    const usePipeline = async (_options: unknown, build: (pipeline: any) => void): Promise<any> => {
                        const results: [null, number | null][] = []
                        build({
                            incrby: (key: string, by: number) => {
                                counters.set(key, (counters.get(key) ?? 0) + by)
                                claimed += by
                                results.push([null, counters.get(key)!])
                            },
                            expire: () => results.push([null, 1]),
                            eval: (_script: string, _keys: number, key: string, by: number) => {
                                if (counters.has(key)) {
                                    counters.set(key, counters.get(key)! - Number(by))
                                }
                                results.push([null, counters.get(key) ?? null])
                            },
                        })
                        if (when === 'the mask claims are written' && claimed > 0 && !deactivatedTeamIds.length) {
                            await deactivate()
                        }
                        return results
                    }
                    const maskStore = { usePipeline } as unknown as RedisV2
                    const realExecHog = hogExec.execHog
                    const maskingRuns: boolean[] = []
                    const deactivateBeforeRun: Partial<Record<typeof when, number>> = {
                        "the first recipient's masking program waits for the VM": 0,
                        "the second recipient's masking program waits for the VM": 1,
                    }
                    const execHog = jest.spyOn(hogExec, 'execHog').mockImplementation(async (...args) => {
                        if (maskingRuns.length === deactivateBeforeRun[when]) {
                            await deactivate()
                        }
                        const outcome = await realExecHog(...args)
                        maskingRuns.push(outcome.execResult !== undefined)
                        return outcome
                    })
                    Object.assign(consumer, {
                        hogFlowManager: {
                            getHogFlowCheckingPrimaryOnMiss: jest
                                .fn()
                                .mockResolvedValue(
                                    new FixtureHogFlowBuilder()
                                        .withTeamId(team.id)
                                        .withTriggerMasking(HOG_FLOW_MASK_EXAMPLES.everyTime.trigger_masking)
                                        .build()
                                ),
                        },
                        hogFlowBatchPersonQueryService: {
                            getAudienceSnapshotPage: jest.fn().mockResolvedValue({
                                users_affected: ['person-1', 'person-2'],
                                cursor: null,
                                has_more: false,
                            }),
                        },
                        hogMasker: new HogMaskerService(maskStore, maskStore),
                    })

                    try {
                        await runResolverJob(admission)
                    } finally {
                        execHog.mockRestore()
                    }

                    expect({
                        maskingRuns,
                        claimed,
                        stillHeld: [...counters.values()].reduce((sum, value) => sum + value, 0),
                        queued: bulkCreateAndCheckIn.mock.calls.length,
                        canceled: endedAsDeactivated(),
                    }).toEqual({ ...expected, stillHeld: 0, queued: 0, canceled: true })
                }
            )
        })

        it('pages a realtime cohort audience from realtime membership, not the Django audience query', async () => {
            const getMemberPage = jest.fn().mockResolvedValue({
                ids: ['member-1', 'member-2', 'member-3'],
                cursor: 'member-3',
                has_more: false,
            })
            Object.assign(consumer, {
                config: { SITE_URL: 'https://us.posthog.com', BEHAVIORAL_COHORTS_DATABASE_URL: 'postgres://cohorts' },
                realtimeCohortAudience: { getMemberPage },
            })

            await (consumer as any).processOnePage(
                { bulkCreateAndCheckIn, reschedule: jest.fn() },
                { ...state, audienceSnapshot: undefined, realtimeCohort: { id: 42, teamId: 7 } }
            )

            // Membership rows belong to the cohort's own team, which can differ from the workflow's.
            expect(getMemberPage).toHaveBeenCalledWith(7, 42, null)
            expect(triggeredMetrics()).toHaveLength(3)
        })

        it('pages a ready audience snapshot from the stored ids, not the Django audience query', async () => {
            const getAudienceSnapshotPage = jest.fn().mockResolvedValue({
                users_affected: ['person-1', 'person-2', 'person-3'],
                cursor: 'person-3',
                has_more: false,
            })
            Object.assign((consumer as any).hogFlowBatchPersonQueryService, { getAudienceSnapshotPage })

            await (consumer as any).processOnePage(
                { bulkCreateAndCheckIn, reschedule: jest.fn() },
                {
                    ...state,
                    cursor: 'person-0',
                    audienceSnapshot: { waitUntil: '2026-08-11T02:00:00.000Z', ready: true },
                }
            )

            expect(getAudienceSnapshotPage).toHaveBeenCalledWith(team, BATCH_JOB_ID, 'person-0')
            expect(triggeredMetrics()).toHaveLength(3)
        })

        describe('a run the audience limit cuts short', () => {
            const truncatedRuns = (): any[] =>
                queueAppMetrics.mock.calls
                    .flatMap(([metrics]) => metrics)
                    .filter((m) => m.metric_name === 'audience_truncated')

            const runJob = async (jobState: BatchResolverState, job: Record<string, jest.Mock> = {}): Promise<void> => {
                Object.assign((consumer as any).hogFunctionMonitoringService, {
                    flush: jest.fn().mockResolvedValue(undefined),
                })
                await (consumer as any).processResolverJob({
                    id: 'job-truncated',
                    teamId: team.id,
                    functionId: hogFlow.id,
                    parentRunId: BATCH_JOB_ID,
                    cancelRequestedAt: null,
                    state: serializeResolverState(jobState),
                    heartbeat: jest.fn().mockResolvedValue(undefined),
                    bulkCreateAndCheckIn,
                    reschedule: jest.fn().mockResolvedValue(undefined),
                    ...job,
                })
            }

            const oneTruncatedRun = [
                {
                    team_id: team.id,
                    app_source_id: BATCH_JOB_ID,
                    metric_kind: 'other',
                    metric_name: 'audience_truncated',
                    count: 1,
                },
            ]

            beforeEach(() => {
                ;(consumer as any).hogFlowBatchPersonQueryService.getAudienceSnapshotPage.mockResolvedValue({
                    users_affected: ['person-1', 'person-2', 'person-3'],
                    cursor: 'person-3',
                    has_more: true,
                })
            })

            it('counts one truncated run when a page crosses the limit', async () => {
                await runJob({ ...state, maxAudienceSize: 2 })

                expect(truncatedRuns()).toEqual(oneTruncatedRun)
                expect(triggeredMetrics()).toHaveLength(2)
            })

            it('counts nothing when the crossing page does not commit', async () => {
                bulkCreateAndCheckIn.mockRejectedValue(new Error('lock lost'))

                await expect(runJob({ ...state, maxAudienceSize: 2 })).rejects.toThrow('lock lost')

                expect(truncatedRuns()).toEqual([])
            })

            it('counts one truncated run when the run reaches the limit on a page boundary', async () => {
                await runJob({ ...state, cursor: 'person-2', totalEnqueued: 2, pagesProcessed: 1, maxAudienceSize: 2 })

                expect(truncatedRuns()).toEqual(oneTruncatedRun)
            })

            it('counts nothing when ending the run at the limit does not commit', async () => {
                const reschedule = jest.fn().mockRejectedValue(new Error('lock lost'))

                await expect(
                    runJob(
                        { ...state, cursor: 'person-2', totalEnqueued: 2, pagesProcessed: 1, maxAudienceSize: 2 },
                        { reschedule }
                    )
                ).rejects.toThrow('lock lost')

                expect(truncatedRuns()).toEqual([])
            })
        })

        it('counts each enrolled person as a triggered run against the batch job', async () => {
            await processPage()

            const metrics = triggeredMetrics()
            expect(metrics).toHaveLength(2)
            for (const metric of metrics) {
                // Keyed on the batch job, not the workflow — that is where the batch metrics
                // view looks, and the workflow id would silently read as zero runs started.
                expect(metric.app_source_id).toEqual(BATCH_JOB_ID)
                expect(metric.team_id).toEqual(team.id)
                expect(metric.metric_kind).toEqual('other')
                expect(metric.count).toEqual(1)
                // Run-level metrics carry no instance id; a step id here would hide them from the
                // started/in-progress counters, which filter on the empty instance.
                expect(metric.instance_id).toBeUndefined()
            }
        })

        it('records each enrolled person as a running hog_flow invocation so parked runs are listable', async () => {
            await processPage()
            await rowsService.flush()

            const rows = producedRows()
            expect(rows).toHaveLength(2)
            for (const row of rows) {
                // hog_flow, not hog_function: the workflow invocations API only reads rows with
                // this kind, so a misclassified row is invisible even though it was written.
                expect(row.function_kind).toEqual('hog_flow')
                expect(row.function_id).toEqual(hogFlow.id)
                expect(row.parent_run_id).toEqual(BATCH_JOB_ID)
                expect(row.status).toEqual('running')
            }
        })

        it.each([
            ['an ordinary workflow', false, undefined],
            // A recovery path that holds only the workflow id reads this stamp to keep the message out of the snapshot.
            ['a workflow with a protected message step', true, true],
        ])('persists the enqueue time and run stamps for new person runs of %s', async (_name, sensitive, stamp) => {
            // The stamp is written onto the invocation by queueLifecycleRow, so it only lands in
            // cyclotron if that runs before the state is serialized. Out of order, the terminal
            // row written when the run wakes records the wake time and wins the argMax collapse.
            const flow: HogFlow = {
                ...hogFlow,
                actions: [
                    ...hogFlow.actions,
                    {
                        id: 'message',
                        type: 'function_push',
                        config: { template_id: 'template-native-push', sensitive, inputs: {} },
                    } as any,
                ],
            }
            ;(consumer as any).hogFlowManager.getHogFlowCheckingPrimaryOnMiss.mockResolvedValue(flow)
            await processPage()

            const { newJobs } = bulkCreateAndCheckIn.mock.calls[0][0]
            expect(newJobs).toHaveLength(2)
            for (const job of newJobs) {
                const jobState = parseJSON(job.state.toString()).state
                expect(jobState).toMatchObject({
                    firstScheduledAt: expect.any(String),
                    actionStepCount: 0,
                    customerTaskIdempotencyVersion: 1,
                })
                expect(jobState.sensitive).toBe(stamp)
            }
        })

        it('leaves masked runs out of both the triggered count and the invocations list', async () => {
            // A masked run is never enqueued, so counting it as started would strand it in the
            // in-progress figure forever, and its running row would never get a terminal row.
            filterByMasking.mockImplementation((invocations: CyclotronJobInvocationHogFlow[]) => ({
                masked: [invocations[0]],
                notMasked: [invocations[1]],
                release,
            }))

            await processPage()
            await rowsService.flush()

            expect(triggeredMetrics()).toHaveLength(1)
            expect(producedRows()).toHaveLength(1)
        })

        it('drops the queued rows and releases the mask claims when the page fails to commit', async () => {
            // The commit is atomic with the cursor advance, so a failure replays the whole page.
            // Rows left queued here would be written twice.
            bulkCreateAndCheckIn.mockRejectedValue(new Error('postgres is down'))

            await expect(processPage()).rejects.toThrow('postgres is down')
            await rowsService.flush()

            expect(producedRows()).toHaveLength(0)
            expect(release).toHaveBeenCalledTimes(1)
            expect(triggeredMetrics()).toHaveLength(0)
        })

        it('terminates the resolver instead of scheduling another page when the check-in is refused by a cancel', async () => {
            // The engine refuses the page when a cancel flag landed mid-build: nothing
            // committed, so the queued running rows and mask claims must be undone (these
            // children will never run) and the resolver must terminate, not retry.
            bulkCreateAndCheckIn.mockResolvedValue({ newJobIds: [], cancelRequested: true })
            const cancel = jest.fn().mockResolvedValue(undefined)
            const reschedule = jest.fn()
            Object.assign(consumer, {
                hogFunctionMonitoringService: {
                    queueAppMetrics,
                    queueLogs: jest.fn(),
                    flush: jest.fn().mockResolvedValue(undefined),
                },
            })

            await (consumer as any).processOnePage({ bulkCreateAndCheckIn, reschedule, cancel }, state)
            await rowsService.flush()

            expect(producedRows()).toHaveLength(0)
            expect(release).toHaveBeenCalledTimes(1)
            expect(triggeredMetrics()).toHaveLength(0)
            expect(cancel).toHaveBeenCalledTimes(1)
            expect(reschedule).not.toHaveBeenCalled()
        })
    })

    describe('cancel-flagged resolver jobs', () => {
        it('terminates on dequeue without fetching a page, even when the state is unparseable', async () => {
            const getAudienceSnapshotPage = jest.fn()
            const queueLogs = jest.fn()
            const flush = jest.fn().mockResolvedValue(undefined)
            const consumer = Object.create(CdpCyclotronWorkerBatchResolve.prototype)
            Object.assign(consumer, {
                hogFlowBatchPersonQueryService: { getAudienceSnapshotPage },
                hogFunctionMonitoringService: { queueLogs, flush },
            })
            const cancel = jest.fn().mockResolvedValue(undefined)
            const job = {
                id: 'job-1',
                teamId: team.id,
                functionId: hogFlow.id,
                parentRunId: 'batch-job-1',
                cancelRequestedAt: DateTime.now(),
                // Unparseable on purpose: the cancel must not depend on state surviving
                // schema drift across deploys.
                state: Buffer.from('not json'),
                cancel,
            }

            await (consumer as any).processResolverJob(job)

            expect(cancel).toHaveBeenCalledTimes(1)
            expect(getAudienceSnapshotPage).not.toHaveBeenCalled()
            // The stop is visible on the batch run's log stream, keyed by parent run id.
            expect(queueLogs).toHaveBeenCalledTimes(1)
            const [logs] = queueLogs.mock.calls[0]
            expect(logs[0].log_source_id).toEqual('batch-job-1')
            expect(flush).toHaveBeenCalled()
        })
    })

    describe('resolver job lock heartbeats', () => {
        afterEach(() => {
            jest.useRealTimers()
        })

        it.each([false, true])('clears the heartbeat timer (heartbeat fails: %s)', async (heartbeatFails) => {
            jest.useFakeTimers()
            const state: BatchResolverState = {
                batchJobId: 'batch-job-hb',
                teamId: team.id,
                hogFlowId: hogFlow.id,
                cursor: null,
                filters: { properties: [] },
                audienceSnapshot: { waitUntil: '2026-08-11T02:00:00.000Z', requested: true, ready: true },
                maxAudienceSize: 100,
                totalEnqueued: 0,
                pagesProcessed: 0,
                attempts: 0,
                variables: {},
                startedAt: '2026-08-11T00:00:00.000Z',
            }
            // Long enough for two heartbeat ticks, inside the 30s default fetch budget.
            const getAudienceSnapshotPage = jest.fn().mockImplementation(async () => {
                await new Promise<void>((resolve) => {
                    setTimeout(() => resolve(), 25_000)
                })
                return { users_affected: [], cursor: null, has_more: false }
            })
            const consumer = Object.create(CdpCyclotronWorkerBatchResolve.prototype)
            Object.assign(consumer, {
                organizationAdmission: new OrganizationAdmission('off', {} as PostgresRouter),
                config: { SITE_URL: 'https://us.posthog.com' },
                deps: { teamManager: { getTeam: jest.fn().mockResolvedValue(team) } },
                hogFlowManager: { getHogFlowCheckingPrimaryOnMiss: jest.fn().mockResolvedValue(hogFlow) },
                hogFlowBatchPersonQueryService: { getAudienceSnapshotPage },
                hogMasker: {
                    filterByMasking: jest.fn((invocations) => ({
                        masked: [],
                        notMasked: invocations,
                        release: jest.fn().mockResolvedValue(undefined),
                    })),
                },
                hogFunctionMonitoringService: {
                    queueAppMetrics: jest.fn(),
                    queueLogs: jest.fn(),
                    flush: jest.fn().mockResolvedValue(undefined),
                },
                invocationResultsService: {
                    invocationResultsRowsService: { flush: jest.fn().mockResolvedValue(undefined) },
                },
            })
            const heartbeat = heartbeatFails
                ? jest.fn().mockRejectedValue(new Error('Heartbeat unavailable'))
                : jest.fn().mockResolvedValue(undefined)
            const job = {
                id: 'job-heartbeat',
                teamId: team.id,
                functionId: hogFlow.id,
                parentRunId: 'batch-job-hb',
                cancelRequestedAt: null,
                state: serializeResolverState(state),
                heartbeat,
                bulkCreateAndCheckIn: jest.fn().mockResolvedValue({ newJobIds: [] }),
                reschedule: jest.fn().mockResolvedValue(undefined),
                ack: jest.fn().mockResolvedValue(undefined),
                fail: jest.fn().mockResolvedValue(undefined),
            }

            const processPromise = (consumer as any).processResolverJob(job)
            await jest.advanceTimersByTimeAsync(25_000)
            await processPromise

            expect(heartbeat).toHaveBeenCalledTimes(2)
            expect(getAudienceSnapshotPage).toHaveBeenCalledTimes(1)
            expect(job.bulkCreateAndCheckIn).toHaveBeenCalledTimes(1)
            expect(jest.getTimerCount()).toBe(0)
            await jest.advanceTimersByTimeAsync(20_000)
            expect(heartbeat).toHaveBeenCalledTimes(2)
        })
    })
    describe('audience snapshot', () => {
        const buildConsumer = (requestAudienceSnapshot: jest.Mock, queueLogs: jest.Mock): any => {
            const consumer = Object.create(CdpCyclotronWorkerBatchResolve.prototype)
            Object.assign(consumer, {
                organizationAdmission: new OrganizationAdmission('off', {} as PostgresRouter),
                config: { SITE_URL: 'https://us.posthog.com' },
                deps: { teamManager: { getTeam: jest.fn().mockResolvedValue(team) } },
                hogFlowManager: { getHogFlowCheckingPrimaryOnMiss: jest.fn().mockResolvedValue(hogFlow) },
                hogFlowBatchPersonQueryService: { requestAudienceSnapshot },
                hogFunctionMonitoringService: {
                    queueAppMetrics: jest.fn(),
                    queueLogs,
                    flush: jest.fn().mockResolvedValue(undefined),
                },
                invocationResultsService: {
                    invocationResultsRowsService: { flush: jest.fn().mockResolvedValue(undefined) },
                },
            })
            return consumer
        }

        const buildJob = (state: BatchResolverState): any => ({
            id: 'job-snapshot',
            teamId: team.id,
            functionId: hogFlow.id,
            parentRunId: state.batchJobId,
            cancelRequestedAt: null,
            state: serializeResolverState(state),
            heartbeat: jest.fn().mockResolvedValue(undefined),
            bulkCreateAndCheckIn: jest.fn().mockResolvedValue({ newJobIds: [] }),
            reschedule: jest.fn().mockResolvedValue(undefined),
            ack: jest.fn().mockResolvedValue(undefined),
            fail: jest.fn().mockResolvedValue(undefined),
        })

        const waitingState = (waitUntilOffsetMs: number): BatchResolverState => ({
            batchJobId: 'batch-job-snapshot',
            teamId: team.id,
            hogFlowId: hogFlow.id,
            cursor: null,
            filters: { properties: [] },
            dedupeKey: 'email',
            audienceSnapshot: { waitUntil: new Date(Date.now() + waitUntilOffsetMs).toISOString() },
            maxAudienceSize: 100,
            totalEnqueued: 0,
            pagesProcessed: 0,
            attempts: 0,
            variables: {},
            startedAt: '2026-08-11T00:00:00.000Z',
        })

        it("asks Django to resolve the audience with the run's dedupe key and cap, and polls while it resolves", async () => {
            const requestAudienceSnapshot = jest
                .fn()
                .mockResolvedValue({ status: 'resolving', audience_size: null, error: null })
            const consumer = buildConsumer(requestAudienceSnapshot, jest.fn())
            const job = buildJob(waitingState(3600 * 1000))

            await consumer.processResolverJob(job)

            expect(requestAudienceSnapshot).toHaveBeenCalledWith(team, 'batch-job-snapshot', {
                dedupeKey: 'email',
                maxAudienceSize: 100,
            })
            const [{ scheduledAt, state }] = job.reschedule.mock.calls[0]
            expect(scheduledAt.getTime() - Date.now()).toBeGreaterThan(10_000)
            expect(scheduledAt.getTime() - Date.now()).toBeLessThanOrEqual(15_000)
            expect(deserializeResolverState(state).audienceSnapshot?.ready).toBeUndefined()
            // Later polls carry the marker, so only the first dequeue counts as the run starting.
            expect(deserializeResolverState(state).audienceSnapshot?.requested).toBe(true)
        })

        it('starts paging once the stored audience is ready', async () => {
            const requestAudienceSnapshot = jest
                .fn()
                .mockResolvedValue({ status: 'ready', audience_size: 12, error: null })
            const consumer = buildConsumer(requestAudienceSnapshot, jest.fn())
            const job = buildJob(waitingState(3600 * 1000))

            await consumer.processResolverJob(job)

            const [{ scheduledAt, state }] = job.reschedule.mock.calls[0]
            expect(scheduledAt.getTime()).toBeLessThanOrEqual(Date.now())
            expect(deserializeResolverState(state).audienceSnapshot?.ready).toBe(true)
            expect(deserializeResolverState(state).pendingTerminal).toBeUndefined()
        })

        it.each([
            [undefined, []],
            [[], []],
            [['$host'], ['This run left out 1 test account filter that only applies to events, not people: $host']],
            [
                ['$host', '$browser'],
                ['This run left out 2 test account filters that only apply to events, not people: $host, $browser'],
            ],
        ])('names the test account filters a ready audience left out: %j', async (skipped, messages) => {
            const queueLogs = jest.fn()
            const requestAudienceSnapshot = jest.fn().mockResolvedValue({
                status: 'ready',
                audience_size: 12,
                error: null,
                skipped_test_account_filters: skipped,
            })
            const consumer = buildConsumer(requestAudienceSnapshot, queueLogs)

            await consumer.processResolverJob(buildJob(waitingState(3600 * 1000)))

            expect(queueLogs.mock.calls.map(([entries]) => entries[0].message)).toEqual(messages)
        })

        it.each([
            [
                'Django could not resolve it',
                { status: 'failed', audience_size: null, error: 'Audience query timed out after 20 minutes.' },
                3600 * 1000,
                'Batch resolver failed: Audience query timed out after 20 minutes.',
            ],
            [
                'it is still resolving at the deadline',
                { status: 'resolving', audience_size: null, error: null },
                -1000,
                "Batch resolver failed: the audience didn't finish resolving in time",
            ],
        ])('fails the run with a reason the customer can act on when %s', async (_name, response, offset, message) => {
            const queueLogs = jest.fn()
            const consumer = buildConsumer(jest.fn().mockResolvedValue(response), queueLogs)
            const job = buildJob(waitingState(offset))

            await consumer.processResolverJob(job)

            const [{ state }] = job.reschedule.mock.calls[0]
            expect(deserializeResolverState(state).pendingTerminal).toEqual('failed')
            expect(queueLogs.mock.calls[0][0][0].message).toContain(message)
        })

        it('retries a snapshot request Django did not answer, like a page fetch', async () => {
            const consumer = buildConsumer(jest.fn().mockRejectedValue(new Error('network down')), jest.fn())
            const job = buildJob(waitingState(3600 * 1000))

            await consumer.processResolverJob(job)

            const [{ state }] = job.reschedule.mock.calls[0]
            expect(deserializeResolverState(state).attempts).toEqual(1)
            expect(deserializeResolverState(state).pendingTerminal).toBeUndefined()
        })
    })

    describe('permanent audience fetch failure', () => {
        const buildConsumer = (getAudienceSnapshotPage: jest.Mock, queueLogs: jest.Mock): any => {
            const consumer = Object.create(CdpCyclotronWorkerBatchResolve.prototype)
            Object.assign(consumer, {
                organizationAdmission: new OrganizationAdmission('off', {} as PostgresRouter),
                config: { SITE_URL: 'https://us.posthog.com' },
                deps: { teamManager: { getTeam: jest.fn().mockResolvedValue(team) } },
                hogFlowManager: { getHogFlowCheckingPrimaryOnMiss: jest.fn().mockResolvedValue(hogFlow) },
                hogFlowBatchPersonQueryService: { getAudienceSnapshotPage },
                hogFunctionMonitoringService: {
                    queueAppMetrics: jest.fn(),
                    queueLogs,
                    flush: jest.fn().mockResolvedValue(undefined),
                },
                invocationResultsService: {
                    invocationResultsRowsService: { flush: jest.fn().mockResolvedValue(undefined) },
                },
            })
            return consumer
        }

        const buildJob = (state: BatchResolverState): any => ({
            id: 'job-last-attempt',
            teamId: team.id,
            functionId: hogFlow.id,
            parentRunId: state.batchJobId,
            cancelRequestedAt: null,
            state: serializeResolverState(state),
            heartbeat: jest.fn().mockResolvedValue(undefined),
            bulkCreateAndCheckIn: jest.fn().mockResolvedValue({ newJobIds: [] }),
            reschedule: jest.fn().mockResolvedValue(undefined),
            ack: jest.fn().mockResolvedValue(undefined),
            fail: jest.fn().mockResolvedValue(undefined),
        })

        // One attempt short of the cap, so the failure in each case is the permanent one.
        const lastAttemptState = (): BatchResolverState => ({
            batchJobId: 'batch-job-fail',
            teamId: team.id,
            hogFlowId: hogFlow.id,
            cursor: null,
            filters: { properties: [] },
            audienceSnapshot: { waitUntil: '2026-08-11T02:00:00.000Z', requested: true, ready: true },
            maxAudienceSize: 100,
            totalEnqueued: 0,
            pagesProcessed: 0,
            attempts: MAX_RESOLVER_ATTEMPTS - 1,
            variables: {},
            startedAt: '2026-08-11T00:00:00.000Z',
        })

        it.each([
            ['before its deadline parks it again without reading members', 3600 * 1000, false],
            ['at its deadline fails the run', -1000, true],
        ])('a realtime cohort resolver woken %s', async (_name, untilOffsetMs, fails) => {
            const getAudienceSnapshotPage = jest.fn()
            const queueLogs = jest.fn()
            const consumer = buildConsumer(getAudienceSnapshotPage, queueLogs)
            const waitUntil = new Date(Date.now() + untilOffsetMs).toISOString()
            const job = buildJob({
                ...lastAttemptState(),
                attempts: 0,
                audienceSnapshot: undefined,
                realtimeCohort: { id: 7, teamId: team.id, waitUntil },
            })

            await consumer.processResolverJob(job)

            expect(getAudienceSnapshotPage).not.toHaveBeenCalled()
            const [{ scheduledAt, state }] = job.reschedule.mock.calls[0]
            if (fails) {
                expect(deserializeResolverState(state).pendingTerminal).toEqual('failed')
                expect(queueLogs.mock.calls[0][0][0].message).toContain("didn't finish calculating")
            } else {
                expect(scheduledAt.toISOString()).toEqual(waitUntil)
                expect(state).toBeUndefined()
            }
        })

        it('tells the customer what to change when the audience query timed out', async () => {
            const queueLogs = jest.fn()
            const consumer = buildConsumer(
                jest.fn().mockRejectedValue(new AudienceFetchTimeoutError('audience_snapshot_page', 30_000)),
                queueLogs
            )
            const job = buildJob(lastAttemptState())

            await consumer.processResolverJob(job)

            expect(queueLogs).toHaveBeenCalledWith(
                [
                    expect.objectContaining({
                        message:
                            'Batch resolver failed: Audience query timed out after 30s on the last of ' +
                            `${MAX_RESOLVER_ATTEMPTS} attempts. Use fewer or simpler audience filters, or a smaller audience.`,
                    }),
                ],
                'hog_flow'
            )
        })

        it('fails a realtime cohort run at once when the resolver has no behavioral cohorts database', async () => {
            // Without its own URL the router reads the main database, so retrying would never succeed.
            const queueLogs = jest.fn()
            const getAudienceSnapshotPage = jest.fn()
            const consumer = buildConsumer(getAudienceSnapshotPage, queueLogs)
            const job = buildJob({
                ...lastAttemptState(),
                attempts: 0,
                audienceSnapshot: undefined,
                realtimeCohort: { id: 42, teamId: team.id },
            })

            await consumer.processResolverJob(job)

            expect(getAudienceSnapshotPage).not.toHaveBeenCalled()
            expect(queueLogs).toHaveBeenCalledWith(
                [
                    expect.objectContaining({
                        message:
                            "Batch resolver failed: Sending to a real-time cohort isn't available here yet. Use a different audience.",
                    }),
                ],
                'hog_flow'
            )
        })

        it('refuses a run over the workflows billing limit with a reason the customer can act on', async () => {
            const getAudienceSnapshotPage = jest.fn()
            const queueLogs = jest.fn()
            const consumer = buildConsumer(getAudienceSnapshotPage, queueLogs)
            Object.assign(consumer, {
                deps: {
                    teamManager: { getTeam: jest.fn().mockResolvedValue(team) },
                    quotaLimiting: { isTeamQuotaLimited: jest.fn().mockResolvedValue(true) },
                },
                hogFlowManager: {
                    getHogFlowCheckingPrimaryOnMiss: jest
                        .fn()
                        .mockResolvedValue({ ...hogFlow, billable_action_types: ['function_email'] }),
                },
                hogFunctionMonitoringService: {
                    queueAppMetric: jest.fn(),
                    queueAppMetrics: jest.fn(),
                    queueLogs,
                    flush: jest.fn().mockResolvedValue(undefined),
                },
                workflowsActivationReporter: { report: jest.fn() },
            })
            const job = buildJob({ ...lastAttemptState(), attempts: 0 })

            await consumer.processResolverJob(job)

            expect(getAudienceSnapshotPage).not.toHaveBeenCalled()
            expect(queueLogs).toHaveBeenCalledWith(
                [
                    expect.objectContaining({
                        message:
                            'Batch resolver failed: this project is over its workflows billing limit, so nobody was enrolled in this run. Raise the limit in billing, then start the run again.',
                    }),
                ],
                'hog_flow'
            )
            const { state } = job.reschedule.mock.calls[0][0]
            expect(deserializeResolverState(state).terminalReason).toEqual('quota_limited')
        })

        it.each([
            [0, 'This run has no stored audience. Start the run again.'],
            [
                2,
                'This run has no stored audience, so it stopped after enrolling 2 people. Starting it again can send to them a second time.',
            ],
        ])(
            'fails a person audience run queued without a stored audience, %i already enrolled, instead of querying it page by page',
            async (totalEnqueued, message) => {
                const getAudienceSnapshotPage = jest.fn()
                const queueLogs = jest.fn()
                const consumer = buildConsumer(getAudienceSnapshotPage, queueLogs)
                const job = buildJob({ ...lastAttemptState(), attempts: 0, totalEnqueued, audienceSnapshot: undefined })

                await consumer.processResolverJob(job)

                expect(getAudienceSnapshotPage).not.toHaveBeenCalled()
                expect(job.bulkCreateAndCheckIn).not.toHaveBeenCalled()
                expect(queueLogs).toHaveBeenCalledWith(
                    [
                        expect.objectContaining({
                            message: `Batch resolver failed: ${message}`,
                        }),
                    ],
                    'hog_flow'
                )
                const { state } = job.reschedule.mock.calls[0][0]
                expect(deserializeResolverState(state).terminalReason).toEqual('audience_query_failed')
            }
        )

        it('keeps the generic reason for a failure that is not a timeout', async () => {
            const queueLogs = jest.fn()
            const consumer = buildConsumer(jest.fn().mockRejectedValue(new Error('network down')), queueLogs)
            const job = buildJob(lastAttemptState())

            await consumer.processResolverJob(job)

            expect(queueLogs).toHaveBeenCalledWith(
                [
                    expect.objectContaining({
                        message: `Batch resolver failed: Audience fetch failed permanently after ${MAX_RESOLVER_ATTEMPTS} attempts`,
                    }),
                ],
                'hog_flow'
            )
        })
    })
})
