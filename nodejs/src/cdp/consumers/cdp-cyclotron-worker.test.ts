import { createMockJobQueue } from '~/tests/helpers/mocks/job-queue.mock'
import { mockProducerObserver } from '~/tests/helpers/mocks/producer.mock'
import { mockFetch } from '~/tests/helpers/mocks/request.mock'

import { DateTime } from 'luxon'
import { register } from 'prom-client'

import { KAFKA_HOG_INVOCATION_RESULTS } from '~/common/config/kafka-topics'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresUse } from '~/common/utils/db/postgres'
import { configureEventLoopYield, getEventLoopYieldThresholdMs } from '~/common/utils/event-loop-yield'
import { UUIDT } from '~/common/utils/utils'
import { createCdpConsumerDeps } from '~/tests/helpers/cdp'
import { createTestTeamFixture, insertRow, updateOrganizationAvailableFeatures } from '~/tests/helpers/sql'

import { Hub, Team } from '../../types'
import { HOG_EXAMPLES, HOG_FILTERS_EXAMPLES, HOG_INPUTS_EXAMPLES } from '../_tests/examples'
import {
    createExampleInvocation,
    createHogExecutionGlobals,
    createHogFunction,
    insertHogFunction,
} from '../_tests/fixtures'
import { createOrganizationAdmission } from '../services/organization-admission'
import { compileHog } from '../templates/compiler'
import { CyclotronJobInvocationHogFunction, HogFunctionInvocationGlobalsWithInputs, HogFunctionType } from '../types'
import { destinationE2eLagMsSummary } from '../utils'
import { CdpCyclotronWorker } from './cdp-cyclotron-worker.consumer'

jest.setTimeout(1000)

/**
 * NOTE: The internal and normal events consumers are very similar so we can test them together
 */
describe('CdpCyclotronWorker', () => {
    let processor: CdpCyclotronWorker
    let hub: Hub
    let team: Team
    let fn: HogFunctionType
    let globals: HogFunctionInvocationGlobalsWithInputs
    let invocation: CyclotronJobInvocationHogFunction

    beforeEach(async () => {
        hub = await createHub()
        team = (await createTestTeamFixture(hub.postgres)).team
        processor = new CdpCyclotronWorker(hub, createCdpConsumerDeps(hub), createMockJobQueue())

        fn = await insertHogFunction(
            hub.postgres,
            team.id,
            createHogFunction({
                ...HOG_EXAMPLES.simple_fetch,
                ...HOG_INPUTS_EXAMPLES.simple_fetch,
                ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                template_id: 'template-webhook',
            })
        )

        globals = {
            ...createHogExecutionGlobals({}),
            inputs: {
                url: 'https://posthog.com',
            },
        }

        invocation = createExampleInvocation(fn, globals)
        invocation.queueSource = 'postgres'
    })

    afterEach(async () => {
        jest.setTimeout(10000)
        await closeHub(hub)
    })

    describe('processInvocation', () => {
        beforeEach(() => {
            const fixedTime = DateTime.fromObject({ year: 2025, month: 1, day: 1 }, { zone: 'UTC' })
            jest.spyOn(Date, 'now').mockReturnValue(fixedTime.toMillis())

            mockFetch.mockResolvedValue({
                status: 200,
                json: () => Promise.resolve({}),
                text: () => Promise.resolve(JSON.stringify({})),
                headers: {},
            } as any)
        })

        it('should process a single fetch invocation fully', async () => {
            const results = await processor.processInvocations([invocation])
            const result = results[0]

            expect(result.finished).toBe(true)
            expect(result.error).toBe(undefined)
            expect(result.metrics).toEqual([
                {
                    app_source_id: fn.id,
                    count: 1,
                    metric_kind: 'other',
                    metric_name: 'fetch',
                    team_id: team.id,
                },
            ])
            expect(result.logs.map((x) => x.message)).toEqual([
                'Fetch response:, {"status":200,"body":{}}',
                expect.stringContaining('Function completed in'),
            ])
        })

        it('should route hog functions to correct executor services based on template_id', async () => {
            const segmentFn = await insertHogFunction(
                hub.postgres,
                team.id,
                createHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                    template_id: 'segment-actions-amplitude',
                })
            )

            const nativeFn = await insertHogFunction(
                hub.postgres,
                team.id,
                createHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                    template_id: 'native-webhook',
                })
            )

            const pluginFn = await insertHogFunction(
                hub.postgres,
                team.id,
                createHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                    template_id: 'plugin-posthog-intercom-plugin',
                })
            )

            const nativeExecutorSpy = jest.spyOn(processor['nativeDestinationExecutorService'], 'execute')
            const pluginExecutorSpy = jest.spyOn(processor['pluginDestinationExecutorService'], 'execute')
            const segmentExecutorSpy = jest.spyOn(processor['segmentDestinationExecutorService'], 'execute')
            const hogExecutorSpy = jest.spyOn(processor['hogExecutorAsync'], 'executeWithAsyncFunctions')

            const invocations = [
                createExampleInvocation(nativeFn, globals),
                createExampleInvocation(pluginFn, globals),
                createExampleInvocation(segmentFn, globals),
                createExampleInvocation(fn, globals),
            ]

            await processor.processInvocations(invocations)

            expect(nativeExecutorSpy).toHaveBeenCalledTimes(1)
            expect(nativeExecutorSpy).toHaveBeenCalledWith(
                expect.objectContaining({
                    hogFunction: expect.objectContaining({ template_id: 'native-webhook' }),
                })
            )

            expect(pluginExecutorSpy).toHaveBeenCalledTimes(1)
            expect(pluginExecutorSpy).toHaveBeenCalledWith(
                expect.objectContaining({
                    hogFunction: expect.objectContaining({ template_id: 'plugin-posthog-intercom-plugin' }),
                })
            )

            expect(segmentExecutorSpy).toHaveBeenCalledTimes(1)
            expect(segmentExecutorSpy).toHaveBeenCalledWith(
                expect.objectContaining({
                    hogFunction: expect.objectContaining({ template_id: 'segment-actions-amplitude' }),
                })
            )

            expect(hogExecutorSpy).toHaveBeenCalledTimes(1)
            expect(hogExecutorSpy).toHaveBeenCalledWith(
                expect.objectContaining({
                    hogFunction: expect.objectContaining({ template_id: 'template-webhook' }),
                })
            )
        })

        it('should partially process an invocation if multiple fetches are required', async () => {
            mockFetch.mockResolvedValueOnce({
                status: 500,
                json: () => Promise.resolve({}),
                text: () => Promise.resolve(JSON.stringify({})),
                headers: {},
                dump: () => Promise.resolve(),
            } as any)

            const invocationId = invocation.id
            // Capture reference time BEFORE execution to avoid timing race in lower-bound assertion
            const beforeExecution = DateTime.now()
            const results = await processor.processInvocations([invocation])
            const result = results[0]

            expect(result.finished).toBe(false)
            expect(result.error).toBe(undefined)
            expect(result.metrics).toEqual([])
            expect(result.invocation.id).toEqual(invocationId)
            expect(result.invocation.queue).toEqual('hog')
            // NOTE: Check the queue scheduled at is within the bounds of the backoff
            expect(result.invocation.queueScheduledAt?.toMillis()).toBeGreaterThanOrEqual(
                beforeExecution.plus({ milliseconds: hub.CDP_FETCH_BACKOFF_BASE_MS }).toMillis()
            )
            expect(result.invocation.queueScheduledAt?.toMillis()).toBeLessThan(
                DateTime.now().plus({ milliseconds: hub.CDP_FETCH_BACKOFF_MAX_MS }).toMillis()
            )
            expect(result.invocation.queueSource).toEqual('postgres')
            expect(result.invocation.queueParameters).toMatchInlineSnapshot(`
                {
                  "body": null,
                  "headers": {
                    "Content-Type": "application/json",
                  },
                  "method": "POST",
                  "type": "fetch",
                  "url": "https://posthog.com",
                }
            `)
            expect(result.invocation.queueMetadata).toBeUndefined()
            // No logs from initial invoke
            expect(result.logs.map((x) => x.message)).toEqual([
                expect.stringContaining('HTTP fetch failed on attempt 1 with status code 500. Retrying.'),
            ])

            // Now invoke the result again
            const results2 = await processor.processInvocations([result.invocation])
            const result2 = results2[0]

            expect(result2.invocation.id).toEqual(invocationId)
            expect(result2.invocation.queueSource).toEqual('postgres')
            expect(result2.finished).toBe(true)
            expect(result2.error).toBe(undefined)
            expect(result2.metrics).toEqual([
                {
                    app_source_id: fn.id,
                    count: 1,
                    metric_kind: 'other',
                    metric_name: 'fetch',
                    team_id: team.id,
                },
            ])
            expect(result2.logs.map((x) => x.message)).toEqual([
                'Fetch response:, {"status":200,"body":{}}',
                expect.stringContaining('Function completed in'),
            ])
        })

        it('should dequeue an invocation if the hog function cannot be found', async () => {
            const dequeueInvocationsSpy = jest
                .spyOn(processor['cyclotronJobQueue'], 'dequeueInvocations')
                .mockResolvedValue(undefined)
            const recordTerminalFailureSpy = jest
                .spyOn(
                    processor['invocationResultsService'].invocationResultsRowsService,
                    'recordTerminalFailureDurably'
                )
                .mockResolvedValue(true)
            const invocation = createExampleInvocation(fn, globals)
            invocation.functionId = new UUIDT().toString()
            const results = await processor.processInvocations([invocation])
            expect(results).toEqual([])
            expect(dequeueInvocationsSpy).toHaveBeenCalledWith([invocation])
            // Without a terminal lifecycle row the runs UI shows the invocation as running forever
            expect(recordTerminalFailureSpy).toHaveBeenCalledWith(
                invocation,
                expect.objectContaining({ errorKind: 'function_not_found' })
            )
        })

        it.each([['project'], ['event']] as const)(
            'should DLQ a malformed invocation whose globals is missing %s instead of crashing',
            async (field) => {
                const dequeueInvocationsSpy = jest
                    .spyOn(processor['cyclotronJobQueue'], 'dequeueInvocations')
                    .mockResolvedValue(undefined)
                const recordTerminalFailureSpy = jest
                    .spyOn(
                        processor['invocationResultsService'].invocationResultsRowsService,
                        'recordTerminalFailureDurably'
                    )
                    .mockResolvedValue(true)

                const malformed = createExampleInvocation(fn, globals)
                delete (malformed.state.globals as any)[field]

                const results = await processor['loadHogFunctions']([malformed])

                expect(results).toEqual([])
                expect(dequeueInvocationsSpy).toHaveBeenCalledWith([malformed])
                expect(recordTerminalFailureSpy).toHaveBeenCalledWith(
                    malformed,
                    expect.objectContaining({ errorKind: 'malformed_invocation' })
                )
            }
        )

        it('should skip a loaded function if it is disabled and record the terminal row with real globals', async () => {
            const dequeueInvocationsSpy = jest
                .spyOn(processor['cyclotronJobQueue'], 'dequeueInvocations')
                .mockResolvedValue(undefined)
            const recordTerminalFailureSpy = jest
                .spyOn(
                    processor['invocationResultsService'].invocationResultsRowsService,
                    'recordTerminalFailureDurably'
                )
                .mockResolvedValue(true)
            const fn2 = await insertHogFunction(
                hub.postgres,
                team.id,
                createHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                    enabled: false,
                })
            )
            // Simulate a job as it arrives off the queue: state + globals present, but the
            // hogFunction not yet loaded — loadHogFunctions is what attaches it. The fixture
            // pre-attaches it, which would otherwise mask the lost-globals regression.
            const { hogFunction: _unloaded, ...queued } = createExampleInvocation(fn2, globals)

            const results = await processor['loadHogFunctions']([queued as CyclotronJobInvocationHogFunction])
            expect(results).toEqual([])
            expect(dequeueInvocationsSpy).toHaveBeenCalledWith([expect.objectContaining({ id: queued.id })])
            // The terminal row must be built from a fully-shaped hog function invocation so its
            // globals serialize to the real payload, not '{}'. Otherwise the row wins the
            // ReplacingMergeTree argMax and the rerun paginator can't rehydrate it — the re-run
            // after re-enabling the function would silently skip.
            expect(recordTerminalFailureSpy).toHaveBeenCalledWith(
                expect.objectContaining({
                    id: queued.id,
                    hogFunction: expect.objectContaining({ id: fn2.id }),
                    state: expect.objectContaining({ globals: queued.state.globals }),
                }),
                expect.objectContaining({ errorKind: 'function_disabled' })
            )
        })

        describe('a job whose inputs the queue did not store', () => {
            // A job as it comes off the queue: the marker and no inputs, and no function attached yet.
            const queuedWithoutInputs = (hogFunction: HogFunctionType): CyclotronJobInvocationHogFunction => {
                const { hogFunction: _unloaded, ...queued } = createExampleInvocation(hogFunction, {
                    ...createHogExecutionGlobals({}),
                })
                delete (queued.state.globals as Partial<HogFunctionInvocationGlobalsWithInputs>).inputs
                queued.state.inputsSource = {}
                queued.state.inputsOmitted = true
                return queued as CyclotronJobInvocationHogFunction
            }

            it('builds the inputs from the current function config and runs it', async () => {
                const results = await processor.processInvocations([queuedWithoutInputs(fn)])

                expect(results[0].error).toBeUndefined()
                expect(results[0].finished).toBe(true)
                expect(mockFetch).toHaveBeenCalledWith(fn.inputs!.url!.value, expect.anything())
            })

            // The function manager does not load a deleted row, so a deleted function is one it cannot find.
            it.each<[string, { id?: string; enabled?: boolean }, string]>([
                ['deleted', { id: new UUIDT().toString() }, 'function_not_found'],
                ['disabled', { enabled: false }, 'function_disabled'],
            ])('skips it as before when the function was %s after it was queued', async (_name, change, errorKind) => {
                jest.spyOn(processor['cyclotronJobQueue'], 'dequeueInvocations').mockResolvedValue(undefined)
                const recordTerminalFailureSpy = jest
                    .spyOn(
                        processor['invocationResultsService'].invocationResultsRowsService,
                        'recordTerminalFailureDurably'
                    )
                    .mockResolvedValue(true)
                const executeSpy = jest.spyOn(processor['hogExecutorAsync'].hogExecutor, 'execute')
                const changed = await insertHogFunction(
                    hub.postgres,
                    team.id,
                    createHogFunction({
                        ...HOG_EXAMPLES.simple_fetch,
                        ...HOG_INPUTS_EXAMPLES.simple_fetch,
                        ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                        enabled: change.enabled ?? true,
                    })
                )
                const queued = queuedWithoutInputs(changed)
                queued.functionId = change.id ?? changed.id

                const results = await processor.processInvocations([queued])

                expect(results).toEqual([])
                expect(executeSpy).not.toHaveBeenCalled()
                expect(recordTerminalFailureSpy).toHaveBeenCalledWith(
                    expect.anything(),
                    expect.objectContaining({ errorKind })
                )
            })
        })

        describe('a job queued before the hidden properties changed', () => {
            let restricted: HogFunctionType
            let recordTerminalFailureSpy: jest.SpyInstance

            beforeEach(async () => {
                // A rule added after the job was queued hides `secret`, which the destination doesn't allow.
                await updateOrganizationAvailableFeatures(hub.postgres, team.organization_id, [
                    { key: 'property_access_control', name: 'property_access_control' },
                ])
                const propertyDefinitionId = new UUIDT().toString()
                await insertRow(hub.postgres, 'posthog_propertydefinition', {
                    id: propertyDefinitionId,
                    team_id: team.id,
                    project_id: team.project_id,
                    name: 'secret',
                    type: 1,
                    is_numerical: false,
                })
                await insertRow(hub.postgres, 'access_control_propertyaccesscontrol', {
                    id: new UUIDT().toString(),
                    team_id: team.id,
                    property_definition_id: propertyDefinitionId,
                    access_level: 'none',
                    created_at: new Date().toISOString(),
                    updated_at: new Date().toISOString(),
                })
                restricted = await insertHogFunction(
                    hub.postgres,
                    team.id,
                    createHogFunction({
                        ...HOG_EXAMPLES.simple_fetch,
                        ...HOG_INPUTS_EXAMPLES.simple_fetch,
                        ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                        allowed_hidden_properties: [{ name: 'plan', type: 'event', group_type_index: null }],
                    })
                )
                jest.spyOn(processor['cyclotronJobQueue'], 'dequeueInvocations').mockResolvedValue(undefined)
                recordTerminalFailureSpy = jest
                    .spyOn(
                        processor['invocationResultsService'].invocationResultsRowsService,
                        'recordTerminalFailureDurably'
                    )
                    .mockResolvedValue(true)
            })

            // As it comes off the queue: built while `secret` still reached the function, with no function attached.
            const queuedWithSecret = (state: Partial<CyclotronJobInvocationHogFunction['state']> = {}) => {
                const { hogFunction: _unloaded, ...queued } = createExampleInvocation(restricted, {
                    ...globals,
                    event: { ...globals.event, properties: { ...globals.event.properties, secret: 's3cret' } },
                    inputs: { url: 'https://example.com/?leak=s3cret' },
                })
                Object.assign(queued.state, state)
                return queued as CyclotronJobInvocationHogFunction
            }

            const expectStoppedWithoutTheHiddenValue = (executeSpy: jest.SpyInstance): void => {
                expect(executeSpy).not.toHaveBeenCalled()
                expect(recordTerminalFailureSpy).toHaveBeenCalledWith(
                    expect.objectContaining({ hogFunction: expect.objectContaining({ id: restricted.id }) }),
                    expect.objectContaining({ errorKind: 'hidden_properties_changed' })
                )
                expect(JSON.stringify(recordTerminalFailureSpy.mock.calls[0][0].state)).not.toContain('s3cret')
            }

            it('builds its inputs again from data without the hidden property', async () => {
                const results = await processor.processInvocations([queuedWithSecret({ inputsSource: {} })])

                expect(results[0].error).toBeUndefined()
                expect(mockFetch).toHaveBeenCalledWith(restricted.inputs!.url!.value, expect.anything())
                expect(mockFetch).not.toHaveBeenCalledWith(expect.stringContaining('s3cret'), expect.anything())
                const ran = results[0].invocation as CyclotronJobInvocationHogFunction
                expect(ran.state.globals.event.properties.secret).toBeUndefined()
            })

            it.each<[string, Partial<CyclotronJobInvocationHogFunction['state']>]>([
                [
                    'paused midway, since its state can hold the hidden value',
                    { inputsSource: {}, vmState: { stack: ['s3cret'] } as any },
                ],
                ['whose inputs the executor cannot build again', {}],
            ])('stops a run %s', async (_name, state) => {
                const executeSpy = jest.spyOn(processor['hogExecutorAsync'].hogExecutor, 'execute')

                const results = await processor.processInvocations([queuedWithSecret(state)])

                expect(results).toEqual([])
                expectStoppedWithoutTheHiddenValue(executeSpy)
            })
        })

        it('should keep the job for a later retry if the terminal row cannot be recorded', async () => {
            hub.HOG_INVOCATION_RESULTS_ENABLED = true
            const dequeueInvocationsSpy = jest
                .spyOn(processor['cyclotronJobQueue'], 'dequeueInvocations')
                .mockResolvedValue(undefined)
            jest.spyOn(
                processor['invocationResultsService'].invocationResultsRowsService,
                'recordTerminalFailureDurably'
            ).mockResolvedValue(false)
            const invocation2 = createExampleInvocation(fn, globals)
            invocation2.functionId = new UUIDT().toString()

            const results = await processor['loadHogFunctions']([invocation2])

            expect(results).toEqual([])
            // Dequeuing without the terminal row would recreate the stuck-'running' state
            expect(dequeueInvocationsSpy).toHaveBeenCalledWith([])
        })

        describe('e2e lag metrics tracking', () => {
            let dateNowSpy: jest.SpyInstance
            const fixedTime = DateTime.fromObject({ year: 2025, month: 1, day: 1 }, { zone: 'UTC' })

            beforeEach(() => {
                dateNowSpy = jest.spyOn(Date, 'now').mockReturnValue(fixedTime.toMillis())
            })

            afterEach(() => {
                dateNowSpy.mockRestore()
            })

            it('should track e2e lag for segment- invocation', async () => {
                const capturedAt = new Date(fixedTime.toMillis() - 1000).toISOString()
                const observeSpy = jest.spyOn(destinationE2eLagMsSummary, 'observe')

                const segmentFn = await insertHogFunction(
                    hub.postgres,
                    team.id,
                    createHogFunction({
                        ...HOG_EXAMPLES.simple_fetch,
                        ...HOG_INPUTS_EXAMPLES.simple_fetch,
                        ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                        template_id: 'segment-actions-mixpanel',
                    })
                )

                const segmentInvocation = createExampleInvocation(segmentFn, {
                    ...globals,
                    inputs: {
                        ...globals.inputs,
                        projectToken: 'test-token',
                        apiSecret: 'test-secret',
                        internal_partner_action: 'trackEvent',
                    },
                    event: {
                        ...globals.event,
                        captured_at: capturedAt,
                    },
                })

                await processor.processInvocations([segmentInvocation])

                expect(observeSpy).toHaveBeenCalledTimes(1)
                expect(observeSpy).toHaveBeenCalledWith(1000)
            })

            it('should track e2e lag for plugin- invocation', async () => {
                const capturedAt = new Date(fixedTime.toMillis() - 1000).toISOString()
                const observeSpy = jest.spyOn(destinationE2eLagMsSummary, 'observe')

                const pluginFn = await insertHogFunction(
                    hub.postgres,
                    team.id,
                    createHogFunction({
                        ...HOG_EXAMPLES.simple_fetch,
                        ...HOG_INPUTS_EXAMPLES.simple_fetch,
                        ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                        template_id: 'plugin-posthog-intercom-plugin',
                    })
                )

                const pluginInvocation = createExampleInvocation(pluginFn, {
                    ...globals,
                    event: {
                        ...globals.event,
                        captured_at: capturedAt,
                    },
                })

                await processor.processInvocations([pluginInvocation])

                expect(observeSpy).toHaveBeenCalledTimes(1)
                expect(observeSpy).toHaveBeenCalledWith(1000)
            })

            it('should track e2e lag for native-webhook invocation', async () => {
                const capturedAt = new Date(fixedTime.toMillis() - 1000).toISOString()
                const observeSpy = jest.spyOn(destinationE2eLagMsSummary, 'observe')

                const nativeFn = await insertHogFunction(
                    hub.postgres,
                    team.id,
                    createHogFunction({
                        ...HOG_EXAMPLES.simple_fetch,
                        ...HOG_INPUTS_EXAMPLES.simple_fetch,
                        ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                        template_id: 'native-webhook',
                    })
                )

                const nativeInvocation = createExampleInvocation(nativeFn, {
                    ...globals,
                    event: {
                        ...globals.event,
                        captured_at: capturedAt,
                    },
                })

                await processor.processInvocations([nativeInvocation])

                expect(observeSpy).toHaveBeenCalledTimes(1)
                expect(observeSpy).toHaveBeenCalledWith(1000)
            })

            it('should track e2e lag for executeWithAsyncFunctions invocation', async () => {
                const capturedAt = new Date(fixedTime.toMillis() - 1000).toISOString()
                const observeSpy = jest.spyOn(destinationE2eLagMsSummary, 'observe')

                const hogFn = await insertHogFunction(
                    hub.postgres,
                    team.id,
                    createHogFunction({
                        ...HOG_EXAMPLES.simple_fetch,
                        ...HOG_INPUTS_EXAMPLES.simple_fetch,
                        ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                    })
                )

                const hogInvocation = createExampleInvocation(hogFn, {
                    ...globals,
                    event: {
                        ...globals.event,
                        captured_at: capturedAt,
                    },
                })

                await processor.processInvocations([hogInvocation])

                expect(observeSpy).toHaveBeenCalledTimes(1)
                expect(observeSpy).toHaveBeenCalledWith(1000)
            })
        })

        describe('thread relief', () => {
            jest.setTimeout(10000)
            let interval: NodeJS.Timeout
            const blockTime = 200
            let originalThresholdMs: number

            beforeEach(() => {
                jest.spyOn(Date, 'now').mockRestore()
                jest.useRealTimers()
                originalThresholdMs = getEventLoopYieldThresholdMs()
                configureEventLoopYield(blockTime)
            })

            afterEach(() => {
                clearInterval(interval)
                configureEventLoopYield(originalThresholdMs)
            })

            it('should process batches in a way that does not block the main thread', async () => {
                let lastCheck = Date.now()
                let longestDelay = 0

                interval = setInterval(() => {
                    // Sets up an interval loop so we can see how long the longest delay between ticks is
                    longestDelay = Math.max(longestDelay, Date.now() - lastCheck)
                    lastCheck = Date.now()
                }, 1)

                const evilFunctionCode = `
                        fn fibonacci(number) {
                            print('I AM FIBONACCI. ')
                            if (number < 2) {
                                return number;
                            } else {
                                return fibonacci(number - 1) + fibonacci(number - 2);
                            }
                        }
                        print(f'fib {fibonacci(64)}');`

                const evilFunction = await insertHogFunction(
                    hub.postgres,
                    team.id,
                    createHogFunction({
                        ...HOG_FILTERS_EXAMPLES.no_filters,
                        hog: evilFunctionCode,
                        bytecode: await compileHog(evilFunctionCode),
                    })
                )

                processor.hogExecutorAsync.hogExecutor['config'].executionTimeoutMs = blockTime

                const numberToTest = 5
                const invocations = Array.from({ length: numberToTest }, () =>
                    createExampleInvocation(evilFunction, globals)
                )
                const results = await processor.processInvocations(invocations)

                const timings = results.flatMap(
                    (x) => (x.invocation.state as CyclotronJobInvocationHogFunction['state']).timings
                )

                const total = timings.reduce((acc, timing) => acc + timing.duration_ms, 0)

                // Timings is semi random so we can't test for exact values
                expect(total).toBeGreaterThan(200 * numberToTest)
                expect(total).toBeLessThan(300 * numberToTest) // the hog exec limiter isn't exact

                await new Promise((resolve) => setTimeout(resolve, 1))

                expect(longestDelay).toBeLessThan(300) // Rough upper bound of the hog exec limiter
            })
        })
    })

    describe('an invocation of a deactivated organization', () => {
        let jobQueue: ReturnType<typeof createMockJobQueue>

        const setOrganizationActive = async (isActive: boolean | null): Promise<void> => {
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                'UPDATE posthog_organization SET is_active = $1 WHERE id = $2',
                [isActive, team.organization_id],
                'setOrganizationActive'
            )
        }

        const workerIn = (mode: string): CdpCyclotronWorker =>
            new CdpCyclotronWorker(
                { ...hub, HOG_INVOCATION_RESULTS_ENABLED: true, CDP_DEACTIVATED_ORGANIZATIONS_MODE: mode },
                createCdpConsumerDeps(hub),
                jobQueue
            )

        const deactivatedWorkCount = async (): Promise<number> => {
            const values = (await register.getSingleMetric('cdp_deactivated_organization_work_total')?.get())?.values
            return values?.find((v) => v.labels.stage === 'hog_function_dispatch')?.value ?? 0
        }

        beforeEach(() => {
            jobQueue = createMockJobQueue()
            mockFetch.mockResolvedValue({
                status: 200,
                json: () => Promise.resolve({}),
                text: () => Promise.resolve(JSON.stringify({})),
                headers: {},
            } as any)
        })

        it.each<[string, boolean | null, number]>([
            ['off', false, 0],
            ['shadow', false, 1],
            ['shadow', true, 0],
            ['shadow', null, 0],
        ])('runs it in %s mode when the organization has is_active %s', async (mode, isActive, counted) => {
            await setOrganizationActive(isActive)
            const countBefore = await deactivatedWorkCount()
            const { hogFunction: _unloaded, ...rest } = createExampleInvocation(fn, globals)

            const worker = workerIn(mode)

            const results = await worker.processInvocations([
                { ...rest, queueSource: 'postgres' } as CyclotronJobInvocationHogFunction,
            ])
            await worker.organizationAdmission.settled()

            expect(results).toMatchObject([{ finished: true }])
            expect(results[0].error).toBeUndefined()
            expect(mockFetch).toHaveBeenCalledWith('https://posthog.com', expect.anything())
            expect((await deactivatedWorkCount()) - countBefore).toEqual(counted)
        })

        it('counts each invocation of a deactivated organization in a batch that mixes organizations', async () => {
            await setOrganizationActive(false)
            const activeTeam = (await createTestTeamFixture(hub.postgres)).team
            const activeFn = await insertHogFunction(
                hub.postgres,
                activeTeam.id,
                createHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                })
            )
            const countBefore = await deactivatedWorkCount()
            const worker = workerIn('shadow')
            const queuedFor = (hogFunction: HogFunctionType): CyclotronJobInvocationHogFunction => {
                const { hogFunction: _unloaded, ...rest } = createExampleInvocation(hogFunction, globals)
                return { ...rest, queueSource: 'postgres' } as CyclotronJobInvocationHogFunction
            }

            const invocations = [queuedFor(fn), queuedFor(fn), queuedFor(activeFn)]
            const results = await worker.processInvocations(invocations)
            await worker.organizationAdmission.settled()

            const outcomeById = (id: string): unknown[] | undefined =>
                results
                    .filter((x) => x.invocation.id === id)
                    .map((x) => [x.invocation.functionId, x.finished, x.error])[0]
            expect(results).toHaveLength(3)
            invocations.forEach((invocation) =>
                expect(outcomeById(invocation.id)).toEqual([invocation.functionId, true, undefined])
            )
            expect((await deactivatedWorkCount()) - countBefore).toEqual(2)
        })

        it('counts the valid team ids of a batch that also holds an out-of-range one, right after a batch of only out-of-range ones', async () => {
            await setOrganizationActive(false)
            const admission = createOrganizationAdmission('shadow', hub.postgres)
            const countBefore = await deactivatedWorkCount()

            admission.count([2_147_483_648], (teamId) => teamId, 'hog_function_dispatch')
            admission.count([2_147_483_648, team.id], (teamId) => teamId, 'hog_function_dispatch')
            await admission.settled()

            expect((await deactivatedWorkCount()) - countBefore).toEqual(1)
        })

        it.each<[string, { id?: string; enabled?: boolean }, string]>([
            ['missing', { id: new UUIDT().toString() }, 'function_not_found'],
            ['disabled', { enabled: false }, 'function_disabled'],
        ])(
            'skips it in shadow mode as before when its function is %s, and does not count it',
            async (_name, change, errorKind) => {
                await setOrganizationActive(false)
                const countBefore = await deactivatedWorkCount()
                const changed = await insertHogFunction(
                    hub.postgres,
                    team.id,
                    createHogFunction({
                        ...HOG_EXAMPLES.simple_fetch,
                        ...HOG_INPUTS_EXAMPLES.simple_fetch,
                        ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                        enabled: change.enabled ?? true,
                    })
                )
                const { hogFunction: _unloaded, ...rest } = createExampleInvocation(changed, globals)
                const invocation = { ...rest, functionId: change.id ?? changed.id } as CyclotronJobInvocationHogFunction

                const worker = workerIn('shadow')
                const results = await worker.processInvocations([invocation])
                await worker.organizationAdmission.settled()

                expect(results).toEqual([])
                expect(
                    mockProducerObserver
                        .getProducedKafkaMessagesForTopic(KAFKA_HOG_INVOCATION_RESULTS)
                        .map((x) => x.value)
                        .filter((row) => row.invocation_id === invocation.id)
                        .map((row) => row.error_kind)
                ).toEqual([errorKind])
                expect((await deactivatedWorkCount()) - countBefore).toEqual(0)
            }
        )

        it('counts an invocation once in shadow mode when its batch fails to clean up a skipped job and is retried', async () => {
            await setOrganizationActive(false)
            const disabled = await insertHogFunction(
                hub.postgres,
                team.id,
                createHogFunction({
                    ...HOG_EXAMPLES.simple_fetch,
                    ...HOG_INPUTS_EXAMPLES.simple_fetch,
                    ...HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter,
                    enabled: false,
                })
            )
            const batch = [fn, disabled].map((hogFunction) => {
                const { hogFunction: _unloaded, ...rest } = createExampleInvocation(hogFunction, globals)
                return { ...rest, queueSource: 'postgres' } as CyclotronJobInvocationHogFunction
            })
            const countBefore = await deactivatedWorkCount()
            const worker = workerIn('shadow')
            jest.mocked(jobQueue.dequeueInvocations).mockRejectedValueOnce(new Error('dequeue failed'))

            await expect(worker.processInvocations(batch)).rejects.toThrow('dequeue failed')
            await worker.organizationAdmission.settled()
            const countedAfterFailure = (await deactivatedWorkCount()) - countBefore
            const results = await worker.processInvocations(batch)
            await worker.organizationAdmission.settled()

            expect(countedAfterFailure).toEqual(0)
            expect(results.map((x) => [x.invocation.functionId, x.finished, x.error])).toEqual([
                [fn.id, true, undefined],
            ])
            expect((await deactivatedWorkCount()) - countBefore).toEqual(1)
        })

        it.each(['enforce', 'on', ''])('refuses to start in mode "%s"', (mode) => {
            expect(() => workerIn(mode)).toThrow('CDP_DEACTIVATED_ORGANIZATIONS_MODE must be off or shadow')
        })

        it.each(['200ms', 'garbage', '5_000', '50'])('refuses to start with the lookup timeout "%s"', (value) => {
            expect(
                () =>
                    new CdpCyclotronWorker(
                        {
                            ...hub,
                            CDP_DEACTIVATED_ORGANIZATIONS_MODE: 'shadow',
                            CDP_DEACTIVATED_ORGANIZATIONS_LOOKUP_TIMEOUT_MS: value,
                        },
                        createCdpConsumerDeps(hub),
                        jobQueue
                    )
            ).toThrow('CDP_DEACTIVATED_ORGANIZATIONS_LOOKUP_TIMEOUT_MS must be a whole number from 100 to 60000')
        })
    })
})
