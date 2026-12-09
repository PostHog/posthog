import '../../../tests/helpers/mocks/consumer.mock'
import { createMockJobQueue } from '../../../tests/helpers/mocks/job-queue.mock'
import { mockProducerObserver } from '../../../tests/helpers/mocks/producer.mock'

import { Counter, register } from 'prom-client'

import { HogFlow } from '~/cdp/schema/hogflow'
import { GroupReadRepository } from '~/common/groups/repositories/group-repository.interface'
import { DependencyUnavailableError } from '~/common/utils/db/error'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresUse } from '~/common/utils/db/postgres'
import { waitForExpect } from '~/tests/helpers/expectations'

import { createCdpConsumerDeps } from '../../../tests/helpers/cdp'
import {
    createOrganization,
    createTeam,
    createTestTeamFixture,
    getTeam,
    updateOrganizationAvailableFeatures,
} from '../../../tests/helpers/sql'
import { Hub, RawClickHouseEvent, Team } from '../../types'
import { FixtureHogFlowBuilder } from '../_tests/builders/hogflow.builder'
import {
    HOG_EXAMPLES,
    HOG_FILTERS_EXAMPLES,
    HOG_FLOW_MASK_EXAMPLES,
    HOG_INPUTS_EXAMPLES,
    HOG_MASK_EXAMPLES,
} from '../_tests/examples'
import {
    insertHogFunction as _insertHogFunction,
    createHogExecutionGlobals,
    createIncomingEvent,
    createKafkaMessage,
} from '../_tests/fixtures'
import { insertHogFlow as _insertHogFlow } from '../_tests/fixtures-hogflows'
import { GroupsManagerService } from '../services/managers/groups-manager.service'
import { HogWatcherState } from '../services/monitoring/hog-watcher.service'
import { HogFunctionInvocationGlobals, HogFunctionType } from '../types'
import { currentRuntimeContractHash } from '../utils/filter-runtime'
import { CdpEventsConsumer } from './cdp-events.consumer'
import { counterEventNameSource, counterUnmatchedEventName, counterUnmatchedEventNameInvoked } from './metrics'

jest.setTimeout(1000)

describe('CdpEventsConsumer', () => {
    let processor: CdpEventsConsumer
    let hub: Hub
    let team: Team
    let team2: Team
    let mockQueueInvocations: jest.MockedFunction<any>

    const insertHogFunction = async (hogFunction: Partial<HogFunctionType>) => {
        const teamId = hogFunction.team_id ?? team.id
        const item = await _insertHogFunction(hub.postgres, teamId, {
            ...hogFunction,
            type: 'destination',
        })
        // Trigger the reload that django would do
        processor['hogFunctionManager']['onHogFunctionsReloaded'](teamId, [item.id])
        return item
    }

    const handleBatch = async (messages: any[]): Promise<void> => {
        const connect = processor['kafkaConsumer'].connect as jest.Mock
        const { backgroundTask } = await connect.mock.calls[0][0](messages)
        await backgroundTask
    }

    const lookupSpies = [
        { lookup: 'team', spy: () => jest.spyOn(processor['deps'].teamManager, 'getTeam') },
        { lookup: 'hog function', spy: () => jest.spyOn(processor['hogFunctionManager'], 'getHogFunctionsForTeam') },
        { lookup: 'hog flow', spy: () => jest.spyOn(processor['hogFlowManager'], 'getHogFlowsForTeam') },
    ]

    beforeEach(async () => {
        hub = await createHub()
        const fixture = await createTestTeamFixture(hub.postgres)
        team = fixture.team
        await updateOrganizationAvailableFeatures(hub.postgres, fixture.organizationId, [
            { key: 'data_pipelines', name: 'Data Pipelines' },
        ])

        // Create second organization without data_pipelines for testing quota limiting
        const otherOrganizationId = await createOrganization(hub.postgres)
        const team2Id = await createTeam(hub.postgres, otherOrganizationId)
        team2 = (await getTeam(hub.postgres, team2Id))! // This team does NOT have data_pipelines

        // Set up default quota limiting mock - not limited by default
        jest.spyOn(hub.quotaLimiting, 'isTeamQuotaLimited').mockResolvedValue(false)

        const mockJobQueue = createMockJobQueue()

        processor = new CdpEventsConsumer(hub, createCdpConsumerDeps(hub), {
            hogQueue: mockJobQueue,
            hogflowQueue: mockJobQueue,
        })

        mockQueueInvocations = mockJobQueue.queueInvocations

        await processor.start()
    })

    afterEach(async () => {
        jest.setTimeout(10000)
        await processor.stop()
        await closeHub(hub)
    })

    afterAll(() => {
        jest.useRealTimers()
    })

    describe('team filtering', () => {
        it('should not parse events for teams without hog functions', async () => {
            await insertHogFunction({
                team_id: team.id,
                ...HOG_EXAMPLES.simple_fetch,
                ...HOG_INPUTS_EXAMPLES.simple_fetch,
                ...HOG_FILTERS_EXAMPLES.no_filters,
            })

            const events = [
                createKafkaMessage(createIncomingEvent(team.id, {})),
                createKafkaMessage(createIncomingEvent(team2.id, {})),
            ]
            const invocations = await processor._parseKafkaBatch(events)
            expect(invocations).toHaveLength(1)
            expect(invocations[0].project.id).toBe(team.id)

            await insertHogFunction({
                team_id: team2.id,
                ...HOG_EXAMPLES.simple_fetch,
                ...HOG_INPUTS_EXAMPLES.simple_fetch,
                ...HOG_FILTERS_EXAMPLES.no_filters,
            })

            const invocations2 = await processor._parseKafkaBatch(events)
            expect(invocations2).toHaveLength(2)
        })
    })

    describe('lookup failures', () => {
        beforeEach(async () => {
            await insertHogFunction({
                team_id: team.id,
                ...HOG_EXAMPLES.simple_fetch,
                ...HOG_INPUTS_EXAMPLES.simple_fetch,
                ...HOG_FILTERS_EXAMPLES.no_filters,
            })
        })

        it.each(
            lookupSpies.flatMap(({ lookup, spy }) => [
                {
                    lookup,
                    kind: 'a retriable error',
                    dlqEnabled: true,
                    spy,
                    lookupError: new DependencyUnavailableError('connection reset', 'Postgres', new Error('reset')),
                },
                {
                    lookup,
                    kind: 'a non-retriable error with the dead-letter topic off',
                    dlqEnabled: false,
                    spy,
                    lookupError: new Error('column "bytecode" does not exist'),
                },
            ])
        )(
            'fails the batch when the $lookup lookup throws $kind, and queues the event when the batch is read again',
            async ({ spy, dlqEnabled, lookupError }) => {
                hub.CDP_DLQ_ENABLED = dlqEnabled
                spy().mockRejectedValueOnce(lookupError)
                const messages = [createKafkaMessage(createIncomingEvent(team.id, {}))]

                await expect(handleBatch(messages)).rejects.toBe(lookupError)
                expect(mockQueueInvocations).not.toHaveBeenCalled()

                await handleBatch(messages)
                expect(mockQueueInvocations).toHaveBeenCalledWith([expect.objectContaining({ teamId: team.id })])
            }
        )

        it('fails the batch only once a hog flow lookup that hangs while the team lookup fails has settled', async () => {
            const teamError = new DependencyUnavailableError('query_wait_timeout', 'Postgres', new Error('timeout'))
            jest.spyOn(processor['deps'].teamManager, 'getTeam').mockRejectedValueOnce(teamError)
            let releaseHogFlows: () => void = () => {}
            const hogFlowLookup = jest
                .spyOn(processor['hogFlowManager'], 'getHogFlowsForTeam')
                .mockImplementationOnce(() => new Promise((resolve) => (releaseHogFlows = () => resolve([]))))
            let settled = false
            const batch = handleBatch([createKafkaMessage(createIncomingEvent(team.id, {}))]).finally(() => {
                settled = true
            })

            await waitForExpect(() => expect(hogFlowLookup).toHaveBeenCalled())
            await new Promise((resolve) => setImmediate(resolve))
            expect(settled).toBe(false)

            releaseHogFlows()
            await expect(batch).rejects.toBe(teamError)
        })
    })

    describe('general event processing', () => {
        describe('common processing', () => {
            let fnFetchNoFilters: HogFunctionType
            let fnPrinterPageviewFilters: HogFunctionType
            let globals: HogFunctionInvocationGlobals

            beforeEach(async () => {
                fnFetchNoFilters = await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                })

                fnPrinterPageviewFilters = await insertHogFunction({
                    ...HOG_EXAMPLES.input_printer,
                    ...HOG_INPUTS_EXAMPLES.secret_inputs,
                    ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                })

                globals = createHogExecutionGlobals({
                    project: {
                        id: team.id,
                    } as any,
                    event: {
                        uuid: 'b3a1fe86-b10c-43cc-acaf-d208977608d0',
                        event: '$pageview',
                        properties: {
                            $current_url: 'https://posthog.com',
                            $lib_version: '1.0.0',
                        },
                    } as any,
                })
            })

            const matchInvocation = (hogFunction: HogFunctionType, globals: HogFunctionInvocationGlobals) => {
                return {
                    hogFunction: {
                        id: hogFunction.id,
                    },
                    state: {
                        globals: {
                            event: globals.event,
                        },
                    },
                }
            }

            it('should process events', async () => {
                const { invocations } = await processor.processBatch([globals])

                expect(invocations).toHaveLength(2)
                expect(invocations).toMatchObject([
                    matchInvocation(fnFetchNoFilters, globals),
                    matchInvocation(fnPrinterPageviewFilters, globals),
                ])

                // Verify Cyclotron jobs
                expect(mockQueueInvocations).toHaveBeenCalledWith(invocations)
            })

            it('should log correct metrics', async () => {
                const { invocations } = await processor.processBatch([globals])

                expect(invocations).toHaveLength(2)
                expect(invocations).toMatchObject([
                    matchInvocation(fnFetchNoFilters, globals),
                    matchInvocation(fnPrinterPageviewFilters, globals),
                ])

                expect(mockQueueInvocations).toHaveBeenCalledWith(invocations)

                const metrics = mockProducerObserver.getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')

                // Check triggered metrics (one per destination)
                const triggeredMetrics = metrics.filter((m: any) => m.value.metric_name === 'triggered')
                expect(triggeredMetrics).toHaveLength(2)
                expect(triggeredMetrics).toEqual(
                    expect.arrayContaining([
                        expect.objectContaining({
                            value: expect.objectContaining({
                                app_source: 'hog_function',
                                app_source_id: fnFetchNoFilters.id,
                                metric_name: 'triggered',
                            }),
                        }),
                        expect.objectContaining({
                            value: expect.objectContaining({
                                app_source: 'hog_function',
                                app_source_id: fnPrinterPageviewFilters.id,
                                metric_name: 'triggered',
                            }),
                        }),
                    ])
                )

                // Billing is per-event, not per-destination: 1 event → 2 destinations = 1 billable_invocation
                {
                    const billingMetrics = metrics.filter((m: any) => m.value.metric_name === 'billable_invocation')
                    expect(billingMetrics).toHaveLength(1)
                    expect(billingMetrics[0].value).toMatchObject({
                        app_source: 'hog_function',
                        app_source_id: '_event_trigger',
                        instance_id: globals.event.uuid,
                        metric_kind: 'billing',
                        metric_name: 'billable_invocation',
                        team_id: team.id,
                    })
                }
            })

            it.each<[string, boolean | null, number, boolean]>([
                ['off', false, 0, true],
                ['shadow', false, 1, true],
                ['shadow', true, 0, true],
                ['shadow', null, 0, true],
                ['enforce', false, 1, false],
                ['enforce', true, 0, true],
                ['enforce', null, 0, true],
            ])(
                'in %s mode, for an organization with is_active %s, counts %s per trigger stage and creates invocations: %s',
                async (mode, isActive, counted, createsInvocations) => {
                    const hogFlow = await _insertHogFlow(
                        hub.postgres,
                        new FixtureHogFlowBuilder()
                            .withTeamId(team.id)
                            .withStatus('active')
                            .withSimpleWorkflow()
                            .build()
                    )
                    await hub.postgres.query(
                        PostgresUse.COMMON_WRITE,
                        'UPDATE posthog_organization SET is_active = $1 WHERE id = $2',
                        [isActive, team.organization_id],
                        'setOrganizationActive'
                    )
                    const deactivatedWorkCounts = async (): Promise<Record<string, number>> => {
                        const values = (
                            await register.getSingleMetric('cdp_deactivated_organization_work_total')?.get()
                        )?.values
                        const countOf = (stage: string): number =>
                            values?.find((v) => v.labels.stage === stage)?.value ?? 0
                        return {
                            hog_function_trigger: countOf('hog_function_trigger'),
                            hog_flow_trigger: countOf('hog_flow_trigger'),
                        }
                    }
                    const countsBefore = await deactivatedWorkCounts()
                    const jobQueue = createMockJobQueue()
                    const consumer = new CdpEventsConsumer(
                        { ...hub, CDP_DEACTIVATED_ORGANIZATIONS_MODE: mode },
                        createCdpConsumerDeps(hub),
                        { hogQueue: jobQueue, hogflowQueue: jobQueue }
                    )

                    await consumer.organizationAdmission.refreshSnapshot()
                    const { invocations } = await consumer.processBatch([globals])
                    await consumer.organizationAdmission.settled()

                    expect(invocations.map((x) => x.functionId).sort()).toEqual(
                        createsInvocations ? [fnFetchNoFilters.id, fnPrinterPageviewFilters.id, hogFlow.id].sort() : []
                    )
                    const countsAfter = await deactivatedWorkCounts()
                    expect({
                        hog_function_trigger: countsAfter.hog_function_trigger - countsBefore.hog_function_trigger,
                        hog_flow_trigger: countsAfter.hog_flow_trigger - countsBefore.hog_flow_trigger,
                    }).toEqual({ hog_function_trigger: counted, hog_flow_trigger: counted })
                }
            )

            it("should filter out functions that don't match the filter", async () => {
                globals.event.properties.$current_url = 'https://nomatch.com'

                const { invocations } = await processor.processBatch([globals])

                expect(invocations).toHaveLength(1)
                expect(invocations).toMatchObject([matchInvocation(fnFetchNoFilters, globals)])

                // Verify only one Cyclotron job is created (for fnFetchNoFilters)
                expect(mockQueueInvocations).toHaveBeenCalledWith(invocations)

                // Still verify the metric for the filtered function
                expect(
                    mockProducerObserver.getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
                ).toMatchObject([
                    {
                        key: null,
                        topic: 'clickhouse_app_metrics2_test',
                        value: {
                            app_source: 'hog_function',
                            app_source_id: fnPrinterPageviewFilters.id,
                            count: 1,
                            metric_kind: 'other',
                            metric_name: 'filtered',
                            team_id: team.id,
                            timestamp: expect.any(String),
                        },
                    },
                    {
                        key: null,
                        topic: 'clickhouse_app_metrics2_test',
                        value: {
                            app_source: 'hog_function',
                            app_source_id: fnFetchNoFilters.id,
                            count: 1,
                            metric_kind: 'other',
                            metric_name: 'triggered',
                            team_id: team.id,
                            timestamp: expect.any(String),
                        },
                    },
                    // Billing is per-event: 1 event → 1 destination = 1 billable_invocation
                    {
                        key: null,
                        topic: 'clickhouse_app_metrics2_test',
                        value: {
                            app_source: 'hog_function',
                            app_source_id: '_event_trigger',
                            instance_id: globals.event.uuid,
                            count: 1,
                            metric_kind: 'billing',
                            metric_name: 'billable_invocation',
                            team_id: team.id,
                            timestamp: expect.any(String),
                        },
                    },
                ])
            })

            it('should filter out functions that are disabled', async () => {
                await processor.hogWatcher.forceStateChange(fnFetchNoFilters, HogWatcherState.disabled)
                await processor.hogWatcher.forceStateChange(fnPrinterPageviewFilters, HogWatcherState.disabled)

                const { invocations } = await processor.processBatch([globals])

                expect(invocations).toHaveLength(0)
                expect(mockProducerObserver.produceSpy).toHaveBeenCalledTimes(2)

                expect(mockProducerObserver.getProducedKafkaMessages()).toMatchObject([
                    {
                        topic: 'clickhouse_app_metrics2_test',
                        value: {
                            app_source: 'hog_function',
                            app_source_id: fnFetchNoFilters.id,
                            count: 1,
                            metric_kind: 'failure',
                            metric_name: 'disabled_permanently',
                            team_id: team.id,
                        },
                    },
                    {
                        topic: 'clickhouse_app_metrics2_test',
                        value: {
                            app_source: 'hog_function',
                            app_source_id: fnPrinterPageviewFilters.id,
                            count: 1,
                            metric_kind: 'failure',
                            metric_name: 'disabled_permanently',
                            team_id: team.id,
                        },
                    },
                ])
            })

            {
                it('should bill once per event, not per destination (multiple events)', async () => {
                    // Create a second event with different UUID
                    const globals2 = createHogExecutionGlobals({
                        project: {
                            id: team.id,
                        } as any,
                        event: {
                            uuid: 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
                            event: '$pageview',
                            properties: {
                                $current_url: 'https://posthog.com',
                                $lib_version: '1.0.0',
                            },
                        } as any,
                    })

                    // Process both events - each should trigger both destinations
                    const { invocations } = await processor.processBatch([globals, globals2])

                    // 2 events × 2 destinations = 4 invocations
                    expect(invocations).toHaveLength(4)

                    const billingMetrics = mockProducerObserver
                        .getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
                        .filter((m: any) => m.value.metric_name === 'billable_invocation')

                    // 2 events = 2 billable_invocations (not 4)
                    expect(billingMetrics).toHaveLength(2)

                    // Each billing metric should have app_source_id='_event_trigger' and unique event UUID
                    expect(billingMetrics).toEqual(
                        expect.arrayContaining([
                            expect.objectContaining({
                                value: expect.objectContaining({
                                    app_source_id: '_event_trigger',
                                    instance_id: globals.event.uuid,
                                    metric_name: 'billable_invocation',
                                }),
                            }),
                            expect.objectContaining({
                                value: expect.objectContaining({
                                    app_source_id: '_event_trigger',
                                    instance_id: globals2.event.uuid,
                                    metric_name: 'billable_invocation',
                                }),
                            }),
                        ])
                    )
                })
            }
        })

        describe('quota limiting', () => {
            let fnFetchNoFilters: HogFunctionType
            let fnPrinterPageviewFilters: HogFunctionType
            let globals: HogFunctionInvocationGlobals

            beforeEach(async () => {
                // Create functions for team2 (no data_pipelines feature)
                fnFetchNoFilters = await insertHogFunction({
                    team_id: team2.id,
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                })

                fnPrinterPageviewFilters = await insertHogFunction({
                    team_id: team2.id,
                    ...HOG_EXAMPLES.input_printer,
                    ...HOG_INPUTS_EXAMPLES.secret_inputs,
                    ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                })

                // Globals for team2 (without data_pipelines)
                globals = createHogExecutionGlobals({
                    project: {
                        id: team2.id,
                    } as any,
                    event: {
                        uuid: 'b3a1fe86-b10c-43cc-acaf-d208977608d0',
                        event: '$pageview',
                        properties: {
                            $current_url: 'https://posthog.com',
                            $lib_version: '1.0.0',
                        },
                    } as any,
                })
            })

            it('should filter out functions when team is quota limited', async () => {
                // Mock quota limiting to return true for team2 (which doesn't have data_pipelines)
                jest.mocked(hub.quotaLimiting.isTeamQuotaLimited).mockClear()
                jest.mocked(hub.quotaLimiting.isTeamQuotaLimited).mockResolvedValue(true)

                const { invocations } = await processor.processBatch([globals])

                expect(hub.quotaLimiting.isTeamQuotaLimited).toHaveBeenCalledWith(team2.id, 'cdp_trigger_events')

                // Now check invocations length - should be 0 because team2 is quota limited and has no legacy addon
                expect(invocations).toHaveLength(0)

                // Check that quota_limited metrics were produced
                const metrics = mockProducerObserver.getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
                expect(metrics).toEqual(
                    expect.arrayContaining([
                        expect.objectContaining({
                            topic: 'clickhouse_app_metrics2_test',
                            value: expect.objectContaining({
                                app_source: 'hog_function',
                                app_source_id: fnFetchNoFilters.id,
                                count: 1,
                                metric_kind: 'failure',
                                metric_name: 'quota_limited',
                                team_id: team2.id,
                            }),
                        }),
                        expect.objectContaining({
                            topic: 'clickhouse_app_metrics2_test',
                            value: expect.objectContaining({
                                app_source: 'hog_function',
                                app_source_id: fnPrinterPageviewFilters.id,
                                count: 1,
                                metric_kind: 'failure',
                                metric_name: 'quota_limited',
                                team_id: team2.id,
                            }),
                        }),
                    ])
                )
            })

            it('should not filter out functions when team is not quota limited', async () => {
                // Mock quota limiting to return false for team2
                jest.mocked(hub.quotaLimiting.isTeamQuotaLimited).mockClear()
                jest.mocked(hub.quotaLimiting.isTeamQuotaLimited).mockResolvedValue(false)

                const { invocations } = await processor.processBatch([globals])

                expect(invocations).toHaveLength(2)
                expect(hub.quotaLimiting.isTeamQuotaLimited).toHaveBeenCalledWith(team2.id, 'cdp_trigger_events')

                // Check that triggered metrics were produced instead
                const metrics = mockProducerObserver.getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
                expect(metrics).toEqual(
                    expect.arrayContaining([
                        expect.objectContaining({
                            topic: 'clickhouse_app_metrics2_test',
                            value: expect.objectContaining({
                                app_source: 'hog_function',
                                app_source_id: fnFetchNoFilters.id,
                                count: 1,
                                metric_kind: 'other',
                                metric_name: 'triggered',
                                team_id: team2.id,
                            }),
                        }),
                        expect.objectContaining({
                            topic: 'clickhouse_app_metrics2_test',
                            value: expect.objectContaining({
                                app_source: 'hog_function',
                                app_source_id: fnPrinterPageviewFilters.id,
                                count: 1,
                                metric_kind: 'other',
                                metric_name: 'triggered',
                                team_id: team2.id,
                            }),
                        }),
                    ])
                )
            })
        })

        describe('filtering errors', () => {
            let globals: HogFunctionInvocationGlobals

            beforeEach(() => {
                globals = createHogExecutionGlobals({
                    project: {
                        id: team.id,
                    } as any,
                    event: {
                        uuid: 'b3a1fe86-b10c-43cc-acaf-d208977608d0',
                        event: '$pageview',
                        properties: {
                            $current_url: 'https://posthog.com',
                            $lib_version: '1.0.0',
                        },
                    } as any,
                })
            })

            it.each([
                [
                    'broken bytecode',
                    HOG_FILTERS_EXAMPLES.broken_filters.filters,
                    'Invalid HogQL bytecode, stack is empty, can not pop',
                ],
                [
                    'a null event filter',
                    { ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters, events: [null] },
                    "Cannot read properties of null (reading 'type')",
                ],
            ])('should filter out functions that error while filtering, with %s', async (_, filters, error) => {
                const erroringFunction = await insertHogFunction({
                    ...HOG_EXAMPLES.input_printer,
                    ...HOG_INPUTS_EXAMPLES.secret_inputs,
                    filters: filters as any,
                })
                await processor.processBatch([globals])
                expect(mockProducerObserver.getProducedKafkaMessages()).toMatchObject([
                    {
                        key: null,
                        topic: 'clickhouse_app_metrics2_test',
                        value: {
                            app_source: 'hog_function',
                            app_source_id: erroringFunction.id,
                            count: 1,
                            metric_kind: 'other',
                            metric_name: 'filtering_failed',
                            team_id: team.id,
                            timestamp: expect.any(String),
                        },
                    },
                    {
                        topic: 'log_entries_test',
                        value: {
                            message: `Error filtering event b3a1fe86-b10c-43cc-acaf-d208977608d0: ${error}`,
                        },
                    },
                ])
            })
        })

        describe('dead letter queue', () => {
            beforeEach(() => {
                hub.CDP_DLQ_ENABLED = true
            })

            it('parks each event whose filter throws with its own bytes, naming only the function that failed', async () => {
                const erroringFunction = await insertHogFunction({
                    ...HOG_EXAMPLES.input_printer,
                    ...HOG_INPUTS_EXAMPLES.secret_inputs,
                    ...HOG_FILTERS_EXAMPLES.broken_filters,
                })
                const healthyFunction = await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                })
                const events = [createIncomingEvent(team.id, {}), createIncomingEvent(team.id, {})]

                await handleBatch(events.map((event, index) => createKafkaMessage(event, { offset: 10 + index })))

                // Two events, so a failure traced back to the wrong message parks the other event's bytes.
                const parked = mockProducerObserver.getProducedKafkaMessagesForTopic('cdp_events_dlq_test')
                expect(parked).toHaveLength(2)
                for (const [index, event] of events.entries()) {
                    const record = parked.find((message) => message.value?.uuid === event.uuid)
                    expect(record?.headers).toMatchObject({
                        dlq_step: 'filter',
                        dlq_team_id: String(team.id),
                        dlq_offset: String(10 + index),
                        dlq_hog_function_ids: erroringFunction.id,
                        dlq_class: 'drift',
                    })
                }
                const queued = mockQueueInvocations.mock.calls.flatMap(([invocations]: [any[]]) => invocations)
                expect(queued.map((invocation: any) => invocation.functionId)).toEqual([
                    healthyFunction.id,
                    healthyFunction.id,
                ])
            })

            it('queues nothing when the batch is abandoned because parking refused', async () => {
                // A refusal that leaves invocations queued delivers them again on the reprocess.
                jest.spyOn(processor['deadLetterService'], 'produceForBatch').mockRejectedValue(new Error('topic gone'))
                await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                })

                await expect(handleBatch([createKafkaMessage(createIncomingEvent(team.id, {}))])).rejects.toThrow(
                    'topic gone'
                )

                expect(mockQueueInvocations).not.toHaveBeenCalled()
            })

            it("parks nothing when the failure is the owner's to fix", async () => {
                // An unstamped throw cannot be attributed, so it is the owner's until the backfill runs.
                await insertHogFunction({
                    ...HOG_EXAMPLES.input_printer,
                    ...HOG_INPUTS_EXAMPLES.secret_inputs,
                    ...HOG_FILTERS_EXAMPLES.broken_filters_unstamped,
                })

                await handleBatch([createKafkaMessage(createIncomingEvent(team.id, {}))])

                expect(mockProducerObserver.getProducedKafkaMessagesForTopic('cdp_events_dlq_test')).toHaveLength(0)
            })

            it.each([
                ['data', 'filters_bad_event_json' as const, JSON.stringify({ payload: '{' })],
                // The refusal reaches the VM through the standard library, which reports it as `data`.
                ['data', 'filters_bad_regex' as const, JSON.stringify({ payload: 'abc' })],
                ['limit', 'filters_never_finish' as const, '{}'],
            ])(
                "parks nothing when a %s failure is the owner's",
                async (_class, fixture, properties) => {
                    // Both fail the same way on every attempt, so a replay cannot clear either.
                    await insertHogFunction({
                        ...HOG_EXAMPLES.simple_fetch,
                        ...HOG_INPUTS_EXAMPLES.simple_fetch,
                        ...HOG_FILTERS_EXAMPLES[fixture],
                    })

                    await handleBatch([createKafkaMessage(createIncomingEvent(team.id, { properties }))])

                    expect(mockProducerObserver.getProducedKafkaMessagesForTopic('cdp_events_dlq_test')).toHaveLength(0)
                },
                20000
            )

            it('parks a refusal the compiler said could not happen, and says it is a bug', async () => {
                // The stamp matches the runtime that is running, so the compiler accepted a program
                // the VM then refused. Nothing else in the queue means what this means.
                await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    filters: {
                        ...HOG_FILTERS_EXAMPLES.broken_filters.filters,
                        bytecode_contract: currentRuntimeContractHash(),
                    },
                })

                await handleBatch([createKafkaMessage(createIncomingEvent(team.id, {}))])

                const parked = mockProducerObserver.getProducedKafkaMessagesForTopic('cdp_events_dlq_test')
                expect(parked).toHaveLength(1)
                expect(parked[0].headers).toMatchObject({ dlq_class: 'bug' })
            })

            it('parks an event that throws unexpectedly instead of failing the whole batch', async () => {
                // Nothing in the pipeline expects this, which is the point: an unanticipated bug
                // used to reject the batch, restart the pod, and stall the partition forever.
                const fn = await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                })
                // `mappings` is neither null nor an array, so the builder walks into `.map` on an
                // object and throws where nothing catches it. Stands in for any shape of data or
                // bug the per-function handling was not written for.
                jest.spyOn(processor['hogFunctionManager'], 'getHogFunctionsForTeams').mockResolvedValue({
                    [team.id]: [{ ...fn, mappings: {} as any }],
                })
                const event = createIncomingEvent(team.id, {})

                await expect(handleBatch([createKafkaMessage(event)])).resolves.toBeUndefined()

                const parked = mockProducerObserver.getProducedKafkaMessagesForTopic('cdp_events_dlq_test')
                expect(parked).toHaveLength(1)
                expect(parked[0].headers).toMatchObject({
                    dlq_step: 'process',
                    // No function named, so a replay rebuilds all of them: none ran this time.
                    dlq_hog_function_ids: '',
                })
            })

            it('fails the batch rather than dropping an unexpected throw while the queue is off', async () => {
                // The flag ships off, so without this the catch above turns every unanticipated
                // bug into a silently dropped event instead of a batch that retries.
                hub.CDP_DLQ_ENABLED = false
                const fn = await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                })
                jest.spyOn(processor['hogFunctionManager'], 'getHogFunctionsForTeams').mockResolvedValue({
                    [team.id]: [{ ...fn, mappings: {} as any }],
                })

                await expect(handleBatch([createKafkaMessage(createIncomingEvent(team.id, {}))])).rejects.toThrow()

                expect(mockProducerObserver.getProducedKafkaMessagesForTopic('cdp_events_dlq_test')).toHaveLength(0)
            })

            it('skips an event whose team id is not a team id, and processes the rest of the batch', async () => {
                await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                })
                const bad = createKafkaMessage({ ...createIncomingEvent(team.id, {}), team_id: 3_000_000_000 })

                await handleBatch([bad, createKafkaMessage(createIncomingEvent(team.id, {}), { offset: 1 })])

                expect(mockProducerObserver.getProducedKafkaMessagesForTopic('cdp_events_dlq_test')).toHaveLength(0)
                expect(mockQueueInvocations).toHaveBeenCalledWith([expect.objectContaining({ teamId: team.id })])
            })

            it.each([
                {
                    name: 'a message that is not an event object',
                    step: 'parse',
                    bad: () => createKafkaMessage('not json at all'),
                },
                {
                    name: 'a message that is an array, not an event object',
                    step: 'parse',
                    bad: () => createKafkaMessage([]),
                },
                {
                    name: 'an event whose properties are not JSON',
                    step: 'parse',
                    bad: (teamId: number) => createKafkaMessage(createIncomingEvent(teamId, { properties: '{' })),
                },
                ...lookupSpies.map(({ lookup, spy }) => ({
                    name: `an event whose ${lookup} lookup throws a non-retriable error`,
                    step: 'lookup',
                    // The first message in the batch makes the first lookup call, so only it fails.
                    bad: (teamId: number) => {
                        spy().mockRejectedValueOnce(new Error('column "bytecode" does not exist'))
                        return createKafkaMessage(createIncomingEvent(teamId, {}))
                    },
                })),
            ])('parks $name and processes the rest of the batch', async ({ step, bad }) => {
                await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                })

                await handleBatch([bad(team.id), createKafkaMessage(createIncomingEvent(team.id, {}), { offset: 1 })])

                const parked = mockProducerObserver.getProducedKafkaMessagesForTopic('cdp_events_dlq_test')
                expect(parked).toHaveLength(1)
                expect(parked[0].headers).toMatchObject({ dlq_step: step, dlq_offset: '0' })
                expect(mockQueueInvocations).toHaveBeenCalledWith([expect.objectContaining({ teamId: team.id })])
            })

            it('leaves the body unread when the team id header names a team with no hog functions', async () => {
                await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                })
                // team2 has no hog function and this body cannot be parsed, so a parked record could
                // only come from reading a body the consumer does not need. The second message carries
                // no header, so the batch also covers the fallback that reads the team from the body.
                const unreadable = {
                    ...createKafkaMessage(createIncomingEvent(team2.id, {}), {
                        headers: [{ team_id: String(team2.id) }],
                    }),
                    value: Buffer.from('{'),
                }

                await handleBatch([unreadable, createKafkaMessage(createIncomingEvent(team.id, {}), { offset: 1 })])

                expect(mockProducerObserver.getProducedKafkaMessagesForTopic('cdp_events_dlq_test')).toHaveLength(0)
                expect(mockQueueInvocations).toHaveBeenCalledWith([expect.objectContaining({ teamId: team.id })])
            })

            it('parks an event whose body names a different team than its header', async () => {
                await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                })
                // The header decides which team's destinations load, the body carries the event data.
                // Letting the two disagree would send one team's event to another team's destinations.
                const mismatched = createKafkaMessage(createIncomingEvent(team2.id, {}), {
                    headers: [{ team_id: String(team.id) }],
                })

                await handleBatch([mismatched])

                const parked = mockProducerObserver.getProducedKafkaMessagesForTopic('cdp_events_dlq_test')
                expect(parked).toHaveLength(1)
                expect(parked[0].headers).toMatchObject({ dlq_step: 'parse' })
                expect(mockQueueInvocations).not.toHaveBeenCalledWith([expect.objectContaining({ teamId: team.id })])
            })

            describe('events no destination admits by name', () => {
                let pageviewFunction: HogFunctionType

                const withHeaders = (event: RawClickHouseEvent, offset = 0) =>
                    createKafkaMessage(event, {
                        offset,
                        headers: [{ team_id: String(event.team_id) }, { event: event.event }],
                    })

                beforeEach(async () => {
                    pageviewFunction = await insertHogFunction({
                        ...HOG_EXAMPLES.simple_fetch,
                        ...HOG_INPUTS_EXAMPLES.simple_fetch,
                        ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                    })
                })

                it.each([
                    [true, 0, 1],
                    [false, 1, 0],
                ])(
                    'with skipping %s, parks %i unreadable bodies of an event no destination admits and records %i filtered',
                    async (skip, parked, filtered) => {
                        hub.CDP_EVENTS_SKIP_UNMATCHED_EVENT_NAMES = skip
                        const unreadable = {
                            ...withHeaders(createIncomingEvent(team.id, { event: 'signed_up' })),
                            value: Buffer.from('{'),
                        }

                        await handleBatch([unreadable])

                        const dlq = mockProducerObserver
                            .getProducedMessages()
                            .filter(({ topic }) => topic === 'cdp_events_dlq_test')
                        expect(dlq).toHaveLength(parked)
                        const filteredMetrics = mockProducerObserver
                            .getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
                            .filter(({ value }: any) => value.app_source_id === pageviewFunction.id)
                            .map(({ value }: any) => value.metric_name)
                        expect(filteredMetrics).toEqual(Array(filtered).fill('filtered'))
                    }
                )

                it('queues the same invocations and records the same metrics whether it skips or not', async () => {
                    const hogFlow = await _insertHogFlow(
                        hub.postgres,
                        new FixtureHogFlowBuilder()
                            .withTeamId(team.id)
                            .withSimpleWorkflow({
                                trigger: {
                                    type: 'event',
                                    filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters ?? {},
                                },
                            })
                            .build()
                    )
                    processor['hogFlowManager']['onHogFlowsReloaded'](team.id, [hogFlow.id])
                    const events = [
                        createIncomingEvent(team.id, {
                            properties: JSON.stringify({ $current_url: 'https://posthog.com' }),
                        }),
                        createIncomingEvent(team.id, {
                            properties: JSON.stringify({ $current_url: 'https://other.com' }),
                        }),
                        createIncomingEvent(team.id, { event: '$autocapture' }),
                        createIncomingEvent(team.id, { event: 'signed_up' }),
                        createIncomingEvent(team.id, {
                            event: '$push_notification_opened',
                            properties: JSON.stringify({
                                $notification_workflow_id: hogFlow.id,
                                $notification_action_id: 'push_step_1',
                            }),
                        }),
                    ]
                    const counted = async () => ({
                        unmatched: Object.fromEntries(
                            (await counterUnmatchedEventName.get()).values.map(({ labels, value }) => [
                                String(labels.skipped),
                                value,
                            ])
                        ),
                        invoked: (await counterUnmatchedEventNameInvoked.get()).values[0]?.value ?? 0,
                    })
                    const outcome = async (skip: boolean) => {
                        hub.CDP_EVENTS_SKIP_UNMATCHED_EVENT_NAMES = skip
                        mockQueueInvocations.mockClear()
                        mockProducerObserver.resetKafkaProducer()
                        counterUnmatchedEventName.reset()
                        counterUnmatchedEventNameInvoked.reset()
                        await handleBatch(events.map(withHeaders))
                        const queued = mockQueueInvocations.mock.calls.flatMap(([invocations]: any[]) => invocations)
                        return {
                            invocations: queued
                                .map((x: any) => `${x.functionId} ${x.state.globals?.event.uuid ?? x.state.event.uuid}`)
                                .sort(),
                            metrics: mockProducerObserver
                                .getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
                                .map(({ value }: any) => `${value.app_source_id} ${value.metric_name} ${value.count}`)
                                .sort(),
                        }
                    }

                    const parsed = await outcome(false)
                    expect(parsed.invocations).toHaveLength(4)
                    expect(parsed.metrics).toContain(`${pageviewFunction.id} filtered 3`)
                    expect(parsed.metrics).toContain(`${hogFlow.id} push_opened 1`)
                    expect(await counted()).toEqual({ unmatched: { false: 1 }, invoked: 0 })

                    expect(await outcome(true)).toEqual(parsed)
                    expect(await counted()).toEqual({ unmatched: { true: 1 }, invoked: 0 })
                })

                it('skips the filter of a destination and a workflow that reject the event name while another destination runs', async () => {
                    const catchAll = await insertHogFunction({
                        ...HOG_EXAMPLES.simple_fetch,
                        ...HOG_INPUTS_EXAMPLES.simple_fetch,
                        ...HOG_FILTERS_EXAMPLES.no_filters,
                    })
                    const pageviewFlow = await _insertHogFlow(
                        hub.postgres,
                        new FixtureHogFlowBuilder()
                            .withTeamId(team.id)
                            .withSimpleWorkflow({
                                trigger: {
                                    type: 'event',
                                    filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters ?? {},
                                },
                            })
                            .build()
                    )
                    processor['hogFlowManager']['onHogFlowsReloaded'](team.id, [pageviewFlow.id])
                    const prefilter = register.getSingleMetric('cdp_hog_function_prefilter_result') as Counter
                    prefilter.reset()

                    await handleBatch([withHeaders(createIncomingEvent(team.id, { event: 'signed_up' }))])

                    const queued = mockQueueInvocations.mock.calls.flatMap(([invocations]: any[]) => invocations)
                    expect(queued.map((x: any) => x.functionId)).toEqual([catchAll.id])
                    const metrics = mockProducerObserver
                        .getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
                        .filter(({ value }: any) =>
                            [pageviewFunction.id, pageviewFlow.id].includes(value.app_source_id)
                        )
                        .map(({ value }: any) => `${value.app_source} ${value.metric_name} ${value.count}`)
                        .sort()
                    expect(metrics).toEqual(['hog_flow filtered 1', 'hog_function filtered 1'])
                    expect((await prefilter.get()).values.map(({ labels }) => labels.result)).not.toContain(
                        'bytecode_execution_skipped__pre_filtered_out'
                    )
                })

                it('parses an event without the name header and leaves it to the pre-filter, with skipping on', async () => {
                    hub.CDP_EVENTS_SKIP_UNMATCHED_EVENT_NAMES = true
                    counterUnmatchedEventName.reset()
                    counterEventNameSource.reset()
                    const signup = createIncomingEvent(team.id, { event: 'signed_up' })

                    await handleBatch([
                        createKafkaMessage(signup, { headers: [{ team_id: String(team.id) }] }),
                        withHeaders(createIncomingEvent(team.id, { event: '$autocapture' }), 1),
                    ])

                    expect((await counterUnmatchedEventName.get()).values).toEqual([])
                    expect(
                        Object.fromEntries(
                            (await counterEventNameSource.get()).values.map(({ labels, value }) => [
                                labels.source,
                                value,
                            ])
                        )
                    ).toEqual({ none: 1, header: 1 })
                    const metrics = mockProducerObserver
                        .getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
                        .filter(({ value }: any) => value.app_source_id === pageviewFunction.id)
                        .map(({ value }: any) => `${value.metric_name} ${value.count}`)
                        .sort()
                    expect(metrics).toEqual(['filtered 1', 'triggered 1'])
                })

                it('counts an event the gate rejects that a destination still invokes, while skipping is off', async () => {
                    hub.CDP_EVENTS_SKIP_UNMATCHED_EVENT_NAMES = false
                    counterUnmatchedEventNameInvoked.reset()
                    const pageview = createIncomingEvent(team.id, {
                        properties: JSON.stringify({ $current_url: 'https://posthog.com' }),
                    })

                    await handleBatch([
                        createKafkaMessage(pageview, {
                            headers: [{ team_id: String(team.id) }, { event: 'signed_up' }],
                        }),
                    ])

                    expect((await counterUnmatchedEventNameInvoked.get()).values[0]?.value).toBe(1)
                })

                it('records the filtered metric of a skipped event once when its batch fails and is read again', async () => {
                    hub.CDP_EVENTS_SKIP_UNMATCHED_EVENT_NAMES = true
                    const manager = processor['hogFunctionManager']
                    const original = manager.getHogFunctionsForTeam.bind(manager)
                    const lookup = jest
                        .spyOn(manager, 'getHogFunctionsForTeam')
                        .mockImplementationOnce(original)
                        .mockRejectedValueOnce(
                            new DependencyUnavailableError('Postgres is down', 'Postgres', new Error('down'))
                        )
                    const batch = [
                        withHeaders(createIncomingEvent(team.id, { event: 'signed_up' })),
                        withHeaders(
                            createIncomingEvent(team.id, {
                                properties: JSON.stringify({ $current_url: 'https://posthog.com' }),
                            }),
                            1
                        ),
                    ]

                    try {
                        await expect(handleBatch(batch)).rejects.toThrow('Postgres is down')
                    } finally {
                        lookup.mockRestore()
                    }
                    await handleBatch(batch)

                    const filtered = mockProducerObserver
                        .getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
                        .filter(({ value }: any) => value.app_source_id === pageviewFunction.id)
                        .filter(({ value }: any) => value.metric_name === 'filtered')
                        .reduce((sum: number, { value }: any) => sum + value.count, 0)
                    expect(filtered).toBe(1)
                })
            })

            it('fails the batch when the record cannot be written, so the offsets stay put', async () => {
                // Also guards the ordering: the handler has to await the write. Without the await
                // this rejects in the background and the consumer walks past the event anyway.
                const erroring = await insertHogFunction({
                    ...HOG_EXAMPLES.input_printer,
                    ...HOG_INPUTS_EXAMPLES.secret_inputs,
                    ...HOG_FILTERS_EXAMPLES.broken_filters,
                })
                expect(erroring.id).toBeDefined()
                // Spying here returns the observer's own spy, so it is re-armed rather than
                // restored: restoring uninstalls the observer and every later assertion in this
                // file passes against an empty recording.
                mockProducerObserver.produceSpy.mockImplementation(({ topic }) =>
                    topic === 'cdp_events_dlq_test'
                        ? Promise.reject(new Error('broker rejected the record'))
                        : Promise.resolve()
                )

                try {
                    await expect(handleBatch([createKafkaMessage(createIncomingEvent(team.id, {}))])).rejects.toThrow(
                        'broker rejected the record'
                    )
                } finally {
                    mockProducerObserver.resetKafkaProducer()
                }
            })

            it.each([
                {
                    name: 'a dependency outage',
                    error: new DependencyUnavailableError('Postgres is down', 'Postgres', new Error('down')),
                    batchSize: 1,
                    rejection: 'Postgres is down',
                },
                {
                    name: 'a lookup error a retry cannot fix across the whole batch',
                    error: new Error('column "bytecode" does not exist'),
                    batchSize: 3,
                    rejection: 'Refusing to dead-letter 3 of 3 messages (0 process, 3 lookup)',
                },
            ])(
                'fails the batch on $name while parsing, rather than parking every event',
                async ({ error, batchSize, rejection }) => {
                    await insertHogFunction({
                        ...HOG_EXAMPLES.simple_fetch,
                        ...HOG_INPUTS_EXAMPLES.simple_fetch,
                        ...HOG_FILTERS_EXAMPLES.no_filters,
                    })
                    const lookup = jest
                        .spyOn(processor['hogFunctionManager'], 'getHogFunctionsForTeam')
                        .mockRejectedValue(error)
                    const messages = Array.from({ length: batchSize }, (_, offset) =>
                        createKafkaMessage(createIncomingEvent(team.id, {}), { offset })
                    )

                    await expect(handleBatch(messages)).rejects.toThrow(rejection)

                    // A failure recorded for the failed batch must not be parked by the next batch.
                    lookup.mockRestore()
                    await handleBatch([createKafkaMessage(createIncomingEvent(team.id, {}))])

                    expect(mockProducerObserver.getProducedKafkaMessagesForTopic('cdp_events_dlq_test')).toHaveLength(0)
                }
            )

            it.each([
                {
                    name: 'destination',
                    insert: () =>
                        insertHogFunction({
                            ...HOG_EXAMPLES.simple_fetch,
                            ...HOG_INPUTS_EXAMPLES.simple_fetch,
                            ...HOG_FILTERS_EXAMPLES.no_filters,
                            ...HOG_MASK_EXAMPLES.all,
                        }),
                },
                {
                    name: 'workflow',
                    insert: () =>
                        _insertHogFlow(
                            hub.postgres,
                            new FixtureHogFlowBuilder()
                                .withTeamId(team.id)
                                .withSimpleWorkflow({
                                    trigger: { type: 'event', filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {} },
                                })
                                .withTriggerMasking(HOG_FLOW_MASK_EXAMPLES.everyTime.trigger_masking)
                                .build()
                        ),
                },
            ])('releases the masking claims of a $name when the batch fails before queueing', async ({ insert }) => {
                await insert()
                const globals = await processor._parseKafkaBatch([createKafkaMessage(createIncomingEvent(team.id, {}))])

                await expect(
                    processor.processBatch(globals, () => Promise.reject(new Error('dead-letter write failed')))
                ).rejects.toThrow('dead-letter write failed')

                const { invocations } = await processor.processBatch(globals)
                expect(invocations).toHaveLength(1)
            })

            it('parks a malformed message once when its batch fails on a dependency and is read again', async () => {
                await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                })
                jest.spyOn(processor['hogFunctionManager'], 'getHogFunctionsForTeam').mockRejectedValueOnce(
                    new DependencyUnavailableError('Postgres is down', 'Postgres', new Error('down'))
                )
                const batch = [
                    createKafkaMessage('not json at all'),
                    createKafkaMessage(createIncomingEvent(team.id, {}), { offset: 1 }),
                ]

                await expect(handleBatch(batch)).rejects.toThrow('Postgres is down')
                await handleBatch(batch)

                expect(mockProducerObserver.getProducedKafkaMessagesForTopic('cdp_events_dlq_test')).toHaveLength(1)
            })

            it('logs a filter error once when its batch fails on a dependency and is read again', async () => {
                await insertHogFunction({
                    ...HOG_EXAMPLES.input_printer,
                    ...HOG_INPUTS_EXAMPLES.secret_inputs,
                    ...HOG_FILTERS_EXAMPLES.broken_filters,
                })
                jest.spyOn(processor['hogFlowPipeline'], 'loadHogFlowsForTeams').mockRejectedValueOnce(
                    new DependencyUnavailableError('Postgres is down', 'Postgres', new Error('down'))
                )
                const batch = [createKafkaMessage(createIncomingEvent(team.id, {}))]

                await expect(handleBatch(batch)).rejects.toThrow('Postgres is down')
                await handleBatch(batch)

                expect(mockProducerObserver.getProducedKafkaMessagesForTopic('log_entries_test')).toHaveLength(1)
            })

            it('bills an event once when its batch fails on a dependency and is read again', async () => {
                await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                })
                jest.spyOn(processor['hogFlowPipeline'], 'loadHogFlowsForTeams').mockRejectedValueOnce(
                    new DependencyUnavailableError('Postgres is down', 'Postgres', new Error('down'))
                )
                const batch = [createKafkaMessage(createIncomingEvent(team.id, {}))]

                await expect(handleBatch(batch)).rejects.toThrow('Postgres is down')
                await handleBatch(batch)

                const billed = mockProducerObserver
                    .getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
                    .filter(({ value }: any) => value.metric_name === 'billable_invocation')
                    .reduce((sum: number, { value }: any) => sum + value.count, 0)
                expect(billed).toBe(1)
            })

            it('releases the masking claims of a destination when the workflow build fails on a dependency', async () => {
                await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                    ...HOG_MASK_EXAMPLES.all,
                })
                const globals = await processor._parseKafkaBatch([createKafkaMessage(createIncomingEvent(team.id, {}))])
                jest.spyOn(processor['hogFlowPipeline'], 'loadHogFlowsForTeams').mockRejectedValueOnce(
                    new DependencyUnavailableError('Postgres is down', 'Postgres', new Error('down'))
                )

                await expect(processor.processBatch(globals)).rejects.toThrow('Postgres is down')

                const { invocations } = await processor.processBatch(globals)
                expect(invocations).toHaveLength(1)
            })

            it('parks nothing when every function builds', async () => {
                await insertHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.no_filters,
                })

                await handleBatch([createKafkaMessage(createIncomingEvent(team.id, {}))])

                expect(mockProducerObserver.getProducedKafkaMessagesForTopic('cdp_events_dlq_test')).toHaveLength(0)
            })
        })
    })
})

describe('hog flow processing', () => {
    let processor: CdpEventsConsumer
    let hub: Hub
    let team: Team

    const insertHogFlow = async (hogFlow: HogFlow) => {
        const teamId = hogFlow.team_id ?? team.id

        const item = await _insertHogFlow(hub.postgres, hogFlow)
        // Trigger the reload that django would do
        processor['hogFunctionManager']['onHogFunctionsReloaded'](teamId, [item.id])
        return item
    }

    const buildEventFlowInvocations = (globalsList: HogFunctionInvocationGlobals[]): Promise<any[]> =>
        (processor as any)['hogFlowPipeline']['buildInvocations'](globalsList, { triggerTypes: ['event'] })

    beforeEach(async () => {
        hub = await createHub()
        const fixture = await createTestTeamFixture(hub.postgres)
        team = fixture.team
        await updateOrganizationAvailableFeatures(hub.postgres, fixture.organizationId, [
            { key: 'data_pipelines', name: 'Data Pipelines' },
        ])
        const mockQueue = createMockJobQueue()

        processor = new CdpEventsConsumer(hub, createCdpConsumerDeps(hub), {
            hogQueue: mockQueue,
            hogflowQueue: mockQueue,
        })

        // NOTE: We don't want to actually connect to Kafka for these tests as it is slow and we are testing the core logic only
        await processor.start()
    })

    afterEach(async () => {
        jest.setTimeout(10000)
        await processor.stop()
        await closeHub(hub)
    })

    afterAll(() => {
        jest.useRealTimers()
    })

    describe('createHogFlowInvocations', () => {
        let globals: HogFunctionInvocationGlobals

        beforeEach(() => {
            globals = createHogExecutionGlobals({
                project: {
                    id: team.id,
                } as any,
                event: {
                    uuid: 'b3a1fe86-b10c-43cc-acaf-d208977608d0',
                    event: '$pageview',
                    properties: {
                        $current_url: 'https://posthog.com',
                        $lib_version: '1.0.0',
                    },
                } as any,
            })
        })

        it('should not create hog flow invocations with no filters', async () => {
            const hogFlow = new FixtureHogFlowBuilder().withTeamId(team.id).build()
            hogFlow.trigger = {} as any
            await insertHogFlow(hogFlow)

            const invocations = await buildEventFlowInvocations([globals])
            expect(invocations).toHaveLength(0)
        })

        it.each([
            [false, 0],
            [true, 1],
        ])(
            'with CDP_HOGFLOW_LOAD_ONLY_RUNNABLE=%s runs the event workflow and skips %s webhook workflow',
            async (loadOnlyRunnable, expectedSkipped) => {
                hub.CDP_HOGFLOW_LOAD_ONLY_RUNNABLE = loadOnlyRunnable
                const eventFlow = await _insertHogFlow(
                    hub.postgres,
                    new FixtureHogFlowBuilder()
                        .withTeamId(team.id)
                        .withSimpleWorkflow({
                            trigger: {
                                type: 'event',
                                filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters ?? {},
                            },
                        })
                        .build()
                )
                await _insertHogFlow(
                    hub.postgres,
                    new FixtureHogFlowBuilder()
                        .withTeamId(team.id)
                        .withSimpleWorkflow({ trigger: { type: 'webhook', template_id: 'test', inputs: {} } })
                        .build()
                )
                const skippedCounter = register.getSingleMetric(
                    'cdp_hog_flows_skipped_by_trigger_type_total'
                ) as Counter
                skippedCounter.reset()

                const { invocations } = await processor.processBatch([globals])

                expect(invocations.map((invocation) => invocation.functionId)).toEqual([eventFlow.id])
                const skipped = (await skippedCounter.get()).values.reduce((sum, { value }) => sum + value, 0)
                expect(skipped).toBe(expectedSkipped)
            }
        )

        it('should not create hog flow invocations with webhook triggers', async () => {
            const hogFlow = new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withSimpleWorkflow({
                    trigger: {
                        type: 'webhook',
                        template_id: 'test',
                        inputs: {},
                    },
                })
                .build()
            await insertHogFlow(hogFlow)

            const invocations = await buildEventFlowInvocations([globals])
            expect(invocations).toHaveLength(0)
        })

        it('should create hog flow invocations with matching filters', async () => {
            const hogFlow = await insertHogFlow(
                new FixtureHogFlowBuilder()
                    .withTeamId(team.id)
                    .withSimpleWorkflow({
                        trigger: {
                            type: 'event',
                            filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters ?? {},
                        },
                    })
                    .build()
            )

            const noInvocations = await buildEventFlowInvocations([
                {
                    ...globals,
                    event: {
                        ...globals.event,
                        event: 'not-a-pageview',
                    },
                },
            ])

            expect(noInvocations).toHaveLength(0)

            const invocations = await buildEventFlowInvocations([globals])
            expect(invocations).toHaveLength(1)
            expect(invocations[0]).toMatchObject({
                functionId: hogFlow.id,
                hogFlow: {
                    id: hogFlow.id,
                },
                id: expect.any(String),
                queue: 'hogflow',
                queuePriority: 1,
                state: {
                    event: globals.event,
                    actionStepCount: 0,
                },
                teamId: team.id,
            })
        })

        it('should not produce billable_invocation metrics for hog flow invocations', async () => {
            await insertHogFlow(
                new FixtureHogFlowBuilder()
                    .withTeamId(team.id)
                    .withSimpleWorkflow({
                        trigger: {
                            type: 'event',
                            filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters ?? {},
                        },
                    })
                    .build()
            )

            await buildEventFlowInvocations([globals])

            const producedMetrics =
                mockProducerObserver.getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
            expect(producedMetrics).not.toEqual(
                expect.arrayContaining([
                    expect.objectContaining({
                        value: expect.objectContaining({
                            metric_name: 'billable_invocation',
                        }),
                    }),
                ])
            )
        })
    })

    describe('quota limiting for hog flows', () => {
        const insertEmailAndWebhookFlow = (): Promise<HogFlow> =>
            insertHogFlow(
                new FixtureHogFlowBuilder()
                    .withTeamId(team.id)
                    .withWorkflow({
                        actions: {
                            trigger: {
                                type: 'trigger',
                                config: {
                                    type: 'event',
                                    filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {},
                                },
                            },
                            sendEmail: {
                                type: 'function_email',
                                config: {} as any,
                            },
                            sendWebhook: {
                                type: 'function',
                                config: {} as any,
                            },
                            exit: {
                                type: 'exit',
                                config: {},
                            },
                        },
                        edges: [
                            { from: 'trigger', to: 'sendEmail', type: 'continue' },
                            { from: 'sendEmail', to: 'sendWebhook', type: 'continue' },
                            { from: 'sendWebhook', to: 'exit', type: 'continue' },
                        ],
                    })
                    .build()
            )

        let globals: HogFunctionInvocationGlobals

        beforeEach(() => {
            globals = createHogExecutionGlobals({
                project: {
                    id: team.id,
                } as any,
                event: {
                    uuid: 'b3a1fe86-b10c-43cc-acaf-d208977608d0',
                    event: '$pageview',
                    properties: {
                        $current_url: 'https://posthog.com',
                        $lib_version: '1.0.0',
                    },
                } as any,
            })
        })

        it('should not process workflows with email actions when team has email quota limit', async () => {
            // Mock quota limiting for email
            ;(processor as any)['deps'].quotaLimiting.isTeamQuotaLimited = jest
                .fn()
                .mockImplementation((_teamId, resource) => {
                    return resource === 'workflow_emails'
                })

            const hogFlow = await insertEmailAndWebhookFlow()

            const invocations = await buildEventFlowInvocations([globals])

            // Should have no invocations returned due to quota limiting
            expect(invocations).toHaveLength(0)

            // Should have checked quota limits
            expect((processor as any)['deps'].quotaLimiting.isTeamQuotaLimited).toHaveBeenCalledWith(
                team.id,
                'workflow_emails'
            )
            expect((processor as any)['deps'].quotaLimiting.isTeamQuotaLimited).toHaveBeenCalledWith(
                team.id,
                'workflow_destinations_dispatched'
            )

            // Flush metrics so we can assert them down below
            await processor['hogFunctionMonitoringService'].flush()

            // Should have queued a quota limited metric
            const producedMetrics =
                mockProducerObserver.getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
            expect(producedMetrics).toEqual(
                expect.arrayContaining([
                    expect.objectContaining({
                        value: expect.objectContaining({
                            app_source: 'hog_flow',
                            app_source_id: hogFlow.id,
                            metric_kind: 'failure',
                            metric_name: 'quota_limited',
                        }),
                    }),
                ])
            )
        })

        it('should not process workflows with destination actions when team has destination quota limit', async () => {
            // Mock quota limiting for destinations
            ;(processor as any)['deps'].quotaLimiting.isTeamQuotaLimited = jest
                .fn()
                .mockImplementation((_teamId, resource) => {
                    return resource === 'workflow_destinations_dispatched'
                })

            await insertHogFlow(
                new FixtureHogFlowBuilder()
                    .withTeamId(team.id)
                    .withWorkflow({
                        actions: {
                            trigger: {
                                type: 'trigger',
                                config: {
                                    type: 'event',
                                    filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {},
                                },
                            },
                            delay: {
                                type: 'delay',
                                config: {} as any,
                            },
                            sendWebhook: {
                                type: 'function',
                                config: {} as any,
                            },
                            exit: {
                                type: 'exit',
                                config: {},
                            },
                        },
                        edges: [
                            { from: 'trigger', to: 'delay', type: 'continue' },
                            { from: 'delay', to: 'sendWebhook', type: 'continue' },
                            { from: 'sendWebhook', to: 'exit', type: 'continue' },
                        ],
                    })
                    .build()
            )

            const invocations = await buildEventFlowInvocations([globals])

            expect(invocations).toHaveLength(0)
            expect((processor as any)['deps'].quotaLimiting.isTeamQuotaLimited).toHaveBeenCalledWith(
                team.id,
                'workflow_destinations_dispatched'
            )
        })

        it('should process workflows without limited action types even when quotas exist', async () => {
            // Mock quota limiting for both
            ;(processor as any)['deps'].quotaLimiting.isTeamQuotaLimited = jest.fn().mockResolvedValue(true)

            const hogFlow = await insertHogFlow(
                new FixtureHogFlowBuilder()
                    .withTeamId(team.id)
                    .withWorkflow({
                        actions: {
                            trigger: {
                                type: 'trigger',
                                config: {
                                    type: 'event',
                                    filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {},
                                },
                            },
                            delay: {
                                type: 'delay',
                                config: {} as any,
                            },
                            branch: {
                                type: 'conditional_branch',
                                config: {} as any,
                            },
                            exit: {
                                type: 'exit',
                                config: {},
                            },
                        },
                        edges: [
                            { from: 'trigger', to: 'delay', type: 'continue' },
                            { from: 'delay', to: 'branch', type: 'continue' },
                            { from: 'branch', to: 'exit', type: 'continue' },
                        ],
                    })
                    .build()
            )

            const invocations = await buildEventFlowInvocations([globals])

            // Should process the workflow since it doesn't have email or destination actions
            expect(invocations).toHaveLength(1)
            expect(invocations[0]).toMatchObject({
                functionId: hogFlow.id,
                hogFlow: {
                    id: hogFlow.id,
                },
            })
        })

        it('should process workflows when team has no quota limits', async () => {
            // No quota limits
            ;(processor as any)['deps'].quotaLimiting.isTeamQuotaLimited = jest.fn().mockResolvedValue(false)

            const hogFlow = await insertEmailAndWebhookFlow()

            const invocations = await buildEventFlowInvocations([globals])

            expect(invocations).toHaveLength(1)
            expect(invocations[0]).toMatchObject({
                functionId: hogFlow.id,
                hogFlow: {
                    id: hogFlow.id,
                },
            })
        })

        it('should load group properties before building invocations', async () => {
            await insertHogFlow(
                new FixtureHogFlowBuilder()
                    .withTeamId(team.id)
                    .withSimpleWorkflow({
                        trigger: {
                            type: 'event',
                            filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {},
                        },
                    })
                    .build()
            )

            const spy = jest.spyOn(processor['groupsManager'], 'addGroupsToGlobalsList')

            await processor.processBatch([globals])

            expect(spy).toHaveBeenCalledTimes(1)
            expect(spy).toHaveBeenCalledWith([globals])
        })
    })

    describe('group properties enrichment', () => {
        let globals: HogFunctionInvocationGlobals

        const setupGroups = async () => {
            await updateOrganizationAvailableFeatures(hub.postgres, team.organization_id, [
                { key: 'data_pipelines', name: 'Data Pipelines' },
                { key: 'group_analytics', name: 'Group Analytics' },
            ])
            hub.teamManager['lazyLoader'].clear()

            const mockGroupRepo: GroupReadRepository = {
                fetchGroupsByKeys: jest.fn().mockResolvedValue([
                    {
                        team_id: team.id,
                        group_type_index: 0,
                        group_key: 'acme-inc',
                        group_properties: { name: 'Acme Inc', industry: 'Tech' },
                    },
                    {
                        team_id: team.id,
                        group_type_index: 1,
                        group_key: 'project-alpha',
                        group_properties: { name: 'Project Alpha', status: 'active' },
                    },
                ]),
                fetchGroupTypesByTeamIds: jest.fn().mockImplementation((teamIds: number[]) => {
                    const result: Record<string, { group_type: string; group_type_index: number }[]> = {}
                    for (const id of teamIds) {
                        result[id.toString()] = [
                            { group_type: 'company', group_type_index: 0 },
                            { group_type: 'project', group_type_index: 1 },
                        ]
                    }
                    return Promise.resolve(result)
                }),
                fetchGroupTypesByProjectIds: jest.fn().mockResolvedValue({}),
            }

            processor['groupsManager'] = new GroupsManagerService(hub.teamManager, mockGroupRepo)
        }

        beforeEach(() => {
            globals = createHogExecutionGlobals({
                groups: undefined, // Must be undefined so addGroupsToGlobals actually enriches
                project: {
                    id: team.id,
                } as any,
                event: {
                    uuid: 'b3a1fe86-b10c-43cc-acaf-d208977608d0',
                    event: '$pageview',
                    properties: {
                        $current_url: 'https://posthog.com',
                        $lib_version: '1.0.0',
                        $groups: { company: 'acme-inc', project: 'project-alpha' },
                    },
                } as any,
            })
        })

        it('should enrich globals with group properties for hogflow invocations', async () => {
            await setupGroups()

            const hogFlow = await insertHogFlow(
                new FixtureHogFlowBuilder()
                    .withTeamId(team.id)
                    .withSimpleWorkflow({
                        trigger: {
                            type: 'event',
                            filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {},
                        },
                    })
                    .build()
            )

            const { invocations } = await processor.processBatch([globals])

            expect(invocations).toHaveLength(1)
            expect(invocations[0].functionId).toBe(hogFlow.id)

            // Verify the globals were enriched with group properties
            expect(globals.groups).toEqual({
                company: expect.objectContaining({
                    id: 'acme-inc',
                    type: 'company',
                    index: 0,
                    properties: { name: 'Acme Inc', industry: 'Tech' },
                }),
                project: expect.objectContaining({
                    id: 'project-alpha',
                    type: 'project',
                    index: 1,
                    properties: { name: 'Project Alpha', status: 'active' },
                }),
            })
        })

        it('should include group properties in hogflow filterGlobals', async () => {
            await setupGroups()

            await insertHogFlow(
                new FixtureHogFlowBuilder()
                    .withTeamId(team.id)
                    .withSimpleWorkflow({
                        trigger: {
                            type: 'event',
                            filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {},
                        },
                    })
                    .build()
            )

            const { invocations } = await processor.processBatch([globals])

            expect(invocations).toHaveLength(1)

            // filterGlobals should have group keys and properties populated
            const filterGlobals = (invocations[0] as any).filterGlobals
            expect(filterGlobals.$group_0).toBe('acme-inc')
            expect(filterGlobals.$group_1).toBe('project-alpha')
            expect(filterGlobals.group_0).toEqual({
                properties: { name: 'Acme Inc', industry: 'Tech' },
            })
            expect(filterGlobals.group_1).toEqual({
                properties: { name: 'Project Alpha', status: 'active' },
            })
        })

        it('should have empty groups when event has no $groups property', async () => {
            await setupGroups()

            globals.event.properties = {
                $current_url: 'https://posthog.com',
                $lib_version: '1.0.0',
            }

            await insertHogFlow(
                new FixtureHogFlowBuilder()
                    .withTeamId(team.id)
                    .withSimpleWorkflow({
                        trigger: {
                            type: 'event',
                            filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {},
                        },
                    })
                    .build()
            )

            const { invocations } = await processor.processBatch([globals])

            expect(invocations).toHaveLength(1)
            expect(globals.groups).toEqual({})

            // filterGlobals should have null group keys and empty properties
            const filterGlobals = (invocations[0] as any).filterGlobals
            expect(filterGlobals.$group_0).toBeNull()
            expect(filterGlobals.group_0).toEqual({ properties: {} })
        })

        it('should have empty groups when team lacks group_analytics feature', async () => {
            // Don't call setupGroups - team only has data_pipelines by default

            await insertHogFlow(
                new FixtureHogFlowBuilder()
                    .withTeamId(team.id)
                    .withSimpleWorkflow({
                        trigger: {
                            type: 'event',
                            filters: HOG_FILTERS_EXAMPLES.no_filters.filters ?? {},
                        },
                    })
                    .build()
            )

            const { invocations } = await processor.processBatch([globals])

            expect(invocations).toHaveLength(1)
            expect(globals.groups).toEqual({})
        })
    })

    describe('push open tracking', () => {
        it.each([false, true])(
            'emits a push_opened app-metric for a $push_notification_opened event, attributed to its workflow (CDP_HOGFLOW_LOAD_ONLY_RUNNABLE=%s)',
            async (loadOnlyRunnable) => {
                hub.CDP_HOGFLOW_LOAD_ONLY_RUNNABLE = loadOnlyRunnable
                const flow = await _insertHogFlow(
                    hub.postgres,
                    new FixtureHogFlowBuilder()
                        .withTeamId(team.id)
                        .withSimpleWorkflow({ trigger: { type: 'batch', filters: { properties: [] } } })
                        .build()
                )

                const globals = createHogExecutionGlobals({
                    project: { id: team.id } as any,
                    event: {
                        uuid: 'push-open-uuid',
                        event: '$push_notification_opened',
                        properties: {
                            $notification_workflow_id: flow.id,
                            $notification_invocation_id: 'inv-open-1',
                            $notification_action_id: 'push_step_1',
                        },
                    } as any,
                })

                const { backgroundTask } = await processor.processBatch([globals])
                await backgroundTask

                const pushOpened = mockProducerObserver
                    .getProducedKafkaMessagesForTopic('clickhouse_app_metrics2_test')
                    .filter((m: any) => m.value.metric_name === 'push_opened')
                expect(pushOpened).toHaveLength(1)
                expect(pushOpened[0].value).toMatchObject({
                    app_source: 'hog_flow',
                    app_source_id: flow.id,
                    instance_id: 'push_step_1',
                    metric_name: 'push_opened',
                    count: 1,
                })
            }
        )
    })
})
