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
                                    filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters, // Match for pageviews
                                },
                            ], // Filled by tests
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

        // A wait arrives here already normalised into a conditional_branch, so its ceiling comes in
        // as `repark` rather than off the action. A branch without one never parks.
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
                // These values match the pageview_or_autocapture_filter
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
                    filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters, // No match
                },
                {
                    filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters, // No match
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
                    filters: HOG_FILTERS_EXAMPLES.pageview_or_autocapture_filter.filters, // Match
                },
                {
                    filters: HOG_FILTERS_EXAMPLES.no_filters.filters, // Also matches (always true)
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
            public calls: { teamId: number; personUuid: string; cohortIds?: number[] }[] = []

            constructor(
                private memberCohortIds: number[],
                private error?: Error
            ) {}

            getMemberCohortIds(teamId: number, personUuid: string, cohortIds?: number[]): Promise<number[]> {
                this.calls.push({ teamId, personUuid, cohortIds })
                if (this.error) {
                    return Promise.reject(this.error)
                }
                return Promise.resolve(this.memberCohortIds.filter((id) => !cohortIds || cohortIds.includes(id)))
            }

            getCohortMembership(): Promise<StoredCohortMembership | null> {
                return Promise.reject(new Error('not used by branches'))
            }
        }

        // Same shape the Python serializer emits: the authored properties plus compiled bytecode.
        // Keeping the properties key matters: filters holding ONLY bytecode short-circuit to an
        // unconditional match in filterFunctionInstrumented and never execute the VM.
        const cohortConditionFilters = (
            fn: 'inCohort' | 'notInCohort',
            cohortId: number = COHORT_ID
        ): Record<string, any> => ({
            bytecode: ['_H', 1, 33, cohortId, 32, 'cohort_ids', 1, 1, 2, fn, 2],
            properties: [{ key: 'id', type: 'cohort', value: cohortId }],
        })

        const executeWithRepository = async (
            repository: CohortMembershipRepository,
            fn: 'inCohort' | 'notInCohort'
        ): Promise<HogFlowAction | undefined> => {
            action.config.conditions = [
                { filters: cohortConditionFilters(fn) },
                { filters: HOG_FILTERS_EXAMPLES.no_filters.filters }, // always-true fallthrough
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
            expect(repository.calls).toHaveLength(1)
        })

        it('reads membership of every cohort the step tests', async () => {
            const repository = new FakeCohortMembershipRepository([COHORT_ID])
            action.config.conditions = [7, COHORT_ID].map((cohortId) => ({
                filters: cohortConditionFilters('inCohort', cohortId),
            }))

            const result = await new ConditionalBranchHandler(repository).execute({
                invocation,
                action,
                result: createInvocationResult(invocation),
            })

            expect(result.nextAction).toEqual(findActionById(invocation.hogFlow, 'condition_2'))
            expect(repository.calls[0].cohortIds).toEqual([7, COHORT_ID])
        })

        it.each([
            [
                'a precalculated-cohort property',
                { properties: [{ key: 'id', type: 'precalculated-cohort', value: COHORT_ID }] },
            ],
            [
                'a cohort property on an event filter',
                { events: [{ id: '$pageview', properties: [{ key: 'id', type: 'cohort', value: COHORT_ID }] }] },
            ],
        ])('scopes the lookup to a cohort named by %s', async (_name, cohortFilters) => {
            const repository = new FakeCohortMembershipRepository([COHORT_ID])
            action.config.conditions = [
                {
                    filters: {
                        bytecode: cohortConditionFilters('inCohort').bytecode,
                        properties: [],
                        ...cohortFilters,
                    },
                },
            ]

            const result = await new ConditionalBranchHandler(repository).execute({
                invocation,
                action,
                result: createInvocationResult(invocation),
            })

            expect(result.nextAction).toEqual(findActionById(invocation.hogFlow, 'condition_1'))
            expect(repository.calls[0].cohortIds).toEqual([COHORT_ID])
        })

        it.each([
            ['a property value that is not an id', COHORT_ID, { toString: null }],
            ['an id past the safe integer range', 2 ** 53 + 2, String(2 ** 53 + 2)],
        ])('reads every cohort for %s', async (_name, cohortId, value) => {
            const repository = new FakeCohortMembershipRepository([cohortId])
            action.config.conditions = [
                {
                    filters: {
                        ...cohortConditionFilters('inCohort', cohortId),
                        properties: [{ key: 'id', type: 'cohort', value }],
                    },
                },
            ]

            const result = await new ConditionalBranchHandler(repository).execute({
                invocation,
                action,
                result: createInvocationResult(invocation),
            })

            expect(result.nextAction).toEqual(findActionById(invocation.hogFlow, 'condition_1'))
            expect(repository.calls[0].cohortIds).toBeUndefined()
        })

        it('reads every cohort when a scanned id is not one the properties name', async () => {
            const repository = new FakeCohortMembershipRepository([1])
            action.config.conditions = [
                {
                    // Compiled from `[33, person.id IN COHORT true][2]`: the literal 33 sits where an INTEGER op would
                    filters: {
                        bytecode: ['_H', 1, 33, 33, 29, 32, 'cohort_ids', 1, 1, 2, 'inCohort', 2, 43, 2, 33, 2, 45],
                        properties: [{ key: 'id', type: 'cohort', value: 1 }],
                    },
                },
                { filters: HOG_FILTERS_EXAMPLES.no_filters.filters },
            ]

            const result = await new ConditionalBranchHandler(repository).execute({
                invocation,
                action,
                result: createInvocationResult(invocation),
            })

            expect(result.nextAction).toEqual(findActionById(invocation.hogFlow, 'condition_1'))
            expect(repository.calls[0].cohortIds).toBeUndefined()
        })

        it('does not query membership when an earlier non-cohort condition matches', async () => {
            // The lookup is lazy: a run that never reaches the cohort condition must not depend on
            // the behavioral cohorts DB, even when that DB is down.
            const repository = new FakeCohortMembershipRepository([], new Error('cohorts DB down'))
            action.config.conditions = [
                { filters: HOG_FILTERS_EXAMPLES.no_filters.filters }, // matches first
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
                    // properties.foo == 'inCohort' — the name appears as a string constant, not a call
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
                                    filters: HOG_FILTERS_EXAMPLES.elements_text_filter.filters, // no match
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
                        // The timeout edge, so a wait that reaches its ceiling unmatched has somewhere to go.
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
            // The result carries a shallow clone, so both have to land on the fresh person: whichever
            // one a later reader picks up must not still hold the person the dequeue cached.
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
            // The refresh adds freshness; it must not drop a person because one lookup found nothing.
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
            // A failed read must not reach the executor's error handling: that follows the continue
            // edge, which for a wait is the timeout edge, so the run would leave the wait early.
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
            // All wake markers are cleared so a later timeout fire isn't misread as an event wake.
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

            // Condition does not match, so the step reschedules itself rather than advancing.
            expect(result.scheduledAt).toBeDefined()
            expect(result.nextAction).toBeUndefined()
        })

        it('does not fire immediately when the condition has no properties (always-true bytecode)', async () => {
            // An empty property condition compiles to always-true bytecode. It must not match on
            // entry and advance the wait; the step should park until an event wakes it or it times out.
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
            // The matcher is the only thing that wakes a wait, so it parks once rather than on a timer.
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

        it.each([
            // Nothing re-checks a wait any more, so a match at the ceiling means the condition became
            // true earlier and no stream woke the run. That is the signal that replaces the poll.
            {
                name: 'counts a wait whose condition only matched once max_wait_duration elapsed',
                late: { seconds: 59 },
                expected: 1,
            },
            // A backed-up queue ran the ceiling late, and the condition may have turned true in that gap,
            // so the match is not evidence of a missed wake.
            {
                name: 'does not count a match evaluated over a minute after the ceiling',
                late: { seconds: 61 },
                expected: 0,
            },
        ])('$name', async ({ late, expected }) => {
            waitAction.config.condition = {
                filters: {
                    bytecode: ['_H', 1, 32, 'test', 32, 'event', 1, 1, 11],
                    events: [{ id: 'test', name: 'test', type: 'events', order: 0 }],
                },
            }
            waitInvocation.state.currentAction!.startedAtTimestamp = DateTime.utc()
                .minus({ hours: 4, ...late })
                .toMillis()
            waitInvocation.state.currentAction!.parkedMaxWaitDuration = '4h'
            waitAction.config.max_wait_duration = '4h'

            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.nextAction).toEqual(findActionById(waitInvocation.hogFlow, 'matched_target'))
            expect(await lateAdvanceCount()).toBe(expected)
            // Must name the flow, not the run: attributing the residual is the counter's whole job.
            expect(await lateAdvanceLabels()).toEqual(
                expected
                    ? { team_id: waitInvocation.hogFlow.team_id, hog_flow_id: waitInvocation.hogFlow.id }
                    : undefined
            )
        })

        it('does not count a wait that matched before its ceiling', async () => {
            // The ordinary case: a stream woke the run, or it matched on entry, well inside max_wait.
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
            // The timing sweep moves `scheduled` with a bulk UPDATE and stamps no marker, so a run
            // parked against a ceiling the author later cut wakes past the new one. That is an edit
            // landing, not a wake the streams missed.
            waitAction.config.condition = {
                filters: {
                    bytecode: ['_H', 1, 32, 'test', 32, 'event', 1, 1, 11],
                    events: [{ id: 'test', name: 'test', type: 'events', order: 0 }],
                },
            }
            waitInvocation.state.currentAction!.startedAtTimestamp = DateTime.utc()
                .minus({ hours: 4, seconds: 5 })
                .toMillis()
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
            waitInvocation.state.currentAction!.startedAtTimestamp = DateTime.utc()
                .minus({ hours: 4, seconds: 5 })
                .toMillis()
            const result = await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(result.nextAction).toEqual(findActionById(waitInvocation.hogFlow, 'matched_target'))
            expect(await lateAdvanceCount()).toBe(expected)
        })

        it('does not count a timeout, which takes the continue edge rather than matching', async () => {
            // The default condition never matches, so reaching the ceiling is an ordinary timeout.
            waitInvocation.state.currentAction!.startedAtTimestamp = DateTime.utc()
                .minus({ hours: 4, seconds: 5 })
                .toMillis()
            waitAction.config.max_wait_duration = '4h'

            await handler.execute({
                invocation: waitInvocation,
                action: waitAction,
                result: createInvocationResult(waitInvocation),
            })

            expect(await lateAdvanceCount()).toBe(0)
        })

        it('advances a recheck wake, consumes the flag, and does not count it as a missed wake', async () => {
            // The matcher could not decide this condition and woke the job so the worker would. The
            // worker's globals make it match, so the wake did its job.
            waitAction.config.condition = {
                filters: {
                    bytecode: ['_H', 1, 32, 'test', 32, 'event', 1, 1, 11],
                    events: [{ id: 'test', name: 'test', type: 'events', order: 0 }],
                },
            }
            waitInvocation.state.currentAction!.startedAtTimestamp = DateTime.utc()
                .minus({ hours: 4, seconds: 5 })
                .toMillis()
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
            // The matcher woke this run, so it is not a wake the streams missed.
            expect(await lateAdvanceCount()).toBe(0)
        })

        it('re-parks a recheck wake that still does not match, and consumes the flag', async () => {
            // The default condition does not match, so the worker re-parks and the wake was wasted.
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
            // A merge re-keyed this parked wait onto the survivor and woke it (rekeyWake). The re-check
            // now finds the condition true. Consuming the flag is what keeps the next re-check from
            // re-emitting the outcome — without it a re-parked wake would inflate the churn metric.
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
            // The default condition still does not match after the re-key, so waking was wasted churn.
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

    describe('auto-resolve elapsed wait condition with initial_wait_seconds', () => {
        // Compiled from:
        // variables.ticket.status = 'pending' and dateDiff('second', toDateTime(variables.ticket.last_message_at), now()) >= toInt(variables.initial_wait_seconds)
        const AUTO_RESOLVE_CONDITION_BYTECODE = [
            '_H',
            1,
            32,
            'pending',
            32,
            'status',
            32,
            'ticket',
            32,
            'variables',
            1,
            3,
            11,
            32,
            'initial_wait_seconds',
            32,
            'variables',
            1,
            2,
            2,
            'toInt',
            1,
            32,
            'second',
            32,
            'last_message_at',
            32,
            'ticket',
            32,
            'variables',
            1,
            3,
            2,
            'toDateTime',
            1,
            2,
            'now',
            0,
            2,
            'dateDiff',
            3,
            14,
            3,
            2,
        ]

        const NOW = '2025-01-10T00:00:00.000Z'

        beforeEach(() => {
            jest.useFakeTimers()
            jest.setSystemTime(new Date(NOW))
        })

        afterEach(() => {
            jest.useRealTimers()
        })

        it.each([
            ['5d elapsed matches', '432000', 'pending', 432000, 'condition_1'],
            ['2d elapsed matches', '172800', 'pending', 172800, 'condition_1'],
            ['12h elapsed matches', '43200', 'pending', 43200, 'condition_1'],
            ['1.5d elapsed matches', '129600', 'pending', 129600, 'condition_1'],
            ['customer reply within wait falls through', '43200', 'pending', 43199, 'condition_2'],
            ['status changed from pending falls through', '43200', 'open', 43200, 'condition_2'],
        ])('%s', async (_label, waitSeconds, status, elapsedSeconds, expectedActionId) => {
            action.config.conditions = [
                {
                    filters: {
                        bytecode: AUTO_RESOLVE_CONDITION_BYTECODE,
                        properties: [
                            {
                                key: "variables.ticket.status = 'pending' and dateDiff('second', toDateTime(variables.ticket.last_message_at), now()) >= toInt(variables.initial_wait_seconds)",
                                type: 'hogql',
                                value: null,
                            },
                        ],
                    },
                },
                { filters: HOG_FILTERS_EXAMPLES.no_filters.filters },
            ]
            invocation.state.variables = {
                initial_wait_seconds: waitSeconds,
                ticket: {
                    status,
                    last_message_at: DateTime.fromISO(NOW).minus({ seconds: elapsedSeconds }).toISO(),
                },
            }

            const handler = new ConditionalBranchHandler({
                getMemberCohortIds: jest.fn(),
                getCohortMembership: jest.fn(),
            } as any)
            const result = await handler.execute({
                invocation,
                action,
                result: createInvocationResult(invocation),
            })

            expect(result.nextAction).toEqual(findActionById(invocation.hogFlow, expectedActionId))
        })
    })
})
