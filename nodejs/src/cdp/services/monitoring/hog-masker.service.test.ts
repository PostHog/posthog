import { randomUUID } from 'crypto'

import { HogFlow } from '~/cdp/schema/hogflow'
import { defaultConfig } from '~/common/config/config'
import { RedisV2, createRedisV2PoolFromConfig } from '~/common/redis/redis-v2'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { delay } from '~/common/utils/utils'
import { Hub } from '~/types'

import { HOG_FLOW_MASK_EXAMPLES, HOG_MASK_EXAMPLES } from '../../_tests/examples'
import { createExampleInvocation, createHogExecutionGlobals, createHogFunction } from '../../_tests/fixtures'
import { createExampleHogFlowInvocation } from '../../_tests/fixtures-hogflows'
import { createCdpValkeyShadowPools } from '../../cdp-services'
import { CyclotronJobInvocationHogFlow, CyclotronJobInvocationHogFunction, HogFunctionType } from '../../types'
import { setHogBytecodeSignatureConfig, signBytecode } from '../../utils/hog-bytecode-signature'
import { BASE_REDIS_KEY, HogMaskerService } from './hog-masker.service'

const mockNow: jest.SpyInstance = jest.spyOn(Date, 'now')

describe('HogMasker', () => {
    jest.retryTimes(3, { logErrorsBeforeRetry: true })
    describe('integration', () => {
        let now: number
        let hub: Hub
        let masker: HogMaskerService
        let redis: RedisV2
        let valkey: RedisV2
        let testRunId: string

        beforeEach(async () => {
            hub = await createHub()
            now = 1720000000000
            testRunId = randomUUID()
            mockNow.mockReturnValue(now)

            redis = createRedisV2PoolFromConfig({
                connection: hub.CDP_REDIS_HOST
                    ? {
                          url: hub.CDP_REDIS_HOST,
                          options: { port: hub.CDP_REDIS_PORT, password: hub.CDP_REDIS_PASSWORD },
                      }
                    : { url: hub.REDIS_URL },
                poolMinSize: hub.REDIS_POOL_MIN_SIZE,
                poolMaxSize: hub.REDIS_POOL_MAX_SIZE,
            })
            valkey = createCdpValkeyShadowPools(hub, 'hog-masker-test').writer
            masker = new HogMaskerService(redis, valkey)
        })

        const advanceTime = (ms: number) => {
            now += ms
            mockNow.mockReturnValue(now)
        }

        const reallyAdvanceTime = async (ms: number) => {
            advanceTime(ms)
            await delay(ms)
        }

        afterEach(async () => {
            await closeHub(hub)
            jest.clearAllMocks()
        })

        it('should return all functions without masks', async () => {
            const normalFunction = createHogFunction({})
            const invocations = [createExampleInvocation(normalFunction)]
            const res = await masker.filterByMasking(invocations)

            expect(res.notMasked).toHaveLength(1)
            expect(res.masked).toEqual([])
        })

        it('does not run an invocation whose masking program is refused in enforce mode', async () => {
            const key = 'masker-test-key'
            const signed = createHogFunction({
                masking: {
                    ...HOG_MASK_EXAMPLES.all.masking!,
                    bytecode_sig: signBytecode(1, HOG_MASK_EXAMPLES.all.masking!.bytecode, key),
                },
            })
            const unsigned = createHogFunction({ ...HOG_MASK_EXAMPLES.all })
            setHogBytecodeSignatureConfig({ mode: 'enforce', keys: [key] })
            try {
                const res = await masker.filterByMasking([
                    createExampleInvocation(unsigned),
                    createExampleInvocation(signed),
                ])

                expect(res.masked.map((item) => item.functionId)).toEqual([unsigned.id])
                expect(res.notMasked.map((item) => item.functionId)).toEqual([signed.id])
            } finally {
                setHogBytecodeSignatureConfig({ mode: 'metric', keys: defaultConfig.HOG_BYTECODE_SIGNING_KEYS })
            }
        })

        it('supports hog flow invocations without trigger_masking', async () => {
            const hogFlow: HogFlow = {
                id: `flow_1-${testRunId}`,
                team_id: 1,
                name: 'Test Flow',
                version: 1,
                actions: [],
                status: 'active',
                trigger: {
                    type: 'event',
                    filters: {
                        events: [],
                    },
                },
                trigger_masking: null,
                exit_condition: 'exit_only_at_end',
                edges: [],
            }
            const invocation = createExampleHogFlowInvocation(hogFlow)
            const res = await masker.filterByMasking([invocation])
            expect(res.notMasked).toHaveLength(1)
            expect(res.masked).toHaveLength(0)
        })

        it('should only allow one invocation call when masked for one function', async () => {
            const functionWithAllMasking = createHogFunction({
                ...HOG_MASK_EXAMPLES.all,
            })

            const invocation1 = createExampleInvocation(
                functionWithAllMasking,
                createHogExecutionGlobals({ event: { uuid: '1' } as any })
            )
            const invocation2 = createExampleInvocation(
                functionWithAllMasking,
                createHogExecutionGlobals({ event: { uuid: '2' } as any })
            )
            const invocation3 = createExampleInvocation(
                functionWithAllMasking,
                createHogExecutionGlobals({ event: { uuid: '3' } as any })
            )
            const invocations = [invocation1, invocation2, invocation3]

            const res = await masker.filterByMasking(invocations)
            expect(res.notMasked).toHaveLength(1)
            expect(res.masked).toHaveLength(2)
            expect(res.notMasked[0].state?.globals).toEqual(invocation1.state.globals)
            expect(res.masked[0].state?.globals).toEqual(invocation2.state.globals)
            expect(res.masked[1].state?.globals).toEqual(invocation3.state.globals)

            const res2 = await masker.filterByMasking(invocations)
            expect(res2.notMasked).toHaveLength(0)
            expect(res2.masked).toHaveLength(3)
        })

        it('allow multiple functions for the same globals', async () => {
            const functionWithAllMasking = createHogFunction({
                ...HOG_MASK_EXAMPLES.all,
            })
            const functionWithAllMasking2 = createHogFunction({
                ...HOG_MASK_EXAMPLES.all,
            })
            const functionWithNoMasking = createHogFunction({})
            const globals = createHogExecutionGlobals()
            const invocations = [
                createExampleInvocation(functionWithAllMasking, globals),
                createExampleInvocation(functionWithAllMasking2, globals),
                createExampleInvocation(functionWithNoMasking, globals),
            ]

            const res = await masker.filterByMasking(invocations)
            expect(res.notMasked).toHaveLength(3)
            expect(res.masked).toHaveLength(0)

            const res2 = await masker.filterByMasking(invocations)
            expect(res2.notMasked).toHaveLength(1)
            expect(res2.masked).toHaveLength(2)
            expect((res2.notMasked[0] as CyclotronJobInvocationHogFunction).hogFunction).toEqual(functionWithNoMasking)
            expect((res2.masked[0] as CyclotronJobInvocationHogFunction).hogFunction).toEqual(functionWithAllMasking)
            expect((res2.masked[1] as CyclotronJobInvocationHogFunction).hogFunction).toEqual(functionWithAllMasking2)
        })

        describe('ttl', () => {
            let hogFunctionPerson: HogFunctionType
            let hogFunctionAll: HogFunctionType
            let hogFunctionPersonAndEvent: HogFunctionType

            beforeEach(() => {
                hogFunctionPerson = createHogFunction({
                    masking: {
                        ...HOG_MASK_EXAMPLES.person.masking!,
                        ttl: 1,
                    },
                })

                hogFunctionPersonAndEvent = createHogFunction({
                    masking: {
                        ...HOG_MASK_EXAMPLES.personAndEvent.masking!,
                        ttl: 1,
                    },
                })

                hogFunctionAll = createHogFunction({
                    masking: {
                        ...HOG_MASK_EXAMPLES.all.masking!,
                        ttl: 1,
                    },
                })
            })
            it('should re-allow after the ttl expires', async () => {
                const invocations = [createExampleInvocation(hogFunctionAll)]
                expect((await masker.filterByMasking(invocations)).notMasked).toHaveLength(1)
                expect((await masker.filterByMasking(invocations)).notMasked).toHaveLength(0)
                expect((await masker.filterByMasking(invocations)).notMasked).toHaveLength(0)
                await reallyAdvanceTime(1000)
                expect((await masker.filterByMasking(invocations)).notMasked).toHaveLength(1)
                expect((await masker.filterByMasking(invocations)).notMasked).toHaveLength(0)
            })

            it('should mask with custom hog hash', async () => {
                const globals1 = createHogExecutionGlobals({
                    person: { id: '1' } as any,
                    event: { event: '$pageview' } as any,
                })
                const globals2 = createHogExecutionGlobals({
                    person: { id: '2' } as any,
                    event: { event: '$autocapture' } as any,
                })
                const globals3 = createHogExecutionGlobals({
                    person: { id: '2' } as any,
                    event: { event: '$pageview' } as any,
                })

                const invocations = [
                    createExampleInvocation(hogFunctionPerson, globals1),
                    createExampleInvocation(hogFunctionAll, globals1),
                    createExampleInvocation(hogFunctionPersonAndEvent, globals1),
                    createExampleInvocation(hogFunctionPerson, globals2),
                    createExampleInvocation(hogFunctionAll, globals2),
                    createExampleInvocation(hogFunctionPersonAndEvent, globals2),
                    createExampleInvocation(hogFunctionPersonAndEvent, globals3),
                ]
                const res = await masker.filterByMasking(invocations)
                expect(res.masked.length).toEqual(1)
                expect(res.notMasked.length).toEqual(6)
                const res2 = await masker.filterByMasking(invocations)
                expect(res2.masked.length).toEqual(7)
                expect(res2.notMasked.length).toEqual(0)
            })

            it('should mask until threshold passed', async () => {
                hogFunctionAll.masking!.threshold = 5

                const invocation = createExampleInvocation(hogFunctionAll)
                // First one goes through
                expect((await masker.filterByMasking([invocation])).notMasked).toHaveLength(1)

                // Next 4 should be masked
                expect((await masker.filterByMasking([invocation])).notMasked).toHaveLength(0)
                expect((await masker.filterByMasking([invocation])).notMasked).toHaveLength(0)
                expect((await masker.filterByMasking([invocation])).notMasked).toHaveLength(0)
                expect((await masker.filterByMasking([invocation])).notMasked).toHaveLength(0)
                // Now we have hit the threshold so it should not be masked
                expect((await masker.filterByMasking([invocation])).notMasked).toHaveLength(1)
                // Next 4 should be masked
                expect((await masker.filterByMasking([invocation])).notMasked).toHaveLength(0)
                expect((await masker.filterByMasking([invocation])).notMasked).toHaveLength(0)
                expect((await masker.filterByMasking([invocation])).notMasked).toHaveLength(0)
                expect((await masker.filterByMasking([invocation])).notMasked).toHaveLength(0)
                // Again the Nth one shouldn't be masked
                expect((await masker.filterByMasking([invocation])).notMasked).toHaveLength(1)
            })

            it('should mask threshold based in a batch', async () => {
                hogFunctionAll.masking!.threshold = 5
                hogFunctionAll.masking!.ttl = 10

                // If we have 10 invocations in a batch then we should have 2 invocations that are not masked
                expect(
                    (await masker.filterByMasking(Array(10).fill(createExampleInvocation(hogFunctionAll)))).notMasked
                ).toHaveLength(2)

                // Next one should cross the threshold
                expect(
                    (await masker.filterByMasking([createExampleInvocation(hogFunctionAll)])).notMasked
                ).toHaveLength(1)
            })

            describe('calendar day masking', () => {
                it.each([
                    {
                        name: 'per person per day',
                        example: HOG_MASK_EXAMPLES.personPerDay,
                        globals: [{ person: { id: '1' } as any }, { person: { id: '2' } as any }],
                    },
                    {
                        name: 'per person per event name per day',
                        example: HOG_MASK_EXAMPLES.personPerEventPerDay,
                        globals: [
                            { person: { id: '1' } as any, event: { event: '$pageview' } as any },
                            { person: { id: '1' } as any, event: { event: '$autocapture' } as any },
                        ],
                    },
                ])('should deduplicate $name on the same calendar day', async ({ example, globals }) => {
                    const hogFunction = createHogFunction({ ...example })
                    const invocations = globals.map((g) =>
                        createExampleInvocation(hogFunction, createHogExecutionGlobals(g))
                    )

                    // First call: all distinct invocations should fire
                    const res1 = await masker.filterByMasking(invocations)
                    expect(res1.notMasked).toHaveLength(invocations.length)
                    expect(res1.masked).toHaveLength(0)

                    // Second call same day: all should be masked
                    const res2 = await masker.filterByMasking(invocations)
                    expect(res2.notMasked).toHaveLength(0)
                    expect(res2.masked).toHaveLength(invocations.length)
                })

                it('should allow events on different calendar days', async () => {
                    const hogFunctionPersonPerDay = createHogFunction({
                        ...HOG_MASK_EXAMPLES.personPerDay,
                    })

                    const globals = createHogExecutionGlobals({
                        person: { id: '1' } as any,
                    })
                    const inv = createExampleInvocation(hogFunctionPersonPerDay, globals)

                    // Day 1: should fire
                    const res1 = await masker.filterByMasking([inv])
                    expect(res1.notMasked).toHaveLength(1)

                    // Same day: should be masked
                    const res2 = await masker.filterByMasking([inv])
                    expect(res2.notMasked).toHaveLength(0)

                    // Advance to next calendar day (move time forward 24h)
                    advanceTime(24 * 60 * 60 * 1000)

                    // Next day: now() returns a different date, so the hash is different — should fire
                    const res3 = await masker.filterByMasking([inv])
                    expect(res3.notMasked).toHaveLength(1)
                })
            })

            describe('ttl constraints', () => {
                const getRedisKeyTtl = async (entityId: string): Promise<number> => {
                    const keys = await redis.useClient({ name: 'test-keys' }, async (client) => {
                        return await client.keys(`${BASE_REDIS_KEY}/mask/${entityId}/*`)
                    })
                    expect(keys?.length).toBe(1)
                    const ttl = await redis.useClient({ name: 'test-ttl' }, async (client) => {
                        return await client.ttl(keys![0])
                    })
                    return ttl!
                }

                const expectTtlNear = (ttl: number, expected: number) => {
                    expect(ttl).toBeLessThanOrEqual(expected)
                    expect(ttl).toBeGreaterThan(expected - 10)
                }

                const oneDaySeconds = 60 * 60 * 24
                const threeYearsSeconds = 60 * 60 * 24 * 365 * 3

                describe('hog functions', () => {
                    it('should default to 1 day when ttl is null', async () => {
                        const hogFunction = createHogFunction({
                            masking: {
                                ...HOG_MASK_EXAMPLES.all.masking!,
                                ttl: null,
                            },
                        })

                        await masker.filterByMasking([createExampleInvocation(hogFunction)])
                        expectTtlNear(await getRedisKeyTtl(hogFunction.id), oneDaySeconds)
                    })

                    it('should cap at 1 day max', async () => {
                        const hogFunction = createHogFunction({
                            masking: {
                                ...HOG_MASK_EXAMPLES.all.masking!,
                                ttl: 60 * 60 * 24 * 365, // 1 year
                            },
                        })

                        await masker.filterByMasking([createExampleInvocation(hogFunction)])
                        expectTtlNear(await getRedisKeyTtl(hogFunction.id), oneDaySeconds)
                    })
                })

                describe('hog flows', () => {
                    const createFlowWithTtl = (ttl: number | null): HogFlow => ({
                        id: `flow_${ttl}-${testRunId}`,
                        team_id: 1,
                        name: 'Test Flow',
                        version: 1,
                        actions: [],
                        status: 'active',
                        trigger: {
                            type: 'event',
                            filters: {
                                events: [],
                            },
                        },
                        trigger_masking: {
                            ...HOG_FLOW_MASK_EXAMPLES.onceEver.trigger_masking!,
                            ttl,
                        },
                        exit_condition: 'exit_only_at_end',
                        edges: [],
                    })

                    it('should default to 3 years when ttl is null', async () => {
                        const hogFlow = createFlowWithTtl(null)
                        await masker.filterByMasking([createExampleHogFlowInvocation(hogFlow)])
                        expectTtlNear(await getRedisKeyTtl(hogFlow.id), threeYearsSeconds)
                    })

                    it('should cap at 3 years when set to a higher value', async () => {
                        const hogFlow = createFlowWithTtl(60 * 60 * 24 * 365 * 10) // 10 years
                        await masker.filterByMasking([createExampleHogFlowInvocation(hogFlow)])
                        expectTtlNear(await getRedisKeyTtl(hogFlow.id), threeYearsSeconds)
                    })
                })
            })

            describe('hog flow trigger masking', () => {
                let hogFlowEvery: HogFlow
                let hogFlowOnceEver: HogFlow

                beforeEach(() => {
                    const base: Partial<HogFlow> = {
                        team_id: 1,
                        name: 'Mask Flow',
                        version: 1,
                        actions: [],
                        status: 'active',
                        trigger: {
                            type: 'event',
                            filters: {
                                events: [],
                            },
                        },
                        exit_condition: 'exit_only_at_end',
                        edges: [],
                    }

                    hogFlowEvery = {
                        ...base,
                        id: `hf_every-${testRunId}`,
                        trigger_masking: { ...HOG_FLOW_MASK_EXAMPLES.everyTime.trigger_masking },
                    } as HogFlow
                    hogFlowOnceEver = {
                        ...base,
                        id: `hf_once_ever-${testRunId}`,
                        trigger_masking: { ...HOG_FLOW_MASK_EXAMPLES.onceEver.trigger_masking },
                    } as HogFlow
                })

                it('allows only one hog flow invocation per masking hash per ttl', async () => {
                    const inv1 = createExampleHogFlowInvocation(hogFlowEvery)
                    const inv2 = createExampleHogFlowInvocation(hogFlowEvery)
                    const inv3 = createExampleHogFlowInvocation(hogFlowEvery)
                    const batch = [inv1, inv2, inv3]
                    const res = await masker.filterByMasking(batch)
                    expect(res.notMasked).toHaveLength(1)
                    expect(res.masked).toHaveLength(2)
                })

                it('release() undoes exactly the claims a call made, so a replay is not masked', async () => {
                    const first = await masker.filterByMasking([
                        createExampleHogFlowInvocation(hogFlowEvery),
                        createExampleHogFlowInvocation(hogFlowEvery),
                    ])
                    expect(first.notMasked).toHaveLength(1)

                    await first.release()

                    // The replay is allowed again — an under-release (only part of the batch's
                    // increment undone) or a no-op release would leave it masked.
                    const replay = await masker.filterByMasking([createExampleHogFlowInvocation(hogFlowEvery)])
                    expect(replay.notMasked).toHaveLength(1)

                    // Only the released claims came back — an over-release (counter pushed
                    // negative) would let this one through too.
                    const extra = await masker.filterByMasking([createExampleHogFlowInvocation(hogFlowEvery)])
                    expect(extra.masked).toHaveLength(1)
                })

                it.each([
                    { readFrom: 'the primary', maskerOf: (): HogMaskerService => masker },
                    { readFrom: 'the mirror', maskerOf: (): HogMaskerService => new HogMaskerService(valkey, redis) },
                ])(
                    'release() after the mask window expired leaves the replay unmasked when reading from $readFrom',
                    async ({ maskerOf }) => {
                        const claim = await masker.filterByMasking([createExampleHogFlowInvocation(hogFlowEvery)])
                        for (const store of [redis, valkey]) {
                            await store.useClient({ name: 'expire-mask-window' }, async (client) => {
                                const keys = await client.keys(`*${hogFlowEvery.id}*`)
                                await client.del(...keys)
                            })
                        }

                        await claim.release()

                        const replay = await maskerOf().filterByMasking([createExampleHogFlowInvocation(hogFlowEvery)])
                        expect(replay.notMasked).toHaveLength(1)
                    }
                )

                it('release() leaves the Valkey mirror alone when its increment failed there', async () => {
                    const mirrorWhoseIncrementTimesOut: RedisV2 = {
                        useClient: (options, callback) => valkey.useClient(options, callback),
                        usePipeline: (options, callback) =>
                            options.name === 'masker-mirror'
                                ? Promise.resolve([
                                      [new Error('Command timed out'), null],
                                      [null, 0],
                                  ])
                                : valkey.usePipeline(options, callback),
                    }
                    const claim = await new HogMaskerService(redis, mirrorWhoseIncrementTimesOut).filterByMasking([
                        createExampleHogFlowInvocation(hogFlowEvery),
                    ])

                    await claim.release()

                    expect(
                        await valkey.useClient({ name: 'read-mirror-keys' }, (client) =>
                            client.keys(`*${hogFlowEvery.id}*`)
                        )
                    ).toEqual([])
                })

                it('uses threshold for onceEver flow trigger masking', async () => {
                    const inv = createExampleHogFlowInvocation(hogFlowOnceEver)
                    expect((await masker.filterByMasking([inv])).notMasked).toHaveLength(1)
                    expect((await masker.filterByMasking([inv])).masked).toHaveLength(1)
                    expect((await masker.filterByMasking([inv])).masked).toHaveLength(1)
                })

                it('masks hog flow per group when the hash uses groups', async () => {
                    const hogFlowPerGroup = {
                        ...hogFlowEvery,
                        id: `hf_per_group-${testRunId}`,
                        trigger_masking: {
                            ttl: 30,
                            hash: '{groups.company.id}',
                            bytecode: ['_h', 32, 'id', 32, 'company', 32, 'groups', 1, 3],
                            threshold: null,
                        },
                    } as HogFlow
                    const withCompany = (id: string): CyclotronJobInvocationHogFlow => ({
                        ...createExampleHogFlowInvocation(hogFlowPerGroup),
                        groups: { company: { id, type: 'company', index: 0, url: '', properties: {} } },
                    })

                    const res = await masker.filterByMasking([
                        withCompany('company-a'),
                        withCompany('company-a'),
                        withCompany('company-b'),
                    ])
                    expect(res.notMasked.map((x) => x.groups?.company.id)).toEqual(['company-a', 'company-b'])
                    expect(res.masked.map((x) => x.groups?.company.id)).toEqual(['company-a'])
                })

                it('deduplicates hog flow per calendar day and resets on next day', async () => {
                    const base: Partial<HogFlow> = {
                        team_id: 1,
                        name: 'Calendar Day Flow',
                        version: 1,
                        actions: [],
                        status: 'active',
                        trigger: { type: 'event', filters: { events: [] } },
                        exit_condition: 'exit_only_at_end',
                        edges: [],
                    }
                    const hogFlowPerDay = {
                        ...base,
                        id: `hf_per_day-${testRunId}`,
                        trigger_masking: { ...HOG_FLOW_MASK_EXAMPLES.oncePerCalendarDay.trigger_masking },
                    } as HogFlow

                    const inv = createExampleHogFlowInvocation(hogFlowPerDay)

                    // Day 1: should fire
                    expect((await masker.filterByMasking([inv])).notMasked).toHaveLength(1)
                    // Same day: masked
                    expect((await masker.filterByMasking([inv])).notMasked).toHaveLength(0)
                    // Next day: different date in hash — should fire again
                    advanceTime(24 * 60 * 60 * 1000)
                    expect((await masker.filterByMasking([inv])).notMasked).toHaveLength(1)
                })
            })
        })
    })
})
