import { createMockJobQueue } from '~/tests/helpers/mocks/job-queue.mock'

import { DateTime } from 'luxon'
import { register } from 'prom-client'

import { HogFlow } from '~/cdp/schema/hogflow'
import { pushStepDigestOf } from '~/cdp/services/hogflows/transactional-push'
import { InternalPersonWithDistinctId, PersonReadRepository } from '~/common/persons/repositories/person-repository'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresUse } from '~/common/utils/db/postgres'
import { UUIDT } from '~/common/utils/utils'
import { createCdpConsumerDeps } from '~/tests/helpers/cdp'
import { setTeamQuotaLimited } from '~/tests/helpers/quota-limits'
import { createTeam, createTestTeamFixture, getTeam } from '~/tests/helpers/sql'

import { Hub, InternalPerson, Team } from '../../types'
import { FixtureHogFlowBuilder } from '../_tests/builders/hogflow.builder'
import { createHogFlowInvocationContext, hideHogFlowsFromReplica, insertHogFlow } from '../_tests/fixtures-hogflows'
import { createFrequencyCapValkeyPool } from '../services/messaging/frequency-cap-valkey-pool'
import {
    CyclotronJobInvocation,
    CyclotronJobInvocationHogFlow,
    CyclotronJobInvocationResult,
    HogFlowInvocationContext,
} from '../types'
import { CdpCyclotronWorkerEmailSandbox } from './cdp-cyclotron-worker-email-sandbox.consumer'
import { CdpCyclotronWorkerHogFlow } from './cdp-cyclotron-worker-hogflow.consumer'

jest.setTimeout(1000)

const TIMESTAMP = DateTime.fromISO('2000-10-14T11:42:06.502Z').toUTC()

type TestPerson = {
    id: string
    uuid: string
    teamId: number
    distinctId: string
    properties: Record<string, any>
}

function toInternalPerson(p: TestPerson): InternalPerson {
    return {
        id: p.id,
        uuid: p.uuid,
        team_id: p.teamId,
        properties: p.properties,
        created_at: TIMESTAMP,
        version: 1,
        is_identified: true,
        is_user_id: null,
        last_seen_at: null,
    }
}

function createMockPersonReadRepository(persons: TestPerson[]): jest.Mocked<PersonReadRepository> {
    return {
        fetchPerson: jest.fn().mockImplementation((teamId: number, distinctId: string) => {
            const match = persons.find((p) => p.teamId === teamId && p.distinctId === distinctId)
            return Promise.resolve(match ? toInternalPerson(match) : undefined)
        }),
        fetchPersonsByDistinctIds: jest
            .fn()
            .mockImplementation((teamPersons: { teamId: number; distinctId: string }[]) => {
                const results: InternalPersonWithDistinctId[] = persons
                    .filter((p) => teamPersons.some((tp) => tp.teamId === p.teamId && tp.distinctId === p.distinctId))
                    .map((p) => ({ ...toInternalPerson(p), distinct_id: p.distinctId }))
                return Promise.resolve(results)
            }),
        fetchPersonsByPersonIds: jest.fn().mockImplementation((teamPersons: { teamId: number; personId: string }[]) => {
            const results: InternalPerson[] = persons
                .filter((p) => teamPersons.some((tp) => tp.teamId === p.teamId && tp.personId === p.uuid))
                .map(toInternalPerson)
            return Promise.resolve(results)
        }),
        fetchDistinctIdsForPersons: jest.fn().mockImplementation((teamId: number, personIntIds: string[]) => {
            const result: Record<string, string[]> = {}
            for (const intId of personIntIds) {
                const match = persons.find((p) => p.teamId === teamId && p.id === intId)
                if (match) {
                    result[intId] = [match.distinctId]
                }
            }
            return Promise.resolve(result)
        }),
    }
}

describe('CdpCyclotronWorkerHogFlow', () => {
    let processor: CdpCyclotronWorkerHogFlow
    let hub: Hub
    let team: Team
    let team2: Team
    let hogFlows: HogFlow[]
    let jobQueue: ReturnType<typeof createMockJobQueue>

    const createSerializedHogFlowInvocation = (
        hogFlow: HogFlow,
        _context: Partial<HogFlowInvocationContext> = {}
    ): CyclotronJobInvocation => {
        const context = createHogFlowInvocationContext(_context)

        return {
            id: new UUIDT().toString(),
            state: {
                ...context,
            },
            teamId: hogFlow.team_id,
            functionId: hogFlow.id,
            queue: 'hogflow',
            queuePriority: 0,
        }
    }

    beforeEach(async () => {
        hub = await createHub()
        const { organizationId, team: fixtureTeam } = await createTestTeamFixture(hub.postgres)
        team = fixtureTeam
        const team2Id = await createTeam(hub.postgres, organizationId)
        team2 = (await getTeam(hub.postgres, team2Id))!

        const testPersons: TestPerson[] = [
            {
                id: '1',
                uuid: 'dd3d6f80-60ad-45c3-bd61-e2300f2ba7e1',
                teamId: team.id,
                distinctId: 'distinct_A_1',
                properties: { name: 'Person A 1' },
            },
            {
                id: '9',
                uuid: 'dd3d6f80-60ad-45c3-bd61-e2300f2ba7e9',
                teamId: team.id,
                distinctId: 'push_person',
                properties: { name: 'Push Person', '$device_push_subscription_com.example.app:abc': 'encrypted-token' },
            },
            {
                id: '2',
                uuid: 'dd3d6f80-60ad-45c3-bd61-e2300f2ba7e2',
                teamId: team.id,
                distinctId: 'distinct_A_2',
                properties: { name: 'Person A 2' },
            },
            {
                id: '3',
                uuid: 'dd3d6f80-60ad-45c3-bd61-e2300f2ba7e3',
                teamId: team2.id,
                distinctId: 'distinct_A_1',
                properties: { name: 'Person A 3' },
            },
            {
                id: '4',
                uuid: 'dd3d6f80-60ad-45c3-bd61-e2300f2ba7f0',
                teamId: team.id,
                distinctId: 'distinct_batch_1',
                properties: { name: 'Batch Person', email: 'batch@posthog.com' },
            },
            {
                id: '5',
                uuid: 'dd3d6f80-60ad-45c3-bd61-e2300f2ba7e4',
                teamId: team.id,
                distinctId: 'distinct_person_1',
                properties: { name: 'Person 1' },
            },
            {
                id: '6',
                uuid: 'dd3d6f80-60ad-45c3-bd61-e2300f2ba7e5',
                teamId: team.id,
                distinctId: 'distinct_person_2',
                properties: { name: 'Person 2' },
            },
        ]

        const mockRepo = createMockPersonReadRepository(testPersons)
        jobQueue = createMockJobQueue()
        processor = new CdpCyclotronWorkerHogFlow(
            hub,
            { ...createCdpConsumerDeps(hub), personRepository: mockRepo },
            jobQueue
        )

        hogFlows = []
        hogFlows.push(
            await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withName('Test Hog Flow team 2')
                    .withTeamId(team.id)
                    .withStatus('active')
                    .withSimpleWorkflow()
                    .build()
            )
        )

        hogFlows.push(
            await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withName('Test Hog Flow team 2')
                    .withTeamId(team2.id)
                    .withStatus('active')
                    .withSimpleWorkflow()
                    .build()
            )
        )

        hogFlows.push(
            await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withName('Test Hog Flow with a wait')
                    .withTeamId(team.id)
                    .withStatus('active')
                    .withWorkflow({
                        actions: {
                            trigger: {
                                type: 'trigger',
                                config: { type: 'event', filters: {} },
                            },
                            wait: {
                                type: 'wait_until_condition',
                                config: {
                                    condition: { filters: { properties: [{ key: 'email', type: 'person' }] } },
                                    max_wait_duration: '1h',
                                } as any,
                            },
                            exit: { type: 'exit', config: {} },
                        },
                        edges: [
                            { from: 'trigger', to: 'wait', type: 'continue' },
                            { from: 'wait', to: 'exit', type: 'continue' },
                        ],
                    } as any)
                    .build()
            )
        )

        hogFlows.push(
            await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withName('Test GitHub Hog Flow')
                    .withTeamId(team.id)
                    .withStatus('active')
                    .withSimpleWorkflow({
                        trigger: {
                            type: 'internal-event',
                            filters: {
                                source: 'internal-events',
                                events: [{ id: '$github_event_received', type: 'events' }],
                                properties: [],
                                bytecode: ['_h', 29],
                            },
                        } as any,
                    })
                    .build()
            )
        )
    })

    afterEach(async () => {
        jest.setTimeout(10000)
        await closeHub(hub)
    })

    describe('loadHogFlows', () => {
        let invocations: CyclotronJobInvocation[]

        beforeEach(() => {
            const invocation1 = createSerializedHogFlowInvocation(hogFlows[0], {
                event: {
                    distinct_id: 'distinct_A_1',
                    properties: {
                        foo: 'bar1',
                    },
                } as any,
            })
            const invocation2 = createSerializedHogFlowInvocation(hogFlows[0], {
                event: {
                    distinct_id: 'distinct_A_2',
                    properties: {
                        foo: 'bar2',
                    },
                } as any,
            })
            const invocation3 = createSerializedHogFlowInvocation(hogFlows[1], {
                event: {
                    distinct_id: 'distinct_A_1', // Same distinct_id but different hog flow
                    properties: {
                        foo: 'bar3',
                    },
                } as any,
            })
            const invocation4 = createSerializedHogFlowInvocation(hogFlows[1], {
                event: {
                    distinct_id: 'missing_person', // Missing person
                    properties: {
                        foo: 'bar4',
                    },
                } as any,
            })

            invocations = [invocation1, invocation2, invocation3, invocation4]
        })

        it('should load hog flows and their persons and globals', async () => {
            const results = (await processor.processInvocations(
                invocations
            )) as CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>[]

            const toMinimalCompare = (
                result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>
            ): Record<string, unknown> => {
                return {
                    hogFlowName: result.invocation.hogFlow.name,
                    filterGlobals: result.invocation.filterGlobals
                        ? {
                              eventProperties: result.invocation.filterGlobals.properties,
                              person: result.invocation.filterGlobals.person,
                          }
                        : null,
                    personName: result.invocation.person?.properties?.name,
                }
            }

            // Check all hog functions were loaded
            expect(results.map(toMinimalCompare)).toMatchInlineSnapshot(`
                [
                  {
                    "filterGlobals": {
                      "eventProperties": {
                        "foo": "bar1",
                      },
                      "person": {
                        "id": "dd3d6f80-60ad-45c3-bd61-e2300f2ba7e1",
                        "properties": {
                          "name": "Person A 1",
                        },
                      },
                    },
                    "hogFlowName": "Test Hog Flow team 2",
                    "personName": "Person A 1",
                  },
                  {
                    "filterGlobals": {
                      "eventProperties": {
                        "foo": "bar2",
                      },
                      "person": {
                        "id": "dd3d6f80-60ad-45c3-bd61-e2300f2ba7e2",
                        "properties": {
                          "name": "Person A 2",
                        },
                      },
                    },
                    "hogFlowName": "Test Hog Flow team 2",
                    "personName": "Person A 2",
                  },
                  {
                    "filterGlobals": {
                      "eventProperties": {
                        "foo": "bar3",
                      },
                      "person": {
                        "id": "dd3d6f80-60ad-45c3-bd61-e2300f2ba7e3",
                        "properties": {
                          "name": "Person A 3",
                        },
                      },
                    },
                    "hogFlowName": "Test Hog Flow team 2",
                    "personName": "Person A 3",
                  },
                  {
                    "filterGlobals": {
                      "eventProperties": {
                        "foo": "bar4",
                      },
                      "person": null,
                    },
                    "hogFlowName": "Test Hog Flow team 2",
                    "personName": undefined,
                  },
                ]
            `)
        })

        it('does not resolve a person for a row-scoped trigger, even when distinct_id matches one', async () => {
            // github-event (like slack-message and the warehouse triggers) is row-scoped: the
            // delivery is the unit of work, and its "distinct_id" is a GitHub login or Slack user
            // id, not a PostHog person. Resolving it anyway would attach whichever person happens
            // to share that distinct_id - here, one that genuinely exists - to an unrelated run.
            const personManagerSpy = jest.spyOn(processor['personsManager'] as any, 'fetchPersonsByDistinctIds')
            const invocation = createSerializedHogFlowInvocation(hogFlows[3], {
                event: { distinct_id: 'distinct_A_1', properties: { repository: 'PostHog/posthog' } } as any,
            })

            const results = (await processor.processInvocations([
                invocation,
            ])) as CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>[]

            expect(results).toHaveLength(1)
            expect(results[0].invocation.person).toBeUndefined()
            expect(results[0].invocation.filterGlobals?.person).toBeNull()
            expect(personManagerSpy).not.toHaveBeenCalled()
        })

        it.each([
            ['a transactional email without their properties', 'distinct_A_1', '$transactional_email', false, {}],
            [
                'an email run of a push-only workflow without their devices',
                'push_person',
                '$transactional_email',
                true,
                {},
            ],
            [
                'a transactional push without their properties, which the push step reads fresh',
                'push_person',
                '$transactional_push',
                true,
                {},
            ],
        ])('attaches the person to %s', async (_name, distinctId, event, sendsPush, expectedProperties) => {
            const transactional = await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withTeamId(team.id)
                    .withStatus('active')
                    .withWorkflow({
                        actions: {
                            trigger: { type: 'trigger', config: { type: 'api' } },
                            ...(sendsPush
                                ? {
                                      push: {
                                          type: 'function_push',
                                          config: {
                                              template_id: 'template-native-push',
                                              inputs: {
                                                  distinctId: {
                                                      value: '{{ event.distinct_id }}',
                                                      templating: 'liquid',
                                                  },
                                              },
                                          },
                                      },
                                  }
                                : {}),
                            exit: { type: 'exit', config: {} },
                        },
                        edges: sendsPush
                            ? [
                                  { from: 'trigger', to: 'push', type: 'continue' },
                                  { from: 'push', to: 'exit', type: 'continue' },
                              ]
                            : [{ from: 'trigger', to: 'exit', type: 'continue' }],
                    } as any)
                    .build()
            )
            const invocation = createSerializedHogFlowInvocation(transactional, {
                event: { event, distinct_id: distinctId, properties: {} } as any,
                ...(event === '$transactional_push'
                    ? { transactionalPush: true, transactionalPushStep: pushStepDigestOf(transactional) }
                    : {}),
            })

            const results = (await processor.processInvocations([
                invocation,
            ])) as CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>[]

            // The send is still recorded against the person, but the template can't read what they hold.
            expect(results[0].invocation.person).toMatchObject({ properties: expectedProperties, name: '' })
            expect(Object.keys(results[0].invocation.person!.properties)).toEqual(Object.keys(expectedProperties))
            const refreshed = await results[0].invocation.refreshPerson!()
            expect(refreshed.person).toMatchObject({ properties: expectedProperties, name: '' })
        })

        it.each([
            [
                'its push now goes to someone else',
                { distinctId: { value: '{{ variables.target }}', templating: 'liquid' } },
                'push',
            ],
            [
                'it now sends an email too',
                { distinctId: { value: '{{ event.distinct_id }}', templating: 'liquid' } },
                'push',
                true,
            ],
            [
                'its trigger no longer leads to the push',
                { distinctId: { value: '{{ event.distinct_id }}', templating: 'liquid' } },
                'exit',
            ],
            [
                'its push now leads back to itself',
                { distinctId: { value: '{{ event.distinct_id }}', templating: 'liquid' } },
                'push',
                false,
                'push',
            ],
            [
                'its push now has a mapping, which can override the channels',
                { distinctId: { value: '{{ event.distinct_id }}', templating: 'liquid' } },
                'push',
                false,
                'exit',
                [{ inputs: { channels: { value: [3] } } }],
            ],
        ])(
            'cancels a queued transactional push when %s',
            async (_name, inputs, afterTrigger, addsEmail = false, afterPush = 'exit', mappings = undefined) => {
                const edited = await insertHogFlow(
                    hub.postgres,
                    new FixtureHogFlowBuilder()
                        .withTeamId(team.id)
                        .withStatus('active')
                        .withWorkflow({
                            actions: {
                                trigger: { type: 'trigger', config: { type: 'api' } },
                                push: {
                                    type: 'function_push',
                                    config: { template_id: 'template-native-push', inputs, mappings },
                                },
                                ...(addsEmail
                                    ? {
                                          email: {
                                              type: 'function_email',
                                              config: { template_id: 'template-email', inputs: {} },
                                          },
                                      }
                                    : {}),
                                exit: { type: 'exit', config: {} },
                            },
                            edges: [
                                { from: 'trigger', to: afterTrigger, type: 'continue' },
                                { from: 'push', to: afterPush, type: 'continue' },
                            ],
                        } as any)
                        .build()
                )
                const invocation = createSerializedHogFlowInvocation(edited, {
                    event: { event: '$transactional_push', distinct_id: 'push_person', properties: {} } as any,
                    transactionalPush: true,
                })

                const [result] = await processor.processInvocations([invocation])

                expect(result).toMatchObject({ finished: true, canceled: true })
                expect(result.logs.map((l) => l.message)).toContain(
                    'Run canceled: the workflow no longer only sends a push to the person in the request'
                )
            }
        )

        it('cancels a queued transactional push whose step changed after it was accepted', async () => {
            const flow = await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withTeamId(team.id)
                    .withStatus('active')
                    .withWorkflow({
                        actions: {
                            trigger: { type: 'trigger', config: { type: 'api' } },
                            push: {
                                type: 'function_push',
                                config: {
                                    template_id: 'template-native-push',
                                    inputs: {
                                        distinctId: { value: '{{ event.distinct_id }}', templating: 'liquid' },
                                        channels: { value: [2] },
                                    },
                                },
                            },
                            exit: { type: 'exit', config: {} },
                        },
                        edges: [
                            { from: 'trigger', to: 'push', type: 'continue' },
                            { from: 'push', to: 'exit', type: 'continue' },
                        ],
                    } as any)
                    .build()
            )
            const invocation = createSerializedHogFlowInvocation(flow, {
                event: { event: '$transactional_push', distinct_id: 'push_person', properties: {} } as any,
                transactionalPush: true,
                transactionalPushStep: 'digest-of-the-step-when-the-push-was-accepted',
            })

            const [result] = await processor.processInvocations([invocation])

            expect(result).toMatchObject({ finished: true, canceled: true })
            expect(result.logs.map((l) => l.message)).toContain(
                'Run canceled: the push step changed after the push was accepted'
            )
        })

        it('runs a captured event that carries the transactional push name', async () => {
            const flow = await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withTeamId(team.id)
                    .withStatus('active')
                    .withWorkflow({
                        actions: {
                            trigger: { type: 'trigger', config: { type: 'event', filters: {} } },
                            exit: { type: 'exit', config: {} },
                        },
                        edges: [{ from: 'trigger', to: 'exit', type: 'continue' }],
                    } as any)
                    .build()
            )
            const invocation = createSerializedHogFlowInvocation(flow, {
                event: { event: '$transactional_push', distinct_id: 'push_person', properties: {} } as any,
            })

            const [result] = await processor.processInvocations([invocation])

            expect(result).toMatchObject({ finished: true })
            expect(result.canceled).toBeFalsy()
        })

        it('should make minimal calls to the person manager', async () => {
            const personManagerSpy = jest.spyOn(processor['personsManager'] as any, 'fetchPersonsByDistinctIds')
            await processor.processInvocations(invocations)
            expect(personManagerSpy).toHaveBeenCalledTimes(1)
            expect(personManagerSpy.mock.calls[0][0]).toEqual([
                `${team.id}:distinct_A_1`,
                `${team.id}:distinct_A_2`,
                `${team2.id}:distinct_A_1`,
                `${team2.id}:missing_person`,
            ])
        })

        it('should resolve person by personId when distinct_id is empty (batch invocations)', async () => {
            const personUuid = 'dd3d6f80-60ad-45c3-bd61-e2300f2ba7f0'

            // Batch invocations set distinct_id: '' and use personId instead
            const invocation = createSerializedHogFlowInvocation(hogFlows[0], {
                event: {
                    distinct_id: '',
                    properties: { foo: 'batch' },
                } as any,
                personId: personUuid,
            })

            const results = (await processor.processInvocations([
                invocation,
            ])) as CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>[]

            expect(results).toHaveLength(1)
            expect(results[0].invocation.person?.properties).toEqual({
                name: 'Batch Person',
                email: 'batch@posthog.com',
            })
            expect(results[0].invocation.filterGlobals?.person?.id).toBe(personUuid)
        })

        it('persists the resolved person UUID into state so a re-parked wait keeps its person_id', async () => {
            const results = (await processor.processInvocations(
                invocations
            )) as CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>[]

            // invocation1 (distinct_A_1) resolves to Person A 1 — its UUID is written back into
            // state.personId, so a later re-park keeps person_id even if re-resolution transiently misses.
            // clickhouse_person wakes match on person_id only, so this is what lets a person-property
            // change wake the wait without relying on the polling backstop.
            expect(results[0].invocation.state.personId).toBe('dd3d6f80-60ad-45c3-bd61-e2300f2ba7e1')
            // invocation4 (missing_person) resolves to nothing — no person_id to persist.
            expect(results[3].invocation.state.personId).toBeUndefined()
        })

        it('supplies a refreshPerson hook that re-reads uncached and rebuilds the filter globals', async () => {
            // A wait step calls this before its first evaluation. Without it the wait evaluates the
            // person the dequeue cached, and a run that parks on a stale read has nothing left to wake it.
            const results = (await processor.processInvocations([
                createSerializedHogFlowInvocation(hogFlows[2], {
                    event: { distinct_id: 'distinct_A_1', properties: {} } as any,
                }),
            ])) as CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>[]

            const getPerson = jest.spyOn(processor['personsManager'], 'getCyclotronPerson').mockResolvedValue({
                id: 'dd3d6f80-60ad-45c3-bd61-e2300f2ba7e1',
                properties: { name: 'Person A 1', email: 'written-after-caching@posthog.com' },
                name: 'Person A 1',
                url: 'http://localhost:8000/project/1/person/distinct_A_1',
                distinct_id: 'distinct_A_1',
            })

            const refreshed = await results[0].invocation.refreshPerson!()

            expect(getPerson).toHaveBeenCalledWith(expect.any(Number), 'distinct_A_1', 'distinct_id', {
                forceFresh: true,
            })
            expect(refreshed.filterGlobals.person?.properties).toEqual({
                name: 'Person A 1',
                email: 'written-after-caching@posthog.com',
            })
        })

        it('reads the person fresh at dequeue when the flow has a push step', async () => {
            const pushFlow = await insertHogFlow(
                hub.postgres,
                new FixtureHogFlowBuilder()
                    .withName('Test Hog Flow with a push')
                    .withTeamId(team.id)
                    .withStatus('active')
                    .withWorkflow({
                        actions: {
                            trigger: { type: 'trigger', config: { type: 'event', filters: {} } },
                            push: {
                                type: 'function_push',
                                config: { template_id: 'template-native-push', inputs: {} } as any,
                            },
                            exit: { type: 'exit', config: {} },
                        },
                        edges: [
                            { from: 'trigger', to: 'push', type: 'continue' },
                            { from: 'push', to: 'exit', type: 'continue' },
                        ],
                    } as any)
                    .build()
            )
            const getPerson = jest.spyOn(processor['personsManager'], 'getCyclotronPerson')

            await processor.processInvocations([
                createSerializedHogFlowInvocation(pushFlow, {
                    event: { distinct_id: 'distinct_A_1', properties: {} } as any,
                }),
            ])

            expect(getPerson).toHaveBeenCalledWith(expect.any(Number), 'distinct_A_1', 'distinct_id', {
                forceFresh: true,
            })
        })

        it('reads the person fresh at dequeue when a matched event woke the wait', async () => {
            const event = { distinct_id: 'distinct_A_1', properties: {} } as any
            await processor.processInvocations([createSerializedHogFlowInvocation(hogFlows[2], { event })])

            const personRepository = processor['personsManager'][
                'personRepository'
            ] as jest.Mocked<PersonReadRepository>
            personRepository.fetchPersonsByDistinctIds.mockResolvedValueOnce([
                {
                    ...toInternalPerson({
                        id: '1',
                        uuid: 'dd3d6f80-60ad-45c3-bd61-e2300f2ba7e1',
                        teamId: team.id,
                        distinctId: 'distinct_A_1',
                        properties: { name: 'Person A 1', email: 'woke-the-wait@posthog.com' },
                    }),
                    distinct_id: 'distinct_A_1',
                },
            ])

            const results = (await processor.processInvocations([
                createSerializedHogFlowInvocation(hogFlows[2], {
                    event,
                    currentAction: { id: 'wait', startedAtTimestamp: Date.now(), eventMatched: true },
                }),
            ])) as CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>[]

            expect(results[0].invocation.person?.properties).toEqual({
                name: 'Person A 1',
                email: 'woke-the-wait@posthog.com',
            })
        })

        it('keeps the cached read at dequeue when the flow has no push step', async () => {
            const getPerson = jest.spyOn(processor['personsManager'], 'getCyclotronPerson')

            await processor.processInvocations([
                createSerializedHogFlowInvocation(hogFlows[0], {
                    event: { distinct_id: 'distinct_A_1', properties: {} } as any,
                }),
            ])

            expect(getPerson).toHaveBeenCalledWith(expect.any(Number), 'distinct_A_1', 'distinct_id', {
                forceFresh: false,
            })
        })

        it('runs a flow the replica does not have yet, and fails one missing from both or with no readable state', async () => {
            const [lateFlow, missingFlow] = ['Flow only the primary has', 'Flow neither database has'].map((name) =>
                new FixtureHogFlowBuilder()
                    .withName(name)
                    .withTeamId(team.id)
                    .withStatus('active')
                    .withSimpleWorkflow()
                    .build()
            )
            await insertHogFlow(hub.postgres, lateFlow)
            hideHogFlowsFromReplica(hub.postgres, [lateFlow.id])
            const [lateInvocation, missingInvocation] = [lateFlow, missingFlow].map((flow) =>
                createSerializedHogFlowInvocation(flow, {
                    event: { distinct_id: 'distinct_A_1', properties: {} } as any,
                })
            )

            const unreadableInvocation = {
                ...lateInvocation,
                id: new UUIDT().toString(),
                stateUnreadable: true as const,
            }

            const results = await processor.processInvocations([
                lateInvocation,
                missingInvocation,
                unreadableInvocation,
            ])

            expect(results).toHaveLength(2)
            expect(results).toEqual(
                expect.arrayContaining([
                    expect.objectContaining({
                        finished: true,
                        invocation: expect.objectContaining({ id: lateInvocation.id }),
                    }),
                    expect.objectContaining({
                        finished: true,
                        error: 'The run state could not be decrypted',
                        invocation: expect.objectContaining({
                            id: unreadableInvocation.id,
                            hogFlow: expect.objectContaining({ id: lateFlow.id }),
                            state: expect.objectContaining({ sensitive: true }),
                        }),
                    }),
                ])
            )
            expect(jobQueue.dequeueInvocations).toHaveBeenLastCalledWith([missingInvocation])
        })

        it.each([
            ['a run already queued', {}],
            ['a rerun', { rerunAttempts: 1 }],
        ])('runs %s to the end when the team is over its workflow quota', async (_name, context) => {
            const billableFlow = await insertHogFlow(hub.postgres, {
                ...new FixtureHogFlowBuilder().withTeamId(team.id).withStatus('active').withSimpleWorkflow().build(),
                billable_action_types: ['function', 'function_email'],
            })
            await setTeamQuotaLimited(hub, team, 'workflow_destinations_dispatched', true)

            const [result] = await processor.processInvocations([
                createSerializedHogFlowInvocation(billableFlow, {
                    event: { distinct_id: 'distinct_A_1', properties: {} } as any,
                    ...context,
                }),
            ])

            expect(result).toMatchObject({ finished: true, invocation: { hogFlow: { id: billableFlow.id } } })
            expect(result.canceled).toBeFalsy()
        })

        it('terminates invocations as canceled when the workflow is disabled after being queued', async () => {
            const hogFlow = hogFlows[0]

            const invocation1 = createSerializedHogFlowInvocation(hogFlow, {
                event: {
                    distinct_id: 'distinct_person_1',
                    properties: { foo: 'bar1' },
                } as any,
            })

            const invocation2 = createSerializedHogFlowInvocation(hogFlow, {
                event: {
                    distinct_id: 'distinct_person_2',
                    properties: { foo: 'bar2' },
                } as any,
            })

            // First batch: process invocation1 while workflow is active
            const results1 = (await processor.processInvocations([
                invocation1,
            ])) as CyclotronJobInvocationResult<CyclotronJobInvocationHogFlow>[]

            expect(results1).toHaveLength(1)
            expect(results1[0].invocation.filterGlobals?.properties?.foo).toBe('bar1')

            // Now disable the workflow (simulate user archiving it)
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET status = 'archived' WHERE id = $1`,
                [hogFlow.id],
                'disableHogFlow'
            )

            // Mark the hogflow for refresh so it fetches fresh data
            ;(processor['hogFlowManager'] as any)['lazyLoader'].markForRefresh(hogFlow.id)

            // Second batch: invocation2 wakes under a disabled workflow. It must terminate
            // through the result pipeline (terminal row, metric, log): a silent queue-side
            // flip would leave the run showing 'running' in the Invocations UI forever.
            const results2 = await processor.processInvocations([invocation2])

            expect(results2).toHaveLength(1)
            expect(results2[0].finished).toBe(true)
            expect(results2[0].canceled).toBe(true)
            expect(results2[0].error).toBeUndefined()
            expect(results2[0].logs.map((l) => l.message)).toContain('Run canceled: the workflow is no longer active')
            expect(results2[0].metrics).toEqual([
                expect.objectContaining({
                    team_id: hogFlow.team_id,
                    app_source_id: hogFlow.id,
                    metric_kind: 'other',
                    metric_name: 'canceled',
                    count: 1,
                }),
            ])
            // The flow must ride along on the canceled result: the monitoring services key the
            // terminal lifecycle row off its presence, so without it the row keys `hog_function`,
            // never collapses the `running` row, and the run stays stuck at `running` in the UI.
            expect((results2[0].invocation as CyclotronJobInvocationHogFlow).hogFlow?.id).toBe(hogFlow.id)
        })

        it('attaches the live flow to a cancel-requested run so the terminal row keys as hog_flow', async () => {
            const hogFlow = hogFlows[0]
            const invocation = createSerializedHogFlowInvocation(hogFlow, {
                event: { distinct_id: 'distinct_person_1', properties: { foo: 'bar1' } } as any,
            })
            invocation.cancelRequestedAt = DateTime.now()

            const results = await processor.processInvocations([invocation])

            expect(results).toHaveLength(1)
            expect(results[0].finished).toBe(true)
            expect(results[0].canceled).toBe(true)
            expect((results[0].invocation as CyclotronJobInvocationHogFlow).hogFlow?.id).toBe(hogFlow.id)
        })

        it.each([
            [
                'is canceled',
                (invocation: CyclotronJobInvocation) => (invocation.cancelRequestedAt = DateTime.now()),
                () => processor,
            ],
            [
                'lost its workflow',
                (invocation: CyclotronJobInvocation) => (invocation.functionId = new UUIDT().toString()),
                () => processor,
            ],
            [
                'is canceled on the sandbox email queue',
                (invocation: CyclotronJobInvocation) => (invocation.cancelRequestedAt = DateTime.now()),
                () => new CdpCyclotronWorkerEmailSandbox(hub, createCdpConsumerDeps(hub), jobQueue),
            ],
        ])(
            'releases the place in the frequency cap line of a held send whose run %s',
            async (_label, leave, worker) => {
                const valkey = createFrequencyCapValkeyPool(hub)!
                const line = { key: `@posthog/workflows-frequency-cap/test/${new UUIDT()}/held`, member: 'held-send' }
                await valkey.useClient({ name: 'test' }, (client) =>
                    client.zadd(line.key, Date.now() + 60_000, line.member)
                )
                const invocation = createSerializedHogFlowInvocation(hogFlows[0], {
                    event: { distinct_id: 'distinct_A_1', properties: {} } as any,
                    currentAction: { id: 'email', startedAtTimestamp: Date.now(), frequencyCapHoldLine: line },
                })
                leave(invocation)

                await worker().processInvocations([invocation])

                expect(
                    await valkey.useClient({ name: 'test' }, (client) => client.zscore(line.key, line.member))
                ).toBeNull()
            }
        )

        it('terminates cancel-requested invocations without loading the flow, so cancel works for deleted flows', async () => {
            const invocation = createSerializedHogFlowInvocation(hogFlows[0], {
                event: {
                    distinct_id: 'distinct_A_1',
                    properties: { foo: 'bar1' },
                } as any,
            })
            invocation.functionId = new UUIDT().toString() // flow no longer exists
            invocation.cancelRequestedAt = DateTime.now()

            const results = await processor.processInvocations([invocation])

            expect(results).toHaveLength(1)
            expect(results[0].finished).toBe(true)
            expect(results[0].canceled).toBe(true)
            expect(results[0].logs.map((l) => l.message)).toContain('Run canceled')
            expect(results[0].metrics).toEqual([
                expect.objectContaining({ metric_name: 'canceled', metric_kind: 'other', count: 1 }),
            ])
            // Even with no flow to load, the canceled result must still carry the flow id so the
            // invocation keys the terminal lifecycle row as `hog_flow` (not `hog_function`) and
            // collapses the earlier `running` row instead of leaving the run stuck at `running`.
            expect((results[0].invocation as CyclotronJobInvocationHogFlow).hogFlow?.id).toBe(invocation.functionId)
        })
    })

    describe('a run of a deactivated organization', () => {
        const deactivatedWorkCount = async (): Promise<number> => {
            const values = (await register.getSingleMetric('cdp_deactivated_organization_work_total')?.get())?.values
            return values?.find((v) => v.labels.stage === 'hog_flow_dispatch')?.value ?? 0
        }

        it.each<[string, boolean | null, number]>([
            ['off', false, 0],
            ['shadow', false, 1],
            ['shadow', true, 0],
            ['shadow', null, 0],
        ])('runs it in %s mode when the organization has is_active %s', async (mode, isActive, counted) => {
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                'UPDATE posthog_organization SET is_active = $1 WHERE id = $2',
                [isActive, team.organization_id],
                'setOrganizationActive'
            )
            const countBefore = await deactivatedWorkCount()
            const worker = new CdpCyclotronWorkerHogFlow(
                { ...hub, CDP_DEACTIVATED_ORGANIZATIONS_MODE: mode },
                createCdpConsumerDeps(hub),
                jobQueue
            )

            const results = await worker.processInvocations([
                createSerializedHogFlowInvocation(hogFlows[0], {
                    event: { distinct_id: 'distinct_A_1', properties: { foo: 'bar' } } as any,
                }),
            ])

            expect(results).toMatchObject([{ finished: true }])
            expect(results[0].error).toBeUndefined()
            expect((await deactivatedWorkCount()) - countBefore).toEqual(counted)
        })

        it('cancels a run of an archived workflow in shadow mode as before, and does not count it', async () => {
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                'UPDATE posthog_organization SET is_active = false WHERE id = $1',
                [team.organization_id],
                'setOrganizationActive'
            )
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                `UPDATE posthog_hogflow SET status = 'archived' WHERE id = $1`,
                [hogFlows[0].id],
                'archiveHogFlow'
            )
            const countBefore = await deactivatedWorkCount()
            const worker = new CdpCyclotronWorkerHogFlow(
                { ...hub, CDP_DEACTIVATED_ORGANIZATIONS_MODE: 'shadow' },
                createCdpConsumerDeps(hub),
                jobQueue
            )

            const results = await worker.processInvocations([
                createSerializedHogFlowInvocation(hogFlows[0], {
                    event: { distinct_id: 'distinct_A_1', properties: { foo: 'bar' } } as any,
                }),
            ])

            expect(results).toMatchObject([{ finished: true, canceled: true }])
            expect((await deactivatedWorkCount()) - countBefore).toEqual(0)
        })

        it('counts a run once in shadow mode when its batch fails to load and is retried', async () => {
            await hub.postgres.query(
                PostgresUse.COMMON_WRITE,
                'UPDATE posthog_organization SET is_active = false WHERE id = $1',
                [team.organization_id],
                'setOrganizationActive'
            )
            const missingFlow = new FixtureHogFlowBuilder()
                .withTeamId(team.id)
                .withStatus('active')
                .withSimpleWorkflow()
                .build()
            const batch = [hogFlows[0], missingFlow].map((flow) =>
                createSerializedHogFlowInvocation(flow, {
                    event: { distinct_id: 'distinct_A_1', properties: { foo: 'bar' } } as any,
                })
            )
            const countBefore = await deactivatedWorkCount()
            const worker = new CdpCyclotronWorkerHogFlow(
                { ...hub, CDP_DEACTIVATED_ORGANIZATIONS_MODE: 'shadow' },
                createCdpConsumerDeps(hub),
                jobQueue
            )
            jest.mocked(jobQueue.dequeueInvocations).mockRejectedValueOnce(new Error('dequeue failed'))

            await expect(worker.processInvocations(batch)).rejects.toThrow('dequeue failed')
            const countedAfterFailure = (await deactivatedWorkCount()) - countBefore
            const results = await worker.processInvocations(batch)

            expect(countedAfterFailure).toEqual(0)
            expect(results).toMatchObject([{ finished: true }])
            expect((await deactivatedWorkCount()) - countBefore).toEqual(1)
        })
    })
})
