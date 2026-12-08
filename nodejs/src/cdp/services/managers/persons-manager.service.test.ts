import { create } from '@bufbuild/protobuf'
import { Code, ConnectError, createRouterTransport } from '@connectrpc/connect'
import { DateTime } from 'luxon'

import { PersonHogService } from '~/common/generated/personhog/personhog/service/v1/service_pb'
import { ConsistencyLevel, TeamDistinctIdSchema } from '~/common/generated/personhog/personhog/types/v1/common_pb'
import {
    GetDistinctIdsForPersonsResponseSchema,
    GetPersonResponseSchema,
    PersonDistinctIdsSchema,
    PersonSchema,
    PersonWithTeamDistinctIdSchema,
    PersonsByDistinctIdsResponseSchema,
    PersonsResponseSchema,
} from '~/common/generated/personhog/personhog/types/v1/person_pb'
import { PersonHogClient } from '~/common/personhog/client'
import { PersonHogPersonReadRepository } from '~/common/personhog/personhog-person-read-repository'
import { INVALID_TEAM_ID_KEYS } from '~/tests/helpers/team'

import { PersonsManagerService } from './persons-manager.service'

jest.mock('~/common/utils/logger')

const textEncoder = new TextEncoder()

function jsonBytes(obj: unknown): Uint8Array {
    return textEncoder.encode(JSON.stringify(obj))
}

type TestPerson = {
    id: string
    uuid: string
    teamId: number
    properties: Record<string, any>
    distinctIds: string[]
    leader?: Record<string, any> | ConnectError
    follower?: Record<string, any>
    version?: number
    followerVersion?: number
    strongReads?: number
}

function makeProtoPerson(p: TestPerson) {
    return create(PersonSchema, {
        id: BigInt(p.id),
        uuid: p.uuid,
        teamId: BigInt(p.teamId),
        properties: jsonBytes(p.properties),
        createdAt: BigInt(DateTime.fromISO('2024-01-01T00:00:00Z', { zone: 'utc' }).toMillis()),
        version: BigInt(p.version ?? 1),
        isIdentified: true,
    })
}

function createTestPersonHogPersonReadRepository(
    persons: TestPerson[],
    personByIdConsistency: 'strong' | 'eventual' = 'strong'
): PersonHogPersonReadRepository {
    const transport = createRouterTransport(({ service }) => {
        service(PersonHogService, {
            getPersonsByDistinctIds: (req) => {
                const results = []
                for (const td of req.teamDistinctIds) {
                    const teamId = Number(td.teamId)
                    const match = persons.find((p) => p.teamId === teamId && p.distinctIds.includes(td.distinctId))
                    if (match) {
                        results.push(
                            create(PersonWithTeamDistinctIdSchema, {
                                person: makeProtoPerson(match),
                                key: create(TeamDistinctIdSchema, {
                                    teamId: td.teamId,
                                    distinctId: td.distinctId,
                                }),
                            })
                        )
                    }
                }
                return create(PersonsByDistinctIdsResponseSchema, { results })
            },
            getPersonsByUuids: (req) => {
                const teamId = Number(req.teamId)
                const matched = persons.filter((p) => p.teamId === teamId && req.uuids.includes(p.uuid))
                return create(PersonsResponseSchema, {
                    persons: matched.map(makeProtoPerson),
                    missingIds: [],
                })
            },
            getDistinctIdsForPersons: (req) => {
                const teamId = Number(req.teamId)
                const personDistinctIds = []
                for (const personId of req.personIds) {
                    const match = persons.find((p) => p.teamId === teamId && p.id === String(personId))
                    if (match && match.distinctIds.length > 0) {
                        const limit = req.limitPerPerson ? Number(req.limitPerPerson) : undefined
                        const ids = limit ? match.distinctIds.slice(0, limit) : match.distinctIds
                        personDistinctIds.push(
                            create(PersonDistinctIdsSchema, {
                                personId,
                                distinctIds: ids.map((d) => ({ distinctId: d })),
                            })
                        )
                    }
                }
                return create(GetDistinctIdsForPersonsResponseSchema, { personDistinctIds })
            },
            getPerson: (req) => {
                const match = persons.find((p) => p.teamId === Number(req.teamId) && p.id === String(req.personId))
                if (!match) {
                    throw new ConnectError('person not found', Code.NotFound)
                }
                const strong = req.readOptions?.consistency === ConsistencyLevel.STRONG
                if (strong) {
                    match.strongReads = (match.strongReads ?? 0) + 1
                }
                const answer = strong ? match.leader : match.follower
                if (answer instanceof ConnectError) {
                    throw answer
                }
                return create(GetPersonResponseSchema, {
                    person: makeProtoPerson({
                        ...match,
                        properties: answer ?? match.properties,
                        version: strong ? match.version : (match.followerVersion ?? match.version),
                    }),
                })
            },
        })
    })

    const client = PersonHogClient.fromTransport(transport)
    return new PersonHogPersonReadRepository(client, 'test', personByIdConsistency)
}

const TEAM_1 = 1
const TEAM_2 = 2

const TEST_PERSONS: TestPerson[] = [
    {
        id: '1',
        uuid: 'aaaaaaaa-0000-0000-0000-000000000001',
        teamId: TEAM_1,
        properties: { foo: '1' },
        distinctIds: ['distinct_id_A_1', 'distinct_id_A_2', 'distinct_id_A_3'],
    },
    {
        id: '2',
        uuid: 'aaaaaaaa-0000-0000-0000-000000000002',
        teamId: TEAM_1,
        properties: { foo: '2' },
        distinctIds: ['distinct_id_B_1'],
    },
    {
        id: '3',
        uuid: 'aaaaaaaa-0000-0000-0000-000000000003',
        teamId: TEAM_2,
        properties: { foo: '3' },
        distinctIds: ['distinct_id_A_1'],
    },
]

describe('PersonsManagerService', () => {
    jest.setTimeout(1000)

    const mockTeamManager = {
        getTeam: jest.fn().mockImplementation((teamId: number) => {
            if (teamId === TEAM_1 || teamId === TEAM_2) {
                return Promise.resolve({
                    id: teamId,
                    uuid: `team-uuid-${teamId}`,
                    organization_id: 'org-1',
                    person_display_name_properties: [],
                })
            }
            return Promise.resolve(null)
        }),
        hasAvailableFeature: jest.fn().mockResolvedValue(true),
    } as any

    let repo: PersonHogPersonReadRepository
    let manager: PersonsManagerService

    beforeEach(() => {
        jest.restoreAllMocks()
        repo = createTestPersonHogPersonReadRepository(TEST_PERSONS)
        manager = new PersonsManagerService(mockTeamManager, repo, 'http://localhost:8000')
    })

    describe('getCyclotronPerson with distinct_id', () => {
        it('returns the persons requested', async () => {
            const res = await Promise.all([
                manager.getCyclotronPerson(TEAM_1, 'distinct_id_A_1', 'distinct_id'),
                manager.getCyclotronPerson(TEAM_1, 'distinct_id_B_1', 'distinct_id'),
            ])

            expect(res).toEqual([
                {
                    id: TEST_PERSONS[0].uuid,
                    properties: { foo: '1' },
                    name: 'distinct_id_A_1',
                    url: `http://localhost:8000/project/${TEAM_1}/person/distinct_id_A_1`,
                    distinct_id: 'distinct_id_A_1',
                },
                {
                    id: TEST_PERSONS[1].uuid,
                    properties: { foo: '2' },
                    name: 'distinct_id_B_1',
                    url: `http://localhost:8000/project/${TEAM_1}/person/distinct_id_B_1`,
                    distinct_id: 'distinct_id_B_1',
                },
            ])
        })

        it('handles distinct IDs containing colons', async () => {
            const personsWithColons: TestPerson[] = [
                ...TEST_PERSONS,
                {
                    id: '10',
                    uuid: 'bbbbbbbb-0000-0000-0000-000000000010',
                    teamId: TEAM_1,
                    properties: { foo: 'colon1' },
                    distinctIds: ['foo:distinct_id_A_1'],
                },
                {
                    id: '11',
                    uuid: 'bbbbbbbb-0000-0000-0000-000000000011',
                    teamId: TEAM_1,
                    properties: { foo: 'colon2' },
                    distinctIds: ['foo:bar:distinct_id_B_1'],
                },
            ]
            const colonRepo = createTestPersonHogPersonReadRepository(personsWithColons)
            const colonManager = new PersonsManagerService(mockTeamManager, colonRepo, 'http://localhost:8000')

            const res = await Promise.all([
                colonManager.getCyclotronPerson(TEAM_1, 'foo:distinct_id_A_1', 'distinct_id'),
                colonManager.getCyclotronPerson(TEAM_1, 'foo:bar:distinct_id_B_1', 'distinct_id'),
            ])

            expect(res[0]!.distinct_id).toBe('foo:distinct_id_A_1')
            expect(res[0]!.url).toBe(`http://localhost:8000/project/${TEAM_1}/person/foo%3Adistinct_id_A_1`)
            expect(res[1]!.distinct_id).toBe('foo:bar:distinct_id_B_1')
            expect(res[1]!.url).toBe(`http://localhost:8000/project/${TEAM_1}/person/foo%3Abar%3Adistinct_id_B_1`)
        })

        it('returns different persons for different teams', async () => {
            const res = await Promise.all([
                manager.getCyclotronPerson(TEAM_1, 'distinct_id_A_1', 'distinct_id'),
                manager.getCyclotronPerson(TEAM_2, 'distinct_id_A_1', 'distinct_id'),
            ])

            expect(res[0]!.properties).toEqual({ foo: '1' })
            expect(res[1]!.properties).toEqual({ foo: '3' })
        })

        it('returns the same person for different distinct ids', async () => {
            const res = await Promise.all([
                manager.getCyclotronPerson(TEAM_1, 'distinct_id_A_1', 'distinct_id'),
                manager.getCyclotronPerson(TEAM_1, 'distinct_id_A_2', 'distinct_id'),
            ])

            expect(res[0]!.id).toEqual(res[1]!.id)
            expect(res[0]!.properties).toEqual(res[1]!.properties)
        })

        it('returns null when person does not exist', async () => {
            const result = await manager.getCyclotronPerson(TEAM_1, 'nonexistent', 'distinct_id')
            expect(result).toBeNull()
        })

        it('returns null when team does not exist', async () => {
            const result = await manager.getCyclotronPerson(99999, 'distinct_id_A_1', 'distinct_id')
            expect(result).toBeNull()
        })

        it('encodes special characters in distinct_id for URL', async () => {
            const personsWithEmail: TestPerson[] = [
                ...TEST_PERSONS,
                {
                    id: '20',
                    uuid: 'cccccccc-0000-0000-0000-000000000020',
                    teamId: TEAM_1,
                    properties: {},
                    distinctIds: ['user@example.com'],
                },
            ]
            const emailRepo = createTestPersonHogPersonReadRepository(personsWithEmail)
            const emailManager = new PersonsManagerService(mockTeamManager, emailRepo, 'http://localhost:8000')

            const result = await emailManager.getCyclotronPerson(TEAM_1, 'user@example.com', 'distinct_id')

            expect(result).toBeDefined()
            expect(result!.url).toBe(`http://localhost:8000/project/${TEAM_1}/person/user%40example.com`)
        })
    })

    describe('forceFresh', () => {
        it('re-reads a cached person, so a write made after it was cached is visible', async () => {
            // A hogflow run enrolling just after a person write evaluates its first wait against this
            // read. Serving the pre-write cache entry there parks the run with nothing left to wake it.
            const cachedRead = await manager.getCyclotronPerson(TEAM_1, 'distinct_id_A_1', 'distinct_id')
            expect(cachedRead?.properties).toEqual({ foo: '1' })

            jest.spyOn(repo, 'fetchPersonsByDistinctIds').mockResolvedValue([
                {
                    uuid: TEST_PERSONS[0].uuid,
                    team_id: TEAM_1,
                    distinct_id: 'distinct_id_A_1',
                    properties: { foo: 'written-after-caching' },
                },
            ] as any)

            expect((await manager.getCyclotronPerson(TEAM_1, 'distinct_id_A_1', 'distinct_id'))?.properties).toEqual({
                foo: '1',
            })
            expect(
                (await manager.getCyclotronPerson(TEAM_1, 'distinct_id_A_1', 'distinct_id', { forceFresh: true }))
                    ?.properties
            ).toEqual({ foo: 'written-after-caching' })
        })
    })

    describe('consistent reads', () => {
        const NEW_USER = {
            id: '30',
            uuid: 'dddddddd-0000-0000-0000-000000000030',
            teamId: TEAM_1,
            distinctIds: ['new_user'],
        }

        const newUser = (replica: Record<string, any>, leader: Record<string, any> | ConnectError): TestPerson => ({
            ...NEW_USER,
            properties: replica,
            leader,
        })

        const consistentManager = (person: TestPerson): PersonsManagerService => {
            const consistentRepo = createTestPersonHogPersonReadRepository([person])
            return new PersonsManagerService(mockTeamManager, consistentRepo, 'http://localhost:8000', consistentRepo)
        }

        type ConsistentReadCase = {
            name: string
            replica: Record<string, any>
            leader: Record<string, any> | ConnectError
            kind: 'distinct_id' | 'person_id'
            forceFresh?: boolean
            requiredProperties?: string[]
            expected: Record<string, any>
        }

        it.each<ConsistentReadCase>([
            {
                name: 'reads a stub from the leader by distinct id',
                replica: {},
                leader: { email: 'new@example.com' },
                kind: 'distinct_id',
                expected: { email: 'new@example.com' },
            },
            {
                name: 'reads a stub from the leader by person id',
                replica: {},
                leader: { email: 'new@example.com' },
                kind: 'person_id',
                expected: { email: 'new@example.com' },
            },
            {
                name: 'reads a forceFresh lookup from the leader',
                replica: { plan: 'free' },
                leader: { plan: 'paid' },
                kind: 'distinct_id',
                forceFresh: true,
                expected: { plan: 'paid' },
            },
            {
                name: 'keeps the replica properties of a settled person',
                replica: { plan: 'free' },
                leader: { plan: 'paid' },
                kind: 'distinct_id',
                expected: { plan: 'free' },
            },
            {
                name: 'keeps the replica properties when the router has no leader',
                replica: { plan: 'free' },
                leader: new ConnectError('leader backend not configured for this router', Code.Unimplemented),
                kind: 'distinct_id',
                forceFresh: true,
                expected: { plan: 'free' },
            },
            {
                name: 'reads a required property the replica does not have from the leader',
                replica: { plan: 'free' },
                leader: { plan: 'free', email: 'new@example.com' },
                kind: 'distinct_id',
                requiredProperties: ['email'],
                expected: { plan: 'free', email: 'new@example.com' },
            },
            {
                name: 'keeps the replica properties when it has every required property',
                replica: { plan: 'free' },
                leader: { plan: 'paid' },
                kind: 'distinct_id',
                requiredProperties: ['plan'],
                expected: { plan: 'free' },
            },
        ])('$name', async ({ replica, leader, kind, forceFresh, requiredProperties, expected }) => {
            const person = await consistentManager(newUser(replica, leader)).getCyclotronPerson(
                TEAM_1,
                kind === 'distinct_id' ? 'new_user' : NEW_USER.uuid,
                kind,
                { forceFresh, requiredProperties }
            )

            expect(person?.id).toEqual(NEW_USER.uuid)
            expect(person?.properties).toEqual(expected)
        })

        it('keeps the leader properties for a later lookup that does not ask for forceFresh', async () => {
            const manager = consistentManager(newUser({ plan: 'free' }, { plan: 'paid' }))

            await manager.getCyclotronPerson(TEAM_1, 'new_user', 'distinct_id', { forceFresh: true })
            const later = await manager.getCyclotronPerson(TEAM_1, 'new_user', 'distinct_id')

            expect(later?.properties).toEqual({ plan: 'paid' })
        })

        it('asks the leader once for each required property the person does not have', async () => {
            const person = newUser({ plan: 'free' }, { plan: 'free' })
            const manager = consistentManager(person)
            const lookup = (key: string): ReturnType<PersonsManagerService['getCyclotronPerson']> =>
                manager.getCyclotronPerson(TEAM_1, 'new_user', 'distinct_id', { requiredProperties: [key] })

            await lookup('email')
            await lookup('email')
            expect(person.strongReads).toBe(1)

            await lookup('phone')
            expect(person.strongReads).toBe(2)
        })

        it('asks a follower again for a required property it did not have', async () => {
            const person: TestPerson = { ...NEW_USER, properties: { plan: 'free' }, follower: { plan: 'free' } }
            const followerRepo = createTestPersonHogPersonReadRepository([person], 'eventual')
            const manager = new PersonsManagerService(
                mockTeamManager,
                followerRepo,
                'http://localhost:8000',
                followerRepo
            )
            const lookup = (): ReturnType<PersonsManagerService['getCyclotronPerson']> =>
                manager.getCyclotronPerson(TEAM_1, 'new_user', 'distinct_id', { requiredProperties: ['email'] })

            await lookup()
            person.follower = { plan: 'free', email: 'new@example.com' }
            const later = await lookup()

            expect(later?.properties).toEqual({ plan: 'free', email: 'new@example.com' })
        })

        it('takes a follower answer only when it is not older than the person it has', async () => {
            const person: TestPerson = {
                ...NEW_USER,
                properties: { plan: 'free' },
                version: 2,
                follower: { plan: 'free', token: 'removed' },
                followerVersion: 1,
            }
            const followerRepo = createTestPersonHogPersonReadRepository([person], 'eventual')
            const manager = new PersonsManagerService(
                mockTeamManager,
                followerRepo,
                'http://localhost:8000',
                followerRepo
            )
            const lookup = async (): Promise<Record<string, any> | undefined> =>
                (await manager.getCyclotronPerson(TEAM_1, 'new_user', 'distinct_id', { requiredProperties: ['email'] }))
                    ?.properties

            expect(await lookup()).toEqual({ plan: 'free' })

            person.follower = { plan: 'paid' }
            person.followerVersion = 4
            expect(await lookup()).toEqual({ plan: 'paid' })

            person.follower = { plan: 'trial' }
            person.followerVersion = 3
            expect(await lookup()).toEqual({ plan: 'paid' })
        })

        it('reads a stub from the leader again after the leader had nothing for it', async () => {
            const person = newUser({}, {})
            const manager = consistentManager(person)

            await manager.getCyclotronPerson(TEAM_1, 'new_user', 'distinct_id')
            person.leader = { email: 'new@example.com' }
            const later = await manager.getCyclotronPerson(TEAM_1, 'new_user', 'distinct_id')

            expect(later?.properties).toEqual({ email: 'new@example.com' })
        })

        it('sends one leader read for concurrent lookups of the same person', async () => {
            const person = newUser({ plan: 'free' }, { plan: 'paid' })
            const manager = consistentManager(person)
            const freshLookup = (): ReturnType<PersonsManagerService['getCyclotronPerson']> =>
                manager.getCyclotronPerson(TEAM_1, 'new_user', 'distinct_id', { forceFresh: true })

            const lookups = await Promise.all([freshLookup(), freshLookup()])

            expect(lookups.map((lookup) => lookup?.properties)).toEqual([{ plan: 'paid' }, { plan: 'paid' }])
            expect(person.strongReads).toBe(1)
        })

        it.each([
            {
                name: 'uses the replica properties for a while after a leader read fails, then asks the leader again',
                firstAnswer: new ConnectError('deadline exceeded', Code.DeadlineExceeded),
                nextLookup: { plan: 'free' },
            },
            {
                name: 'keeps asking the leader after it had no such person',
                firstAnswer: new ConnectError('person not found', Code.NotFound),
                nextLookup: { plan: 'paid' },
            },
        ])('$name', async ({ firstAnswer, nextLookup }) => {
            const person = newUser({ plan: 'free' }, firstAnswer)
            const manager = consistentManager(person)
            const freshProperties = async (): Promise<Record<string, any> | undefined> =>
                (await manager.getCyclotronPerson(TEAM_1, 'new_user', 'distinct_id', { forceFresh: true }))?.properties
            const firstReadAt = Date.now()
            const now = jest.spyOn(Date, 'now').mockReturnValue(firstReadAt)

            await freshProperties()
            person.leader = { plan: 'paid' }
            expect(await freshProperties()).toEqual(nextLookup)

            now.mockReturnValue(firstReadAt + 60_000)
            expect(await freshProperties()).toEqual({ plan: 'paid' })
        })
    })

    describe('getCyclotronPerson with person_id', () => {
        it('returns a person by UUID and resolves distinct_id', async () => {
            const result = await manager.getCyclotronPerson(TEAM_1, TEST_PERSONS[0].uuid, 'person_id')

            expect(result).toEqual(
                expect.objectContaining({
                    id: TEST_PERSONS[0].uuid,
                    properties: { foo: '1' },
                    distinct_id: 'distinct_id_A_1',
                })
            )
        })

        it('returns null for a UUID that does not exist', async () => {
            const result = await manager.getCyclotronPerson(TEAM_1, 'zzzzzzzz-0000-0000-0000-000000000000', 'person_id')
            expect(result).toBeNull()
        })

        it('returns the correct person for each team when UUIDs differ', async () => {
            const res = await Promise.all([
                manager.getCyclotronPerson(TEAM_1, TEST_PERSONS[0].uuid, 'person_id'),
                manager.getCyclotronPerson(TEAM_2, TEST_PERSONS[2].uuid, 'person_id'),
            ])

            expect(res).toEqual([
                expect.objectContaining({ id: TEST_PERSONS[0].uuid, properties: { foo: '1' } }),
                expect.objectContaining({ id: TEST_PERSONS[2].uuid, properties: { foo: '3' } }),
            ])
        })

        it('returns null when queried under the wrong team', async () => {
            const result = await manager.getCyclotronPerson(TEAM_2, TEST_PERSONS[0].uuid, 'person_id')
            expect(result).toBeNull()
        })
    })

    it.each(
        INVALID_TEAM_ID_KEYS.flatMap((key) => [
            [key, 'distinct_id', 'distinct_id_A_1'] as const,
            [key, 'person_id', TEST_PERSONS[0].uuid] as const,
        ])
    )(
        'returns null for invalid team id %p by %s without failing the valid team in the same load',
        async (key, kind, id) => {
            const [valid, invalid] = await Promise.all([
                manager.getCyclotronPerson(TEAM_1, id, kind),
                manager.getCyclotronPerson(key as unknown as number, id, kind),
            ])

            expect(valid?.properties).toEqual({ foo: '1' })
            expect(invalid).toBeNull()
        }
    )

    describe('error handling', () => {
        it('propagates errors when personhog is unavailable', async () => {
            const failingTransport = createRouterTransport(({ service }) => {
                service(PersonHogService, {
                    getPersonsByDistinctIds: () => {
                        throw new ConnectError('unavailable', Code.Unavailable)
                    },
                })
            })
            const failingClient = PersonHogClient.fromTransport(failingTransport)
            const failingRepo = new PersonHogPersonReadRepository(failingClient, 'test')
            const failingManager = new PersonsManagerService(mockTeamManager, failingRepo, 'http://localhost:8000')

            await expect(failingManager.getCyclotronPerson(TEAM_1, 'distinct_id_A_1', 'distinct_id')).rejects.toThrow()
        })
    })
})
