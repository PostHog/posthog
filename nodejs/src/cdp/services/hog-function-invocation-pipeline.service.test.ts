import { QuotaLimiting } from '../../common/services/quota-limiting.service'
import { DependencyUnavailableError } from '../../common/utils/db/error'
import { CyclotronJobInvocationHogFunction, HogFunctionInvocationGlobals, HogFunctionType } from '../types'
import { buildHogFunctionInvocations } from '../utils/invocation-utils'
import { HogFunctionInvocationPipeline } from './hog-function-invocation-pipeline.service'
import { HogFunctionManagerService } from './managers/hog-function-manager.service'
import { HogFunctionMonitoringService } from './monitoring/hog-function-monitoring.service'
import { HogMaskerService } from './monitoring/hog-masker.service'
import { HogWatcherService, HogWatcherState } from './monitoring/hog-watcher.service'
import { OrganizationAdmission } from './organization-admission'

jest.mock('../utils/invocation-utils', () => ({
    ...jest.requireActual('../utils/invocation-utils'),
    buildHogFunctionInvocations: jest
        .fn()
        .mockResolvedValue({ invocations: [], metrics: [], logs: [], buildFailures: [] }),
}))

// Mock the rate limiter to give us deterministic control
jest.mock('../../common/services/keyed-rate-limiter.service', () => ({
    KeyedRateLimiterService: jest.fn().mockImplementation(() => ({
        rateLimitGrouped: jest.fn(),
    })),
}))

const config = {
    CDP_RATE_LIMITER_BUCKET_SIZE: 100,
    CDP_RATE_LIMITER_REFILL_RATE: 10,
    CDP_RATE_LIMITER_TTL: 60,
    CDP_OVERFLOW_QUEUE_ENABLED: true,
}

function makeHogFunction(overrides: Partial<HogFunctionType> = {}): HogFunctionType {
    return {
        id: overrides.id ?? 'fn-1',
        team_id: 1,
        type: 'destination',
        filters: { source: 'events' },
        enabled: true,
        deleted: false,
        ...overrides,
    } as HogFunctionType
}

function makeInvocation(hogFunction: HogFunctionType, eventUuid = 'evt-1'): CyclotronJobInvocationHogFunction {
    return {
        id: `inv-${hogFunction.id}`,
        teamId: hogFunction.team_id,
        functionId: hogFunction.id,
        queue: 'hog',
        queuePriority: 0,
        state: {
            globals: { event: { uuid: eventUuid } },
        } as any,
        hogFunction,
    } as CyclotronJobInvocationHogFunction
}

function makeGlobals(teamId = 1): HogFunctionInvocationGlobals {
    return { project: { id: teamId } } as HogFunctionInvocationGlobals
}

describe('HogFunctionInvocationPipeline', () => {
    let hogFunctionManager: jest.Mocked<HogFunctionManagerService>

    let hogWatcher: jest.Mocked<HogWatcherService>
    let hogMasker: jest.Mocked<HogMaskerService>
    let hogFunctionMonitoringService: jest.Mocked<HogFunctionMonitoringService>
    let quotaLimiting: jest.Mocked<QuotaLimiting>
    let pipeline: HogFunctionInvocationPipeline
    let rateLimitGroupedMock: jest.Mock

    beforeEach(() => {
        hogFunctionManager = {
            getHogFunctionsForTeams: jest.fn().mockResolvedValue({}),
        } as unknown as jest.Mocked<HogFunctionManagerService>

        hogWatcher = {
            getEffectiveStates: jest.fn().mockResolvedValue({}),
        } as unknown as jest.Mocked<HogWatcherService>

        hogMasker = {
            filterByMasking: jest.fn((invocations) =>
                Promise.resolve({ masked: [], notMasked: invocations, release: async () => {} })
            ),
        } as unknown as jest.Mocked<HogMaskerService>

        hogFunctionMonitoringService = {
            queueAppMetrics: jest.fn(),
            queueAppMetric: jest.fn(),
            queueLogs: jest.fn(),
        } as unknown as jest.Mocked<HogFunctionMonitoringService>

        quotaLimiting = {
            isTeamQuotaLimited: jest.fn().mockResolvedValue(false),
        } as unknown as jest.Mocked<QuotaLimiting>

        pipeline = new HogFunctionInvocationPipeline(config, {
            hogFunctionManager,
            hiddenPropertiesManager: { getStrippers: jest.fn().mockResolvedValue({}) } as any,
            hogInputsService: {} as any,
            hogWatcher,
            hogWatcherMirror: hogWatcher,
            hogMasker,
            hogFunctionMonitoringService,
            quotaLimiting,
            redis: {} as any,
            valkeyShadow: { writer: {} as any, reader: {} as any },
            organizationAdmission: new OrganizationAdmission('off', {} as any),
        })

        rateLimitGroupedMock = (pipeline as any).hogRateLimiter.rateLimitGrouped as jest.Mock
        rateLimitGroupedMock.mockResolvedValue([])
        // Both pools return the same result while reads still come from the primary, so the
        // mirror shares the primary's mock rather than drifting to a stale default.
        ;(pipeline as any).hogRateLimiterMirror.rateLimitGrouped = rateLimitGroupedMock
    })

    it('returns empty when no hog functions match', async () => {
        const result = await pipeline.buildInvocations([makeGlobals()], {
            hogTypes: ['destination'],
            filterFn: () => true,
        })
        expect(result).toEqual([])
        expect(hogFunctionManager.getHogFunctionsForTeams).toHaveBeenCalledWith(
            [1],
            ['destination'],
            expect.any(Function)
        )
    })

    it('returns invocations for matching hog functions and queues triggered + billing metrics', async () => {
        const fn = makeHogFunction()
        const inv = makeInvocation(fn, 'evt-uuid-1')
        jest.mocked(buildHogFunctionInvocations).mockResolvedValue({
            invocations: [inv],
            metrics: [],
            logs: [],
            buildFailures: [],
        })
        hogWatcher.getEffectiveStates.mockResolvedValue({ [fn.id]: { state: HogWatcherState.healthy } } as any)
        rateLimitGroupedMock.mockResolvedValue([[null, { isRateLimited: false }]])

        const result = await pipeline.buildInvocations([makeGlobals()], {
            hogTypes: ['destination'],
            filterFn: () => true,
        })

        expect(result).toEqual([inv])
        const metricsCall = hogFunctionMonitoringService.queueAppMetrics.mock.calls.find((c) =>
            c[0].some((m: any) => m.metric_name === 'triggered')
        )
        expect(metricsCall).toBeDefined()
        const billingCall = hogFunctionMonitoringService.queueAppMetrics.mock.calls.find((c) =>
            c[0].some((m: any) => m.metric_name === 'billable_invocation')
        )
        expect(billingCall).toBeDefined()
    })

    it('rejects rather than dropping an event when no dead-letter service can keep it', async () => {
        // This pipeline is built without a dead-letter service by the person-update, data
        // warehouse, internal-event and replay consumers. Returning [] there loses the event with
        // no record and no metric, so the batch has to fail instead.
        jest.mocked(buildHogFunctionInvocations).mockRejectedValue(new Error('builder walked off a cliff'))

        await expect(
            pipeline.buildInvocations([makeGlobals()], { hogTypes: ['destination'], filterFn: () => true })
        ).rejects.toThrow('builder walked off a cliff')
    })

    it('rejects on a retriable build error instead of treating the event as poison', async () => {
        const error: Error & { isRetriable?: boolean } = new Error('Postgres is down')
        error.isRetriable = true
        jest.mocked(buildHogFunctionInvocations).mockRejectedValue(error)

        await expect(
            pipeline.buildInvocations([makeGlobals()], { hogTypes: ['destination'], filterFn: () => true })
        ).rejects.toThrow('Postgres is down')
    })

    it('rejects on a retriable build error only after the other events recorded their build failures', async () => {
        const outage = Object.assign(new Error('Postgres is down'), { isRetriable: true })
        const failure = { sourceId: 'fn-1', sourceKind: 'hog_function', step: 'inputs', error: 'bad input' } as any
        jest.mocked(buildHogFunctionInvocations)
            .mockRejectedValueOnce(outage)
            .mockImplementationOnce(async () => {
                await new Promise((resolve) => setImmediate(resolve))
                return { invocations: [], metrics: [], logs: [], buildFailures: [failure] }
            })
        const recorded: unknown[] = []
        const withDeadLetters = new HogFunctionInvocationPipeline(config, {
            hogFunctionManager,
            hiddenPropertiesManager: { getStrippers: jest.fn().mockResolvedValue({}) } as any,
            hogInputsService: {} as any,
            hogWatcher,
            hogWatcherMirror: hogWatcher,
            hogMasker,
            hogFunctionMonitoringService,
            quotaLimiting,
            redis: {} as any,
            valkeyShadow: { writer: {} as any, reader: {} as any },
            organizationAdmission: new OrganizationAdmission('off', {} as any),
            deadLetterService: {
                recordBuildFailures: (_globals, failures) => recorded.push(...failures),
                recordProcessFailure: () => true,
            },
        })

        const build = withDeadLetters.buildInvocations([makeGlobals(), makeGlobals()], {
            hogTypes: ['destination'],
            filterFn: () => true,
        })

        await expect(build).rejects.toThrow('Postgres is down')
        expect(recorded).toEqual([failure])
    })

    it.each([
        { label: 'an error', bug: new Error('builder walked off a cliff') },
        { label: 'no reason', bug: undefined },
    ])('rejects with a bug that carries $label rather than with a dependency error', async ({ bug }) => {
        jest.mocked(buildHogFunctionInvocations)
            .mockImplementationOnce(async () => {
                await new Promise((resolve) => setImmediate(resolve))
                throw new DependencyUnavailableError('Postgres is down', 'Postgres', new Error('down'))
            })
            .mockImplementationOnce(() => Promise.reject(bug))

        await expect(
            pipeline.buildInvocations([makeGlobals(), makeGlobals()], {
                hogTypes: ['destination'],
                filterFn: () => true,
            })
        ).rejects.toBe(bug)
    })

    it('drops invocations in disabled watcher state', async () => {
        const fn = makeHogFunction()
        const inv = makeInvocation(fn)
        jest.mocked(buildHogFunctionInvocations).mockResolvedValue({
            invocations: [inv],
            metrics: [],
            logs: [],
            buildFailures: [],
        })
        hogWatcher.getEffectiveStates.mockResolvedValue({ [fn.id]: { state: HogWatcherState.disabled } } as any)
        rateLimitGroupedMock.mockResolvedValue([[null, { isRateLimited: false }]])

        const result = await pipeline.buildInvocations([makeGlobals()], {
            hogTypes: ['destination'],
            filterFn: () => true,
        })

        expect(result).toEqual([])
        expect(hogFunctionMonitoringService.queueAppMetric).toHaveBeenCalledWith(
            expect.objectContaining({ metric_name: 'disabled_permanently' }),
            'hog_function'
        )
    })

    it('routes degraded invocations to hogoverflow queue when overflow enabled', async () => {
        const fn = makeHogFunction()
        const inv = makeInvocation(fn)
        jest.mocked(buildHogFunctionInvocations).mockResolvedValue({
            invocations: [inv],
            metrics: [],
            logs: [],
            buildFailures: [],
        })
        hogWatcher.getEffectiveStates.mockResolvedValue({ [fn.id]: { state: HogWatcherState.degraded } } as any)
        rateLimitGroupedMock.mockResolvedValue([[null, { isRateLimited: false }]])

        const result = await pipeline.buildInvocations([makeGlobals()], {
            hogTypes: ['destination'],
            filterFn: () => true,
        })

        expect(result).toHaveLength(1)
        expect(result[0].queuePriority).toBe(2)
        expect(result[0].queue).toBe('hogoverflow')
    })

    it.each([
        ['drops billed destinations', 'destination', 0],
        ['keeps never-billed internal destinations', 'internal_destination', 1],
    ] as const)('for a quota-limited team, %s', async (_name, type, expectedCount) => {
        const fn = makeHogFunction({ type })
        const inv = makeInvocation(fn)
        jest.mocked(buildHogFunctionInvocations).mockResolvedValue({
            invocations: [inv],
            metrics: [],
            logs: [],
            buildFailures: [],
        })
        hogWatcher.getEffectiveStates.mockResolvedValue({ [fn.id]: { state: HogWatcherState.healthy } } as any)
        rateLimitGroupedMock.mockResolvedValue([[null, { isRateLimited: false }]])
        quotaLimiting.isTeamQuotaLimited.mockResolvedValue(true)

        const result = await pipeline.buildInvocations([makeGlobals()], {
            hogTypes: [type],
            filterFn: () => true,
        })

        expect(result).toHaveLength(expectedCount)
    })

    it('drops masked invocations', async () => {
        const fn = makeHogFunction()
        const inv = makeInvocation(fn)
        jest.mocked(buildHogFunctionInvocations).mockResolvedValue({
            invocations: [inv],
            metrics: [],
            logs: [],
            buildFailures: [],
        })
        hogWatcher.getEffectiveStates.mockResolvedValue({ [fn.id]: { state: HogWatcherState.healthy } } as any)
        rateLimitGroupedMock.mockResolvedValue([[null, { isRateLimited: false }]])
        hogMasker.filterByMasking.mockResolvedValue({ masked: [inv], notMasked: [], release: async () => {} })

        const result = await pipeline.buildInvocations([makeGlobals()], {
            hogTypes: ['destination'],
            filterFn: () => true,
        })

        expect(result).toEqual([])
        expect(hogFunctionMonitoringService.queueAppMetrics).toHaveBeenCalledWith(
            expect.arrayContaining([expect.objectContaining({ metric_name: 'masked' })]),
            'hog_function'
        )
    })

    it('bills only once per unique event uuid even with multiple destinations', async () => {
        const fn1 = makeHogFunction({ id: 'fn-1' })
        const fn2 = makeHogFunction({ id: 'fn-2' })
        const inv1 = makeInvocation(fn1, 'evt-same')
        const inv2 = makeInvocation(fn2, 'evt-same')
        jest.mocked(buildHogFunctionInvocations).mockResolvedValue({
            invocations: [inv1, inv2],
            metrics: [],
            logs: [],
            buildFailures: [],
        })
        hogWatcher.getEffectiveStates.mockResolvedValue({
            [fn1.id]: { state: HogWatcherState.healthy },
            [fn2.id]: { state: HogWatcherState.healthy },
        } as any)
        rateLimitGroupedMock.mockResolvedValue([
            [null, { isRateLimited: false }],
            [null, { isRateLimited: false }],
        ])

        await pipeline.buildInvocations([makeGlobals()], {
            hogTypes: ['destination'],
            filterFn: () => true,
        })

        const billingMetrics = hogFunctionMonitoringService.queueAppMetrics.mock.calls
            .flatMap((c) => c[0])
            .filter((m: any) => m.metric_name === 'billable_invocation')
        expect(billingMetrics).toHaveLength(1)
    })

    it('does not drop rate-limited invocations (monitoring-only)', async () => {
        const fn = makeHogFunction()
        const inv = makeInvocation(fn)
        jest.mocked(buildHogFunctionInvocations).mockResolvedValue({
            invocations: [inv],
            metrics: [],
            logs: [],
            buildFailures: [],
        })
        hogWatcher.getEffectiveStates.mockResolvedValue({ [fn.id]: { state: HogWatcherState.healthy } } as any)
        rateLimitGroupedMock.mockResolvedValue([[null, { isRateLimited: true }]])

        const result = await pipeline.buildInvocations([makeGlobals()], {
            hogTypes: ['destination'],
            filterFn: () => true,
        })

        expect(result).toHaveLength(1)
    })
})
