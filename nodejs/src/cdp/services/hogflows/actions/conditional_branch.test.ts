import { DateTime } from 'luxon'

import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { HOG_FILTERS_EXAMPLES } from '~/cdp/_tests/examples'
import { createExampleHogFlowInvocation } from '~/cdp/_tests/fixtures-hogflows'
import { HogFlow, HogFlowAction } from '~/cdp/schema/hogflow'
import { CohortMembershipRepository, StoredCohortMembership } from '~/cdp/services/cohorts/cohort-membership-repository'
import { CyclotronJobInvocationHogFlow, CyclotronJobInvocationResult } from '~/cdp/types'
import { convertToHogFunctionFilterGlobal } from '~/cdp/utils/hog-function-filtering'
import { createInvocationResult } from '~/cdp/utils/invocation-utils'

import { findActionById, findActionByType } from '../hogflow-utils'
import {
    ConditionalBranchHandler,
    checkConditions,
    counterHogflowRecheckWake,
    counterHogflowRekeyWake,
    counterHogflowWaitAdvancedAtMaxWait,
    counterHogflowWaitPersonRefreshFailed,
} from './conditional_branch'

const lateAdvanceCount = async (): Promise<number> =>
    (await counterHogflowWaitAdvancedAtMaxWait.get()).values[0]?.value ?? 0

const lateAdvanceLabels = async (): Promise<Record<string, string | number> | undefined> =>
    (await counterHogflowWaitAdvancedAtMaxWait.get()).values[0]?.labels

const personRefreshFailedCount = async (): Promise<number> =>
    (await counterHogflowWaitPersonRefreshFailed.get()).values[0]?.value ?? 0

const rekeyWakeCount = async (outcome: 'advanced' | 'reparked'): Promise<number> =>
    (await counterHogflowRekeyWake.get()).values.find((v) => v.labels.outcome === outcome)?.value ?? 0

const recheckWakeCount = async (outcome: 'advanced' | 'reparked'): Promise<number> =>
    (await counterHogflowRecheckWake.get()).values.find((v) => v.labels.outcome === outcome)?.value ?? 0

describe('action.conditional_branch', () => {
    let invocation: CyclotronJobInvocationHogFlow
    let action: Extract<HogFlowAction, { type: 'conditional_branch' }>
    let hogFlow: HogFlow

    beforeEach(() => {
        const fixedTime = DateTime.fromObject({ year: 2025, month: 1, day: 1 }, { zone: 'UTC' })
        jest.spyOn(Date, 'now').mockReturnValue(fixedTime.toMillis())

        hogFlow = new FixtureHogFlowBuilder()
            .withWorkflow({
                actions: {
                    conditional_branch: {
                        type: 'conditional_branch',
                        config: {
                            conditions: [
                                {
                                    filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters,
                                },
                            ],
                        },
                    },
                    condition_1: {
                        type: 'delay',
                        config: {
                            delay_duration: '2h',
                        },
                    },
                    condition_2: {
                        type: 'delay',
                        config: {
                            delay_duration: '2h',
                        },
                    },
                },
                edges: [
                    {
                        from: 'conditional_branch',
                        to: 'condition_2',
                        type: 'branch',
                        index: 1,
                    },
                    {
                        from: 'conditional_branch',
                        to: 'condition_1',
                        type: 'branch',
                        index: 0,
                    },
                ],
            })
            .build()

        action = findActionByType(hogFlow, 'conditional_branch')!
        invocation = createExampleHogFlowInvocation(hogFlow)

        invocation.state.currentAction = {
            id: action.id,
            startedAtTimestamp: DateTime.utc().toMillis(),
        }
    })

    describe('no matching events', () => {
        it('should return finished if no matches', async () => {
            invocation.state.event!.event = 'no-match'
            const result = await checkConditions(invocation, action)
            expect(result).toEqual({})
        })

        describe('wait logic', () => {
            const repark = (maxWaitDuration: string) => ({ maxWaitDuration })

            it('should park for the whole ceiling', async () => {
                const result = await checkConditions(invocation, action, undefined, repark('2h'))
                expect(result).toEqual({ scheduledAt: DateTime.utc().plus({ hours: 2 }) })
            })

            it('should park a short ceiling for its own duration', async () => {
                const result = await checkConditions(invocation, action, undefined, repark('5m'))
                expect(result).toEqual({ scheduledAt: DateTime.utc().plus({ minutes: 5 }) })
            })

            it('should not schedule at all without a ceiling', async () => {
                const result = await checkConditions(invocation, action)
                expect(result).toEqual({})
            })

            it('should throw error if action started at timestamp is invalid', async () => {
                invocation.state.currentAction = undefined
                await expect(async () =>
                    checkConditions(invocation, action, undefined, repark('300s'))
                ).rejects.toThrow("'startedAtTimestamp' is not set or is invalid")
            })
        })
    })

    describe('matching events', () => {
        beforeEach(() => {
            invocation = createExampleHogFlowInvocation(hogFlow, {
                event: {
                    event: '$pageview',
                    properties: {
                        $current_url: 'https://posthog.com',
                    },
                } as any,
            })
        })

        it('should match condition and go to action', async () => {
            const result = await checkConditions(invocation, action)
            expect(result).toEqual({
                nextAction: findActionById(invocation.hogFlow, 'condition_1'),
            })
        })

        it('should ignore conditions that do not match', async () => {
            action.config.conditions = [
                {
                    filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters,
                },
                {
                    filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters,
                },
            ]

            const result = await checkConditions(invocation, action)
            expect(result).toEqual({
                nextAction: findActionById(invocation.hogFlow, 'condition_2'),
            })
        })

        it('should execute the first matching branch when multiple conditions match', async () => {
            action.config.conditions = [
                {
                    filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters,
                },
                {
                    filters: HOG_FILTERS_EXAMPLES.no_filters.filters,
                },
            ]

            const result = await checkConditions(invocation, action)
            expect(result).toEqual({
                nextAction: findActionById(invocation.hogFlow, 'condition_1'),
            })
        })
    })

    describe('cohort membership conditions', () => {
        const COHORT_ID = 42

        class FakeCohortMembershipRepository implements CohortMembershipRepository {
            public calls: { teamId: number; personUuid: string }[] = []

            constructor(
                private memberCohortIds: number[],
                private error?: Error
            ) {}

            getMemberCohortIds(teamId: number, personUuid: string): Promise<number[]> {
                this.calls.push({ teamId, personUuid })
                if (this.error) {
                    return Promise.reject(this.error)
                }
                return Promise.resolve(this.memberCohortIds)
            }

            getCohortMembership(): Promise<StoredCohortMembership | null> {
                return Promise.reject(new Error('not used by branches'))
            }
        }

        const cohortConditionFilters = (fn: 'inCohort' | 'notInCohort'): Record<string, any> => ({
            bytecode: ['_H', 1, 33, COHORT_ID, 32, 'cohort_ids', 1, 1, 2, fn, 2],
            properties: [{ key: 'id', type: 'cohort', value: COHORT_ID }],
        })

        const executeWithRepository = async (
            repository: CohortMembershipRepository,
            fn: 'inCohort' | 'notInCohort'
        ): Promise<HogFlowAction | undefined> => {
            action.config.conditions = [
                { filters: cohortConditionFilters(fn) },
                { filters: HOG_FILTERS_EXAMPLES.no_filters.filters },
            ]
            const handler = new ConditionalBranchHandler(repository)
            const result = await handler.execute({
                invocation,
                action,
                result: createInvocationResult(invocation),
            })
            return result.nextAction
        }

        it.each([
            ['inCohort', true, 'condition_1'],
            ['inCohort', false, 'condition_2'],
            ['notInCohort', false, 'condition_1'],
            ['notInCohort', true, 'condition_2'],
        ] as const)('routes %s with membership=%s to %s', async (fn, isMember, expectedActionId) => {
            const repository = new FakeCohortMembershipRepository(isMember ? [7, COHORT_ID] : [7])

            const nextAction = await executeWithRepository(repository, fn)

            expect(nextAction).toEqual(findActionById(invocation.hogFlow, expectedActionId))
            expect(repository.calls).toEqual([
                { teamId: invocation.hogFlow.team_id, personUuid: invocation.person!.id },
            ])
        })

        it('does not query membership when an earlier non-cohort condition matches', async () => {
            const repository = new FakeCohortMembershipRepository([], new Error('cohorts DB down'))
            action.config.conditions = [
                { filters: HOG_FILTERS_EXAMPLES.no_filters.filters },
                { filters: cohortConditionFilters('inCohort') },
            ]
            const handler = new ConditionalBranchHandler(repository)

            const result = await handler.execute({
                invocation,
                action,
                result: createInvocationResult(invocation),
            })

            expect(result.nextAction).toEqual(findActionById(invocation.hogFlow, 'condition_1'))
            expect(repository.calls).toEqual([])
        })

        it('does not query membership for a condition that merely mentions "inCohort" as a string', async () => {
            const repository = new FakeCohortMembershipRepository([COHORT_ID])
            action.config.conditions = [
                {
                    filters: {
                        bytecode: ['_H', 1, 32, 'inCohort', 32, 'foo', 32, 'properties', 1, 2, 11],
                        properties: [{ key: 'foo', type: 'event', value: 'inCohort', operator: 'exact' }],
                    },
                },
                { filters: HOG_FILTERS_EXAMPLES.no_filters.filters },
            ]
            const handler = new ConditionalBranchHandler(repository)

            const result = await handler.execute({
                invocation,
                action,
                result: createInvocationResult(invocation),
            })

            expect(result.nextAction).toEqual(findActionById(invocation.hogFlow, 'condition_2'))
            expect(repository.calls).toEqual([])
        })

        it('treats a person-less invocation as a non-member without querying', async () => {
            const repository = new FakeCohortMembershipRepository([COHORT_ID])
            invocation.person = undefined
            invocation.state.personId = undefined

            const nextAction = await executeWithRepository(repository, 'inCohort')

            expect(nextAction).toEqual(findActionById(invocation.hogFlow, 'condition_2'))
            expect(repository.calls).toEqual([])
        })

        it.each([
            [0, 10],
            [1, 60],
        ])('retries a failed lookup after %s earlier failures in %ss instead of routing', async (earlier, delay) => {
            const repository = new FakeCohortMembershipRepository([], new Error('lookup timed out'))
            invocation.state.currentAction!.cohortLookupAttempts = earlier || undefined
            action.config.conditions = [{ filters: cohortConditionFilters('inCohort') }]

            const result = await new ConditionalBranchHandler(repository).execute({
                invocation,
                action,
                result: createInvocationResult(invocation),
            })

            expect(result.nextAction).toBeUndefined()
            expect(result.scheduledAt).toEqual(DateTime.now().plus({ seconds: delay }))
            expect(invocation.state.currentAction!.cohortLookupAttempts).toBe(earlier + 1)
            expect(invocation.state.currentAction!.cohortLookupFailed).toBeUndefined()
        })

        it('marks the step failed and throws once every lookup attempt failed', async () => {
            const repository = new FakeCohortMembershipRepository([], new Error('lookup timed out'))
            invocation.state.currentAction!.cohortLookupAttempts = 2

            await expect(executeWithRepository(repository, 'inCohort')).rejects.toThrow('lookup timed out')
            expect(invocation.state.currentAction!.cohortLookupFailed).toBe(true)
        })
    })

    describe('person property the dequeue read does not have', () => {
        const CHROME = { id: 'person_id', name: 'John Doe', url: '', properties: { $browser: 'Chrome' } }
        let stepResult: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>

        const execute = async (
            loadPersonProperties: CyclotronJobInvocationHogFlow['loadPersonProperties']
        ): Promise<HogFlowAction | undefined> => {
            action.config.conditions = [
                {
                    filters: {
                        bytecode: ['_H', 1, 32, 'Chrome', 32, '$browser', 32, 'properties', 32, 'person', 1, 3, 11],
                        properties: [{ key: '$browser', type: 'person', value: 'Chrome', operator: 'exact' }],
                    },
                },
                { filters: HOG_FILTERS_EXAMPLES.no_filters.filters },
            ]
            invocation.loadPersonProperties = loadPersonProperties
            const handler = new ConditionalBranchHandler({
                getMemberCohortIds: () => Promise.resolve([]),
                getCohortMembership: () => Promise.resolve(null),
            })

            stepResult = createInvocationResult(invocation)
            const result = await handler.execute({ invocation, action, result: stepResult })
            return result.nextAction
        }

        const loaded = (
            person: typeof CHROME
        ): Awaited<ReturnType<NonNullable<CyclotronJobInvocationHogFlow['loadPersonProperties']>>> => ({
            person,
            filterGlobals: convertToHogFunctionFilterGlobal({
                event: invocation.state.event,
                person,
                groups: {},
                variables: {},
            }),
        })

        it('routes on the property once it is loaded', async () => {
            const nextAction = await execute(() => Promise.resolve(loaded(CHROME)))

            expect(nextAction).toEqual(findActionById(invocation.hogFlow, 'condition_1'))
            expect(stepResult.invocation.person).toEqual(CHROME)
        })

        it('routes on the person it has when that person already has the property', async () => {
            const safari = { ...CHROME, properties: { $browser: 'Safari' } }
            invocation.person = safari
            invocation.filterGlobals = loaded(safari).filterGlobals

            const nextAction = await execute(() => Promise.resolve(loaded(CHROME)))

            expect(nextAction).toEqual(findActionById(invocation.hogFlow, 'condition_2'))
        })

        it('routes on the person it has when the load fails', async () => {
            const nextAction = await execute(() => Promise.reject(new Error('person read failed')))

            expect(nextAction).toEqual(findActionById(invocation.hogFlow, 'condition_2'))
        })
    })

    describe('wait_until_condition eventMatched short-circuit', () => {
        let waitInvocation: CyclotronJobInvocationHogFlow
        let waitAction: Extract<HogFlowAction, { type: 'wait_until_condition' }>
        let handler: ConditionalBranchHandler

        beforeEach(() => {
            const waitFlow = new FixtureHogFlowBuilder()
                .withWorkflow({
                    actions: {
                        wait_until_condition: {
                            type: 'wait_until_condition',
                            config: {
                                condition: {
                                    filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters,
                                },
                                max_wait_duration: '10m',
                            },
                        },
                        matched_target: {
                            type: 'delay',
                            config: { delay_duration: '2h' },
                        },
                    },
                    edges: [
                        {
                            from: 'wait_until_condition',
                            to: 'matched_target',
                            type: 'branch',
                            index: 0,
                        },
                        {
                            from: 'wait_until_condition',
                            to: 'matched_target',
                            type: 'continue',
                        },
                    ],
                })
                .build()

            waitAction = findActionByType(waitFlow, 'wait_until_condition')!
            waitInvocation = createExampleHogFlowInvocation(waitFlow)
            waitInvocation.state.currentAction = {
                id: waitAction.id,
                startedAtTimestamp: DateTime.utc().toMillis(),
            }
            const stubCohortMembershipRepository: CohortMembershipRepository = {
                getMemberCohortIds: () => Promise.resolve([]),
                getCohortMembership: () => Promise.resolve(null),
            }
            handler = new ConditionalBranchHandler(stubCohortMembershipRepository)
            counterHogflowWaitAdvancedAtMaxWait.reset()
            counterHogflowRecheckWake.reset()
            counterHogflowRekeyWake.reset()
            counterHogflowWaitPersonRefreshFailed.reset()
        })

        it('evaluates a first wait against the refreshed person, on the invocation and the result alike', async () => {
            const freshPerson = { id: 'p1', properties: { email: 'written-after-caching@posthog.com' } }
            waitInvocation.refreshPerson = jest.fn().mockResolvedValue({
                person: freshPerson,
                filterGlobals: { ...waitInvocation.filterGlobals, person: freshPerson },
            })
            const result = createInvocationResult<CyclotronJobInvocationHogFlow>(waitInvocation)

            await handler.execute({ invocation: waitInvocation, action: waitAction, result })

            expect(waitInvocation.refreshPerson).toHaveBeenCalledTimes(1)
            expect(waitInvocation.filterGlobals.person?.properties).toEqual(freshPerson.properties)
            expect(result.invocation.filterGlobals.person?.properties).toEqual(freshPerson.properties)
            expect(result.invocation.person).toEqual(freshPerson)
        })

        it('keeps the person it already had when the refresh comes back empty', async () => {
            const before = waitInvocation.person
            waitInvocation.refreshPerson = jest
                .fn()
                .mockResolvedValue({ person: undefined, filterGlobals: { person: null } as any })
            const result = createInvocationResult<CyclotronJobInvocationHogFlow>(waitInvocation)

            await handler.execute({ invocation: waitInvocation, action: waitAction, result })

            expect(waitInvocation.person).toEqual(before)
            expect(waitInvocation.filterGlobals.person).not.toBeNull()
        })

        it('keeps the person it already had when the refresh fails, and stays parked', async () => {
            const before = waitInvocation.person
            waitInvocation.refreshPerson = jest.fn().mockRejectedValue(new Error('person read failed'))
            const result = createInvocationResult<CyclotronJobInvocationHogFlow>(waitInvocation)

            const handlerResult = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result,
            })

            expect(handlerResult.scheduledAt).toEqual(DateTime.utc().plus({ minutes: 10 }))
            expect(handlerResult.nextAction).toBeUndefined()
            expect(waitInvocation.person).toEqual(before)
            expect(await personRefreshFailedCount()).toBe(1)
        })

        it('advances to the matched branch and clears eventMatched', async () => {
            waitInvocation.state.currentAction!.eventMatched = true
            waitInvocation.state.currentAction!.eventMatchedEvent = 'subscription created'
            waitInvocation.state.currentAction!.eventMatchedEventUuid = 'evt-uuid'

            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.nextAction).toEqual(findActionById(waitInvocation.hogFlow, 'matched_target'))
            expect(result.result).toEqual({ eventMatched: true })
            expect(waitInvocation.state.currentAction!.eventMatched).toBe(false)
            expect(waitInvocation.state.currentAction!.eventMatchedEvent).toBeUndefined()
            expect(waitInvocation.state.currentAction!.eventMatchedEventUuid).toBeUndefined()
        })

        it('falls through to condition evaluation when eventMatched is not set', async () => {
            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.scheduledAt).toBeDefined()
            expect(result.nextAction).toBeUndefined()
        })

        it('does not fire immediately when the condition has no properties (always-true bytecode)', async () => {
            waitAction.config.condition = { filters: HOG_FILTERS_EXAMPLES.no_filters.filters }

            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.scheduledAt).toBeDefined()
            expect(result.nextAction).toBeUndefined()
        })

        it('parks a wait for its whole max_wait_duration, with no periodic re-check', async () => {
            waitAction.config.max_wait_duration = '4h'

            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.scheduledAt).toEqual(DateTime.utc().plus({ hours: 4 }))
        })

        it('parks a short wait for its own duration too', async () => {
            waitAction.config.max_wait_duration = '30m'

            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.scheduledAt).toEqual(DateTime.utc().plus({ minutes: 30 }))
        })

        it('counts a wait whose condition only matched once max_wait_duration elapsed', async () => {
            waitAction.config.condition = {
                filters: {
                    bytecode: ['_H', 1, 32, 'test', 32, 'event', 1, 1, 11],
                    events: [{ id: 'test', name: 'test', type: 'events', order: 0 }],
                },
            }
            waitInvocation.state.currentAction!.startedAtTimestamp = DateTime.utc().minus({ hours: 5 }).toMillis()
            waitInvocation.state.currentAction!.parkedMaxWaitDuration = '4h'
            waitAction.config.max_wait_duration = '4h'

            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.nextAction).toEqual(findActionById(waitInvocation.hogFlow, 'matched_target'))
            expect(await lateAdvanceCount()).toBe(1)
            expect(await lateAdvanceLabels()).toEqual({
                team_id: waitInvocation.hogFlow.team_id,
                hog_flow_id: waitInvocation.hogFlow.id,
            })
        })

        it('does not count a wait that matched before its ceiling', async () => {
            waitAction.config.condition = {
                filters: {
                    bytecode: ['_H', 1, 32, 'test', 32, 'event', 1, 1, 11],
                    events: [{ id: 'test', name: 'test', type: 'events', order: 0 }],
                },
            }
            waitInvocation.state.currentAction!.startedAtTimestamp = DateTime.utc().minus({ minutes: 5 }).toMillis()
            waitAction.config.max_wait_duration = '4h'

            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.nextAction).toEqual(findActionById(waitInvocation.hogFlow, 'matched_target'))
            expect(await lateAdvanceCount()).toBe(0)
        })

        it('does not count a match woken by a sweep after the ceiling was shortened', async () => {
            waitAction.config.condition = {
                filters: {
                    bytecode: ['_H', 1, 32, 'test', 32, 'event', 1, 1, 11],
                    events: [{ id: 'test', name: 'test', type: 'events', order: 0 }],
                },
            }
            waitInvocation.state.currentAction!.startedAtTimestamp = DateTime.utc().minus({ hours: 5 }).toMillis()
            waitInvocation.state.currentAction!.parkedMaxWaitDuration = '7d'
            waitAction.config.max_wait_duration = '4h'

            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.nextAction).toEqual(findActionById(waitInvocation.hogFlow, 'matched_target'))
            expect(await lateAdvanceCount()).toBe(0)
        })

        it.each([
            {
                name: 'does not count a match on a condition the author added after the run parked',
                parked: { filters: null },
                current: { properties: [{ key: 'plan', type: 'person', value: 'pro' }], bytecode: ['_H', 1, 29] },
                expected: 0,
            },
            {
                name: 'does not count a match on a condition the author changed after the run parked',
                parked: {
                    filters: {
                        properties: [{ key: 'plan', type: 'person', value: 'team' }],
                        bytecode: ['_H', 1, 30],
                    },
                },
                current: { properties: [{ key: 'plan', type: 'person', value: 'pro' }], bytecode: ['_H', 1, 29] },
                expected: 0,
            },
            {
                name: 'counts a match on an unchanged condition whose derived fields Django rewrote',
                parked: {
                    filters: {
                        properties: [{ key: 'plan', type: 'person', value: 'pro' }],
                        bytecode: ['_H', 1, 30],
                        bytecode_contract: 'old',
                    },
                },
                current: {
                    properties: [{ key: 'plan', type: 'person', value: 'pro' }],
                    bytecode: ['_H', 1, 29],
                    bytecode_contract: 'new',
                    source: 'events',
                },
                expected: 1,
            },
        ])('$name', async ({ parked, current, expected }) => {
            waitAction.config.condition = parked as typeof waitAction.config.condition
            waitAction.config.max_wait_duration = '4h'
            const parkResult = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })
            expect(parkResult.scheduledAt).toEqual(DateTime.utc().plus({ hours: 4 }))

            waitAction.config.condition = { filters: current }
            waitInvocation.state.currentAction!.startedAtTimestamp = DateTime.utc().minus({ hours: 5 }).toMillis()
            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.nextAction).toEqual(findActionById(waitInvocation.hogFlow, 'matched_target'))
            expect(await lateAdvanceCount()).toBe(expected)
        })

        it('does not count a timeout, which takes the continue edge rather than matching', async () => {
            waitInvocation.state.currentAction!.startedAtTimestamp = DateTime.utc().minus({ hours: 5 }).toMillis()
            waitAction.config.max_wait_duration = '4h'

            await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(await lateAdvanceCount()).toBe(0)
        })

        it('advances a recheck wake, consumes the flag, and does not count it as a missed wake', async () => {
            waitAction.config.condition = {
                filters: {
                    bytecode: ['_H', 1, 32, 'test', 32, 'event', 1, 1, 11],
                    events: [{ id: 'test', name: 'test', type: 'events', order: 0 }],
                },
            }
            waitInvocation.state.currentAction!.startedAtTimestamp = DateTime.utc().minus({ hours: 5 }).toMillis()
            waitInvocation.state.currentAction!.parkedMaxWaitDuration = '4h'
            waitAction.config.max_wait_duration = '4h'
            waitInvocation.state.currentAction!.recheckWake = true

            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.nextAction).toEqual(findActionById(waitInvocation.hogFlow, 'matched_target'))
            expect(await recheckWakeCount('advanced')).toBe(1)
            expect(waitInvocation.state.currentAction!.recheckWake).toBe(false)
            expect(await lateAdvanceCount()).toBe(0)
        })

        it('re-parks a recheck wake that still does not match, and consumes the flag', async () => {
            waitInvocation.state.currentAction!.recheckWake = true

            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.scheduledAt).toBeDefined()
            expect(await recheckWakeCount('reparked')).toBe(1)
            expect(await recheckWakeCount('advanced')).toBe(0)
            expect(waitInvocation.state.currentAction!.recheckWake).toBe(false)
        })

        it('records a rekey wake as advanced and consumes the one-shot flag when the merge makes the condition match', async () => {
            waitAction.config.condition = {
                filters: {
                    bytecode: ['_H', 1, 32, 'test', 32, 'event', 1, 1, 11],
                    events: [{ id: 'test', name: 'test', type: 'events', order: 0 }],
                },
            }
            waitInvocation.state.currentAction!.rekeyWake = true

            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.nextAction).toEqual(findActionById(waitInvocation.hogFlow, 'matched_target'))
            expect(await rekeyWakeCount('advanced')).toBe(1)
            expect(await rekeyWakeCount('reparked')).toBe(0)
            expect(waitInvocation.state.currentAction!.rekeyWake).toBe(false)
        })

        it('records a rekey wake as reparked and consumes the one-shot flag when the merge does not satisfy the wait', async () => {
            waitInvocation.state.currentAction!.rekeyWake = true

            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.scheduledAt).toBeDefined()
            expect(await rekeyWakeCount('reparked')).toBe(1)
            expect(await rekeyWakeCount('advanced')).toBe(0)
            expect(waitInvocation.state.currentAction!.rekeyWake).toBe(false)
        })
    })
})
