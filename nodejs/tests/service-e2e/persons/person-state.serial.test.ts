// Serial: the PersonHog stack binds fixed ports.
import { kafkaRecordsOn, mockProducer } from '~/tests/helpers/mocks/producer.mock'

import { DateTime } from 'luxon'

import { defaultConfig } from '~/common/config/config'
import {
    KAFKA_INGESTION_WARNINGS,
    KAFKA_PERSON,
    KAFKA_PERSON_DISTINCT_ID,
    KAFKA_PERSON_MERGE_EVENTS,
} from '~/common/config/kafka-topics'
import {
    ASYNC_OUTPUT,
    INGESTION_WARNINGS_OUTPUT,
    PERSONS_OUTPUT,
    PERSON_DISTINCT_IDS_OUTPUT,
    PERSON_MERGE_EVENTS_OUTPUT,
} from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { SingleIngestionOutput } from '~/common/outputs/single-ingestion-output'
import { fetchDistinctIdValues } from '~/common/persons/repositories/test-helpers'
import { PostgresUse } from '~/common/utils/db/postgres'
import { parseJSON } from '~/common/utils/json-parse'
import { UUIDT } from '~/common/utils/utils'
import { PersonContext, PersonOutputs } from '~/ingestion/common/persons/person-context'
import { PersonEventProcessor } from '~/ingestion/common/persons/person-event-processor'
import { PersonMergeService } from '~/ingestion/common/persons/person-merge-service'
import {
    MergeMode,
    PersonMergeCallFailedError,
    PersonMergeLimitExceededError,
    PersonMergeResult,
    createDefaultSyncMergeMode,
} from '~/ingestion/common/persons/person-merge-types'
import { PersonPropertyService } from '~/ingestion/common/persons/person-property-service'
import { EventOps } from '~/ingestion/common/persons/person-update'
import { uuidFromDistinctId } from '~/ingestion/common/persons/person-uuid'
import { PersonhogPersonsStore } from '~/ingestion/common/persons/personhog-persons-store'
import { BatchBoundPersonsStore } from '~/ingestion/common/persons/persons-store-for-batch'
import { PipelineResultType, isDlqResult, isOkResult, isRedirectResult } from '~/ingestion/framework/results'
import { PluginEvent, Properties } from '~/plugin-scaffold'
import { ClickHousePerson, ClickHousePersonDistinctId2, InternalPerson, Team } from '~/types'

import { waitForExpect } from '../../helpers/expectations'
import { IngestionTestInfra, createIngestionTestInfra } from '../../helpers/ingestion-e2e'
import { KafkaTopicTail, tailKafkaTopic } from '../../helpers/kafka'
import { PersonhogTestStores, SeedPersonOptions, createPersonhogTestStores } from '../../helpers/personhog-persons'
import { PersonhogTestStack, startPersonhogTestStack } from '../../helpers/personhog-stack'
import { createOrganization, createTeam, fetchPostgresPersons, getTeam, insertRow } from '../../helpers/sql'

jest.setTimeout(300_000)

interface ContextOptions {
    store?: PersonhogPersonsStore
    team?: Team
    mergeMode?: MergeMode
    updateIsIdentified?: boolean
}

describe('PersonState.processEvent()', () => {
    let stack: PersonhogTestStack
    let stores: PersonhogTestStores
    let infra: IngestionTestInfra
    let personOutputs: PersonOutputs

    let teamId: number
    let mainTeam: Team
    let organizationId: string

    const newUserDistinctId = 'new-user'
    let newUserUuid: string
    const oldUserDistinctId = 'old-user'
    let oldUserUuid: string
    const firstUserDistinctId = 'first'
    let firstUserUuid: string
    const secondUserDistinctId = 'second'
    let secondUserUuid: string

    const timestamp = DateTime.fromISO('2020-01-01T12:00:05.200Z').toUTC()
    const timestamp2 = DateTime.fromISO('2020-02-02T12:00:05.200Z').toUTC()
    const timestampch = '2020-01-01 12:00:05'

    const tails: KafkaTopicTail[] = []

    beforeAll(async () => {
        stack = await startPersonhogTestStack({
            personsDatabaseUrl: defaultConfig.PERSONS_DATABASE_URL,
            kafkaHosts: defaultConfig.KAFKA_HOSTS,
        })
    })

    afterAll(async () => {
        await stack?.stop()
    })

    beforeEach(async () => {
        stack.assertRunning()
        infra = await createIngestionTestInfra()
        organizationId = await createOrganization(infra.postgres)
        teamId = await createTeam(infra.postgres, organizationId)
        mainTeam = (await getTeam(infra.postgres, teamId))!

        newUserUuid = uuidFromDistinctId(teamId, newUserDistinctId)
        oldUserUuid = uuidFromDistinctId(teamId, oldUserDistinctId)
        firstUserUuid = uuidFromDistinctId(teamId, firstUserDistinctId)
        secondUserUuid = uuidFromDistinctId(teamId, secondUserDistinctId)

        stores = createPersonhogTestStores({ ...infra.config, ...stack.config })
        // The context's type asks for the person outputs; under PersonHog only the warnings output is produced to.
        const output = (name: string, topic: string): SingleIngestionOutput =>
            new SingleIngestionOutput(name, topic, mockProducer, 'test')
        personOutputs = new IngestionOutputs({
            [PERSONS_OUTPUT]: output(PERSONS_OUTPUT, KAFKA_PERSON),
            [PERSON_DISTINCT_IDS_OUTPUT]: output(PERSON_DISTINCT_IDS_OUTPUT, KAFKA_PERSON_DISTINCT_ID),
            [INGESTION_WARNINGS_OUTPUT]: output(INGESTION_WARNINGS_OUTPUT, KAFKA_INGESTION_WARNINGS),
            [PERSON_MERGE_EVENTS_OUTPUT]: output(PERSON_MERGE_EVENTS_OUTPUT, KAFKA_PERSON_MERGE_EVENTS),
        })
    })

    afterEach(async () => {
        jest.restoreAllMocks()
        await Promise.allSettled(tails.splice(0).map((tail) => tail.close()))
        stores?.close()
        await infra?.close()
    })

    function personContext(event: Partial<PluginEvent>, options: ContextOptions = {}): PersonContext {
        const team = options.team ?? mainTeam
        const context = new PersonContext(
            // The event uuid derives the merge op id, so every event carries one.
            { team_id: team.id, properties: {}, uuid: new UUIDT().toString(), ...event } as PluginEvent,
            team,
            event.distinct_id!,
            timestamp,
            true,
            personOutputs,
            new BatchBoundPersonsStore(options.store ?? stores.openStore(), 0),
            0,
            options.mergeMode ?? createDefaultSyncMergeMode(),
            false,
            false
        )
        context.updateIsIdentified = options.updateIsIdentified ?? false
        return context
    }

    const personPropertyService = (event: Partial<PluginEvent>, options?: ContextOptions): PersonPropertyService =>
        new PersonPropertyService(personContext(event, options))

    const personMergeService = (event: Partial<PluginEvent>, options?: ContextOptions): PersonMergeService =>
        new PersonMergeService(personContext(event, options))

    function personProcessor(
        event: Partial<PluginEvent>,
        options: ContextOptions & { mergeService?: PersonMergeService } = {}
    ): PersonEventProcessor {
        const context = personContext(event, options)
        return new PersonEventProcessor(
            context,
            new PersonPropertyService(context),
            options.mergeService ?? new PersonMergeService(context)
        )
    }

    const seed = (
        distinctId: string,
        options: Omit<SeedPersonOptions, 'teamId' | 'distinctId'> = {}
    ): Promise<InternalPerson> => stores.seedPerson({ teamId, distinctId, createdAt: timestamp, ...options })

    function mergedPerson(result: PersonMergeResult): InternalPerson | undefined {
        if (!result.success) {
            throw new Error(`Expected a successful merge result, got ${result.error}`)
        }
        return result.person
    }

    async function handleIdentifyOrAlias(
        event: Partial<PluginEvent>,
        options?: ContextOptions
    ): Promise<{ person: InternalPerson | undefined; mergeService: PersonMergeService }> {
        const mergeService = personMergeService(event, options)
        const result = await mergeService.handleIdentifyOrAlias()
        const person = mergedPerson(result)
        await mergeService.getContext().personStore.flush()
        return { person, mergeService }
    }

    async function merge(
        sourceDistinctId: string,
        targetDistinctId: string,
        options?: ContextOptions
    ): Promise<{ result: PersonMergeResult; mergeService: PersonMergeService }> {
        const mergeService = personMergeService({}, options)
        const result = await mergeService.merge(sourceDistinctId, targetDistinctId, teamId, timestamp)
        await mergeService.getContext().personStore.flush()
        return { result, mergeService }
    }

    const setOps = (set: Properties, unset: string[] = []): EventOps => ({
        set,
        setOnce: {},
        unset,
        denied: false,
        shouldForceUpdate: true,
        eventName: '$set',
    })

    /** The person PersonHog resolves the distinct id to now, read by a store with nothing cached. */
    const personInPersonhog = (distinctId: string): Promise<InternalPerson | null> =>
        stores.openStore().fetchForUpdate(teamId, distinctId, 0)

    /** Waits for the PersonHog writer to bring the team's live persons in Postgres to exactly the expected set. */
    const waitForPersons = (...expected: Partial<Record<keyof InternalPerson, unknown>>[]): Promise<InternalPerson[]> =>
        waitForExpect(async () => {
            const persons = await fetchPostgresPersons(infra.postgres, teamId)
            expect(persons).toHaveLength(expected.length)
            for (const person of expected) {
                expect(persons).toContainEqual(expect.objectContaining(person))
            }
            return persons
        })

    const waitForDistinctIds = (uuid: string, distinctIds: string[]): Promise<void> =>
        waitForExpect(async () => {
            const person = (await fetchPostgresPersons(infra.postgres, teamId)).find((p) => p.uuid === uuid)
            expect(person).toBeDefined()
            expect((await fetchDistinctIdValues(infra.postgres, person!)).sort()).toEqual([...distinctIds].sort())
        })

    async function tailTopic(topic: string): Promise<KafkaTopicTail> {
        const tail = await tailKafkaTopic(topic)
        tails.push(tail)
        return tail
    }

    interface PersonFeed {
        persons: KafkaTopicTail
        distinctIds: KafkaTopicTail
    }

    /** Follows the topics ClickHouse reads persons and distinct ids from. Opened before the persons it should see exist. */
    const tailPersonFeed = async (): Promise<PersonFeed> => ({
        persons: await tailTopic(KAFKA_PERSON),
        distinctIds: await tailTopic(KAFKA_PERSON_DISTINCT_ID),
    })

    /** What a ClickHouse replacing table keeps of the team's messages: for each key, the one with the highest version. */
    async function latestByVersion<T extends { team_id: number; version: number }>(
        tail: KafkaTopicTail,
        keyOf: (row: T) => string
    ): Promise<T[]> {
        const latest = new Map<string, T>()
        for (const message of await tail.read()) {
            const row: T = parseJSON(message.value!.toString())
            const held = latest.get(keyOf(row))
            if (row.team_id === teamId && (!held || row.version >= held.version)) {
                latest.set(keyOf(row), row)
            }
        }
        return [...latest.values()]
    }

    const latestPersons = (feed: PersonFeed): Promise<ClickHousePerson[]> =>
        latestByVersion<ClickHousePerson>(feed.persons, (row) => row.id)

    const latestDistinctIds = (feed: PersonFeed): Promise<ClickHousePersonDistinctId2[]> =>
        latestByVersion<ClickHousePersonDistinctId2>(feed.distinctIds, (row) => row.distinct_id)

    /** The feed leaves ClickHouse with the survivor holding both ids, and the merged-away person's death document. */
    const waitForMergeOnPersonFeed = (
        feed: PersonFeed,
        merged: {
            survivorUuid: string
            survivorDistinctId: string
            properties: Properties
            sourceUuid: string
            movedDistinctId: string
        }
    ): Promise<void> =>
        waitForExpect(async () => {
            const persons = await latestPersons(feed)
            expect(persons).toHaveLength(2)
            expect(persons).toEqual(
                expect.arrayContaining([
                    expect.objectContaining({
                        id: merged.survivorUuid,
                        created_at: timestampch,
                        is_identified: 1,
                        is_deleted: 0,
                    }),
                    expect.objectContaining({ id: merged.sourceUuid, is_deleted: 1 }),
                ])
            )
            expect(parseJSON(persons.find((p) => p.id === merged.survivorUuid)!.properties)).toEqual(merged.properties)
            expect(await latestDistinctIds(feed)).toEqual(
                expect.arrayContaining([
                    expect.objectContaining({
                        distinct_id: merged.survivorDistinctId,
                        person_id: merged.survivorUuid,
                        version: 0,
                        is_deleted: 0,
                    }),
                    expect.objectContaining({
                        distinct_id: merged.movedDistinctId,
                        person_id: merged.survivorUuid,
                        version: 1,
                        is_deleted: 0,
                    }),
                ])
            )
        }, 30_000)

    describe('on person creation', () => {
        it('creates deterministic person uuids that are different between teams', async () => {
            const event = { event: '$pageview', distinct_id: newUserDistinctId, uuid: new UUIDT().toString() }
            const [personPrimaryTeam] = await personPropertyService(event).updateProperties()

            const otherTeamId = await createTeam(infra.postgres, organizationId)
            const otherTeam = (await getTeam(infra.postgres, otherTeamId))!
            const [personOtherTeam] = await personPropertyService(event, { team: otherTeam }).updateProperties()

            expect(personPrimaryTeam.uuid).toEqual(uuidFromDistinctId(teamId, newUserDistinctId))
            expect(personOtherTeam.uuid).toEqual(uuidFromDistinctId(otherTeamId, newUserDistinctId))
            expect(personPrimaryTeam.uuid).not.toEqual(personOtherTeam.uuid)
        })

        it('creates person if they are new', async () => {
            const event_uuid = new UUIDT().toString()
            const store = stores.openStore()
            const fetchForUpdate = jest.spyOn(store, 'fetchForUpdate')
            const applyEventOps = jest.spyOn(store, 'applyEventOps')
            const [person] = await personPropertyService(
                {
                    event: '$pageview',
                    distinct_id: newUserDistinctId,
                    uuid: event_uuid,
                    properties: { $set: { null_byte: '\u0000' } },
                },
                { store }
            ).updateProperties()

            expect(person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: newUserUuid,
                    properties: { $creator_event_uuid: event_uuid, null_byte: '\uFFFD' },
                    created_at: timestamp,
                    is_identified: false,
                })
            )

            expect(fetchForUpdate).toHaveBeenCalledTimes(1)
            expect(applyEventOps).not.toHaveBeenCalled()

            const { uuid, properties, is_identified, created_at } = person
            await waitForPersons({ uuid, properties, is_identified, created_at })
            await waitForDistinctIds(newUserUuid, [newUserDistinctId])
        })

        it('handles person being created in a race condition', async () => {
            await seed(newUserDistinctId)

            const store = stores.openStore()
            // The lookup misses, as it does when another writer creates the person right after it.
            jest.spyOn(store, 'fetchForUpdate').mockResolvedValueOnce(null)

            const [person] = await personPropertyService(
                { event: '$pageview', distinct_id: newUserDistinctId },
                { store }
            ).handleUpdate()
            await store.flush()

            expect(person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: newUserUuid,
                    properties: {},
                    created_at: timestamp,
                    is_identified: false,
                })
            )

            const { uuid, properties, is_identified, created_at } = person
            await waitForPersons({ uuid, properties, is_identified, created_at })
            await waitForDistinctIds(newUserUuid, [newUserDistinctId])
        })

        it('handles person being created in a race condition updates properties if needed', async () => {
            await seed(newUserDistinctId, { properties: { b: 3, c: 4 } })

            const store = stores.openStore()
            jest.spyOn(store, 'fetchForUpdate').mockResolvedValueOnce(null)

            const [person] = await personPropertyService(
                {
                    event: '$pageview',
                    distinct_id: newUserDistinctId,
                    properties: {
                        $set_once: { c: 3, e: 4 },
                        $set: { b: 4 },
                    },
                },
                { store }
            ).handleUpdate()
            await store.flush()

            expect(person).toMatchObject({
                id: expect.any(String),
                uuid: newUserUuid,
                properties: { b: 4, c: 4, e: 4 },
                created_at: timestamp,
                is_identified: false,
            })

            await waitForPersons({
                uuid: newUserUuid,
                created_at: timestamp,
                is_identified: false,
                properties: { b: 4, c: 4, e: 4 },
            })
            await waitForDistinctIds(newUserUuid, [newUserDistinctId])
        })

        it('creates person with properties', async () => {
            const store = stores.openStore()
            const fetchForUpdate = jest.spyOn(store, 'fetchForUpdate')
            const applyEventOps = jest.spyOn(store, 'applyEventOps')
            const [person] = await personPropertyService(
                {
                    event: '$pageview',
                    distinct_id: newUserDistinctId,
                    properties: {
                        $set_once: { a: 1, b: 2 },
                        $set: { b: 3, c: 4 },
                    },
                },
                { store }
            ).updateProperties()

            expect(person).toMatchObject({
                id: expect.any(String),
                uuid: newUserUuid,
                properties: { a: 1, b: 3, c: 4 },
                created_at: timestamp,
                is_identified: false,
            })

            expect(fetchForUpdate).toHaveBeenCalledTimes(1)
            expect(applyEventOps).not.toHaveBeenCalled()

            const { uuid, properties, is_identified, created_at } = person
            await waitForPersons({ uuid, properties, is_identified, created_at })
            await waitForDistinctIds(newUserUuid, [newUserDistinctId])
        })
    })

    describe('on person update', () => {
        it('updates person properties', async () => {
            await seed(newUserDistinctId, { properties: { b: 3, c: 4, toString: {} } })

            const store = stores.openStore()
            const fetchForUpdate = jest.spyOn(store, 'fetchForUpdate')
            const [person] = await personPropertyService(
                {
                    event: '$pageview',
                    distinct_id: newUserDistinctId,
                    properties: {
                        $set_once: { c: 3, e: 4 },
                        $set: { b: 4, toString: 1, null_byte: '\u0000' },
                    },
                },
                { store }
            ).updateProperties()
            await store.flush()

            expect(person).toMatchObject({
                id: expect.any(String),
                uuid: newUserUuid,
                properties: { b: 4, c: 4, e: 4, toString: 1, null_byte: '\u0000' },
                is_identified: false,
            })

            expect(fetchForUpdate).toHaveBeenCalledTimes(1)

            await waitForPersons({
                uuid: newUserUuid,
                created_at: timestamp,
                is_identified: false,
                properties: { b: 4, c: 4, e: 4, toString: 1, null_byte: '\uFFFD' },
            })
        })

        it.each(['$$heatmap', '$exception'])('does not update person properties for %s', async (event: string) => {
            const originalPersonProperties = { b: 3, c: 4, toString: {} }
            await seed(newUserDistinctId, { properties: originalPersonProperties })

            const store = stores.openStore()
            const fetchForUpdate = jest.spyOn(store, 'fetchForUpdate')
            const [person] = await personPropertyService(
                {
                    event: event,
                    distinct_id: newUserDistinctId,
                    properties: {
                        $set_once: { c: 3, e: 4 },
                        $set: { b: 4, toString: 1, null_byte: '\u0000' },
                    },
                },
                { store }
            ).updateProperties()
            await store.flush()

            expect(person).toMatchObject({
                id: expect.any(String),
                uuid: newUserUuid,
                properties: originalPersonProperties,
                created_at: timestamp,
                is_identified: false,
            })

            expect(fetchForUpdate).toHaveBeenCalledTimes(1)

            expect((await personInPersonhog(newUserDistinctId))?.properties).toEqual(originalPersonProperties)
            await waitForPersons({ uuid: newUserUuid, properties: originalPersonProperties, is_identified: false })
        })

        it('skips database write when only filtered properties change (batch-level filtering)', async () => {
            await seed(newUserDistinctId, { properties: { $current_url: 123 } })

            const store = stores.openStore()
            const fetchForUpdate = jest.spyOn(store, 'fetchForUpdate')
            const [person] = await personPropertyService(
                {
                    event: '$pageview',
                    distinct_id: newUserDistinctId,
                    properties: {
                        $set: { $current_url: 4 },
                    },
                },
                { store }
            ).updateProperties()
            await store.flush()

            expect(person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: newUserUuid,
                    properties: { $current_url: 4 },
                    created_at: timestamp,
                    is_identified: false,
                })
            )

            expect(fetchForUpdate).toHaveBeenCalledTimes(1)

            expect((await personInPersonhog(newUserDistinctId))?.properties).toEqual({ $current_url: 123 })
            await waitForPersons({
                uuid: newUserUuid,
                created_at: timestamp,
                is_identified: false,
                properties: { $current_url: 123 },
            })
        })

        it('writes to database when non-filtered properties change', async () => {
            await seed(newUserDistinctId, { properties: { name: 'John' } })

            const store = stores.openStore()
            const fetchForUpdate = jest.spyOn(store, 'fetchForUpdate')
            const [person] = await personPropertyService(
                {
                    event: '$pageview',
                    distinct_id: newUserDistinctId,
                    properties: {
                        $set: { name: 'Jane' },
                    },
                },
                { store }
            ).updateProperties()
            await store.flush()

            expect(person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: newUserUuid,
                    properties: { name: 'Jane' },
                    created_at: timestamp,
                    is_identified: false,
                })
            )

            expect(fetchForUpdate).toHaveBeenCalledTimes(1)

            await waitForPersons({
                uuid: newUserUuid,
                created_at: timestamp,
                is_identified: false,
                properties: { name: 'Jane' },
            })
        })

        it('updates person properties - always update if undefined before', async () => {
            await seed(newUserDistinctId)

            const store = stores.openStore()
            const fetchForUpdate = jest.spyOn(store, 'fetchForUpdate')
            const [person] = await personPropertyService(
                {
                    event: '$pageview',
                    distinct_id: newUserDistinctId,
                    properties: {
                        $set: { $initial_current_url: 4 },
                    },
                },
                { store }
            ).updateProperties()
            await store.flush()

            expect(person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: newUserUuid,
                    properties: { $initial_current_url: 4 },
                    created_at: timestamp,
                    is_identified: false,
                })
            )

            expect(fetchForUpdate).toHaveBeenCalledTimes(1)

            // The key was undefined before, so it is written although its kind is filtered.
            await waitForPersons({
                uuid: newUserUuid,
                created_at: timestamp,
                is_identified: false,
                properties: { $initial_current_url: 4 },
            })
        })

        it('updates person properties - always update for initial properties', async () => {
            await seed(newUserDistinctId, { properties: { $initial_current_url: 123 } })

            const store = stores.openStore()
            const fetchForUpdate = jest.spyOn(store, 'fetchForUpdate')
            const [person] = await personPropertyService(
                {
                    event: '$pageview',
                    distinct_id: newUserDistinctId,
                    properties: {
                        $set: { $initial_current_url: 4 },
                    },
                },
                { store }
            ).updateProperties()
            await store.flush()

            expect(person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: newUserUuid,
                    properties: { $initial_current_url: 4 },
                    created_at: timestamp,
                    is_identified: false,
                })
            )

            expect(fetchForUpdate).toHaveBeenCalledTimes(1)

            await waitForPersons({
                uuid: newUserUuid,
                created_at: timestamp,
                is_identified: false,
                properties: { $initial_current_url: 4 },
            })
        })

        it('updating with cached person data shortcuts to update directly', async () => {
            const personInitial = await seed(newUserDistinctId, { properties: { b: 3, c: 4 } })
            const event = {
                event: '$pageview',
                distinct_id: newUserDistinctId,
                properties: {
                    $set_once: { c: 3, e: 4 },
                    $set: { b: 4 },
                },
            }

            const mergeService = personMergeService(event)
            jest.spyOn(mergeService, 'handleIdentifyOrAlias').mockResolvedValue({
                success: true,
                person: personInitial,
                kafkaAck: Promise.resolve(),
                needsPersonUpdate: true,
            })

            const store = stores.openStore()
            const fetchForUpdate = jest.spyOn(store, 'fetchForUpdate')
            const result = await personProcessor(event, { store, mergeService }).processEvent()
            await store.flush()

            expect(result.type).toBe(PipelineResultType.OK)
            if (isOkResult(result)) {
                expect(result.value).toEqual(
                    expect.objectContaining({
                        id: expect.any(String),
                        uuid: newUserUuid,
                        properties: { b: 4, c: 4, e: 4 },
                        created_at: timestamp,
                        is_identified: false,
                    })
                )
            }

            expect(fetchForUpdate).not.toHaveBeenCalled()

            await waitForPersons({
                uuid: newUserUuid,
                created_at: timestamp,
                is_identified: false,
                properties: { b: 4, c: 4, e: 4 },
            })
        })

        it('does not update person if not needed', async () => {
            await seed(newUserDistinctId, { properties: { b: 3, c: 4 } })
            const versionBefore = (await personInPersonhog(newUserDistinctId))!.version

            const store = stores.openStore()
            const fetchForUpdate = jest.spyOn(store, 'fetchForUpdate')
            const [person] = await personPropertyService(
                {
                    event: '$pageview',
                    distinct_id: newUserDistinctId,
                    properties: {
                        $set_once: { c: 3 },
                        $set: { b: 3 },
                    },
                },
                { store }
            ).updateProperties()
            await store.flush()

            expect(person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: newUserUuid,
                    properties: { b: 3, c: 4 },
                    created_at: timestamp,
                    is_identified: false,
                })
            )

            expect(fetchForUpdate).toHaveBeenCalledTimes(1)

            const after = await personInPersonhog(newUserDistinctId)
            expect(after?.properties).toEqual({ b: 3, c: 4 })
            expect(after?.version).toBe(versionBefore)
            const { uuid, properties, is_identified, created_at } = person
            await waitForPersons({ uuid, properties, is_identified, created_at })
        })

        it('marks user as is_identified', async () => {
            await seed(newUserDistinctId)

            const store = stores.openStore()
            const fetchForUpdate = jest.spyOn(store, 'fetchForUpdate')
            const [person] = await personPropertyService(
                { event: '$pageview', distinct_id: newUserDistinctId, properties: {} },
                { store, updateIsIdentified: true }
            ).updateProperties()
            await store.flush()

            expect(person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: newUserUuid,
                    properties: {},
                    created_at: timestamp,
                    is_identified: true,
                })
            )

            expect(fetchForUpdate).toHaveBeenCalledTimes(1)

            await waitForPersons({ uuid: newUserUuid, created_at: timestamp, is_identified: true, properties: {} })
        })

        it('handles race condition when person provided has been merged', async () => {
            // The person a merge handed back, deleted by another merge since.
            const mergeDeletedPerson: InternalPerson = {
                created_at: timestamp,
                version: 0,
                id: '0',
                team_id: teamId,
                properties: { a: 5, b: 7 },
                is_user_id: 0,
                is_identified: false,
                uuid: uuidFromDistinctId(teamId, 'deleted-user'),
                last_seen_at: null,
            }
            await seed(newUserDistinctId, {
                properties: { a: 6, c: 8 },
                isIdentified: true,
                extraDistinctIds: [oldUserDistinctId],
            })

            const event = {
                event: '$pageview',
                distinct_id: newUserDistinctId,
                properties: { $set: { a: 7, d: 9 } },
            }
            const mergeService = personMergeService(event)
            jest.spyOn(mergeService, 'handleIdentifyOrAlias').mockResolvedValue({
                success: true,
                person: mergeDeletedPerson,
                kafkaAck: Promise.resolve(),
                needsPersonUpdate: true,
            })

            const store = stores.openStore()
            const result = await personProcessor(event, { store, mergeService }).processEvent()
            await store.flush()

            // The returned person is the one the merge handed back: the redirect happens at flush.
            expect(result.type).toBe(PipelineResultType.OK)
            if (isOkResult(result)) {
                expect(result.value).toMatchObject({
                    id: expect.any(String),
                    uuid: mergeDeletedPerson.uuid,
                    properties: { a: 7, b: 7, d: 9 },
                    created_at: timestamp,
                    is_identified: false,
                })
            }

            await waitForPersons({
                uuid: newUserUuid,
                properties: { a: 7, c: 8, d: 9 },
                created_at: timestamp,
                is_identified: true,
            })
        })
    })

    describe('on $identify event', () => {
        it(`no-op when $anon_distinct_id not passed`, async () => {
            const { person } = await handleIdentifyOrAlias({
                event: '$identify',
                distinct_id: newUserDistinctId,
                properties: {
                    $set: { foo: 'bar' },
                },
            })

            expect(person).toEqual(undefined)
            expect(await personInPersonhog(newUserDistinctId)).toBeNull()
            expect(await fetchPostgresPersons(infra.postgres, teamId)).toHaveLength(0)
        })

        it(`creates person with both distinct_ids and marks user as is_identified when $anon_distinct_id passed`, async () => {
            const event_uuid = new UUIDT().toString()
            const { person } = await handleIdentifyOrAlias({
                event: '$identify',
                distinct_id: newUserDistinctId,
                uuid: event_uuid,
                properties: {
                    $set: { foo: 'bar' },
                    $anon_distinct_id: oldUserDistinctId,
                },
            })

            expect(person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: newUserUuid,
                    properties: { foo: 'bar', $creator_event_uuid: event_uuid },
                    created_at: timestamp,
                    is_identified: true,
                })
            )

            await waitForPersons({
                uuid: newUserUuid,
                properties: { foo: 'bar', $creator_event_uuid: event_uuid },
                created_at: timestamp,
                is_identified: true,
            })
            await waitForDistinctIds(newUserUuid, [oldUserDistinctId, newUserDistinctId])
        })

        it(`sets the identified flag when both ids already share an unidentified person`, async () => {
            await seed(newUserDistinctId, { extraDistinctIds: [oldUserDistinctId] })

            const { person, mergeService } = await handleIdentifyOrAlias({
                event: '$identify',
                distinct_id: newUserDistinctId,
                properties: {
                    $anon_distinct_id: oldUserDistinctId,
                },
            })

            expect(person).toMatchObject({
                id: expect.any(String),
                uuid: newUserUuid,
                properties: {},
                created_at: timestamp,
                is_identified: true,
            })
            expect(mergeService.getUpdateIsIdentified()).toBeTruthy()

            await waitForPersons({ uuid: newUserUuid, created_at: timestamp, is_identified: true, properties: {} })
        })

        it(`add distinct id and marks user is_identified when passed $anon_distinct_id person does not exists and distinct_id does`, async () => {
            await seed(newUserDistinctId)

            const { person, mergeService } = await handleIdentifyOrAlias({
                event: '$identify',
                distinct_id: newUserDistinctId,
                properties: {
                    $anon_distinct_id: oldUserDistinctId,
                },
            })

            expect(person).toMatchObject({
                id: expect.any(String),
                uuid: newUserUuid,
                properties: {},
                created_at: timestamp,
                is_identified: true,
            })
            expect(mergeService.getUpdateIsIdentified()).toBeTruthy()

            await waitForPersons({ uuid: newUserUuid, created_at: timestamp, is_identified: true, properties: {} })
            await waitForDistinctIds(newUserUuid, [oldUserDistinctId, newUserDistinctId])
        })

        it(`merges two persons and applies $set properties from multiple $identify events in same batch`, async () => {
            const sharedStore = stores.openStore()
            const process = (event: Partial<PluginEvent>) =>
                personProcessor(event, { store: sharedStore }).processEvent()

            // The anon id's events create its person.
            await process({ event: 'Application Installed', distinct_id: oldUserDistinctId, properties: {} })
            await process({
                event: '$screen',
                distinct_id: oldUserDistinctId,
                properties: { $screen_name: '/welcome' },
            })

            // The main id's person exists before the identify.
            await process({
                event: '$feature_flag_called',
                distinct_id: newUserDistinctId,
                properties: { $feature_flag: 'test-flag', $feature_flag_response: true },
            })

            await process({
                event: '$identify',
                distinct_id: newUserDistinctId,
                properties: {
                    $anon_distinct_id: oldUserDistinctId,
                    $set: {
                        hasAddedInternship: false,
                        hasAddedLanguages: false,
                        isTempUser: true,
                        wasOpenedOnMobileDevice: true,
                    },
                },
            })

            // The same merge again, with different $set properties.
            const identify2Result = await process({
                event: '$identify',
                distinct_id: newUserDistinctId,
                properties: {
                    $anon_distinct_id: oldUserDistinctId,
                    $set: {
                        email: null,
                        firstName: null,
                        onboardingStatus: { completed: false },
                        isTempUser: true,
                    },
                },
            })
            expect(identify2Result.type).toBe(PipelineResultType.OK)

            await process({
                event: 'answer_onboarding_question',
                distinct_id: newUserDistinctId,
                properties: {
                    $set: {
                        selectedAge: null,
                        lastSearchResultCount: 37,
                        selfAttributedReferrer: 'C2',
                        primarySelectedJobGroupType: 'TRAINING',
                    },
                },
            })

            await sharedStore.flush()

            const [person] = await waitForPersons({
                is_identified: true,
                properties: expect.objectContaining({
                    onboardingStatus: { completed: false },
                    isTempUser: true,
                    hasAddedInternship: false,
                    wasOpenedOnMobileDevice: true,
                    selectedAge: null,
                    lastSearchResultCount: 37,
                    selfAttributedReferrer: 'C2',
                    primarySelectedJobGroupType: 'TRAINING',
                }),
            })
            await waitForDistinctIds(person.uuid, [oldUserDistinctId, newUserDistinctId])
        })

        it(`add distinct id and marks user as is_identified when passed $anon_distinct_id person exists and distinct_id does not`, async () => {
            await seed(oldUserDistinctId)

            const { person, mergeService } = await handleIdentifyOrAlias({
                event: '$identify',
                distinct_id: newUserDistinctId,
                properties: {
                    $anon_distinct_id: oldUserDistinctId,
                },
            })

            expect(person).toMatchObject({
                id: expect.any(String),
                uuid: oldUserUuid,
                properties: {},
                created_at: timestamp,
                is_identified: true,
            })
            expect(mergeService.getUpdateIsIdentified()).toBeTruthy()

            await waitForPersons({ uuid: oldUserUuid, created_at: timestamp, is_identified: true, properties: {} })
            await waitForDistinctIds(oldUserUuid, [oldUserDistinctId, newUserDistinctId])
        })

        it.skip(`merge into distinct_id person and marks user as is_identified when both persons have is_identified false`, async () => {
            const feed = await tailPersonFeed()
            await seed(oldUserDistinctId)
            await seed(newUserDistinctId, { createdAt: timestamp2 })

            const { person } = await handleIdentifyOrAlias({
                event: '$identify',
                distinct_id: newUserDistinctId,
                properties: {
                    $anon_distinct_id: oldUserDistinctId,
                },
            })

            expect(person).toMatchObject({
                id: expect.any(String),
                uuid: expect.any(String),
                properties: {},
                created_at: timestamp,
                is_identified: true,
            })

            await waitForPersons({ uuid: newUserUuid, created_at: timestamp, is_identified: true, properties: {} })
            await waitForDistinctIds(newUserUuid, [oldUserDistinctId, newUserDistinctId])

            await waitForMergeOnPersonFeed(feed, {
                survivorUuid: newUserUuid,
                survivorDistinctId: newUserDistinctId,
                properties: {},
                sourceUuid: oldUserUuid,
                movedDistinctId: oldUserDistinctId,
            })
        })

        it(`merge into distinct_id person and marks user as is_identified when distinct_id user is identified and $anon_distinct_id user is not`, async () => {
            const feed = await tailPersonFeed()
            await seed(oldUserDistinctId)
            await seed(newUserDistinctId, { createdAt: timestamp2, isIdentified: true })

            const { person } = await handleIdentifyOrAlias({
                event: '$identify',
                distinct_id: newUserDistinctId,
                properties: {
                    $anon_distinct_id: oldUserDistinctId,
                },
            })

            expect(person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: expect.any(String),
                    properties: {},
                    created_at: timestamp,
                    is_identified: true,
                })
            )

            await waitForPersons({ uuid: newUserUuid, created_at: timestamp, is_identified: true, properties: {} })
            await waitForDistinctIds(newUserUuid, [oldUserDistinctId, newUserDistinctId])

            await waitForMergeOnPersonFeed(feed, {
                survivorUuid: newUserUuid,
                survivorDistinctId: newUserDistinctId,
                properties: {},
                sourceUuid: oldUserUuid,
                movedDistinctId: oldUserDistinctId,
            })
        })

        it(`does not merge people when distinct_id user is not identified and $anon_distinct_id user is`, async () => {
            await seed(oldUserDistinctId, { isIdentified: true })
            await seed(newUserDistinctId, { createdAt: timestamp2 })

            const { person, mergeService } = await handleIdentifyOrAlias({
                event: '$identify',
                distinct_id: newUserDistinctId,
                properties: {
                    $anon_distinct_id: oldUserDistinctId,
                },
            })

            expect(mergeService.getUpdateIsIdentified()).toBeTruthy()
            expect(person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: newUserUuid,
                    properties: {},
                    created_at: timestamp2,
                    is_identified: true,
                })
            )

            await waitForPersons(
                { uuid: oldUserUuid, properties: {}, created_at: timestamp, is_identified: true },
                { uuid: newUserUuid, properties: {}, created_at: timestamp2, is_identified: true }
            )
            await waitForDistinctIds(oldUserUuid, [oldUserDistinctId])
            await waitForDistinctIds(newUserUuid, [newUserDistinctId])
        })

        it(`does not merge people when both users are identified`, async () => {
            await seed(oldUserDistinctId, { isIdentified: true })
            await seed(newUserDistinctId, { createdAt: timestamp2, isIdentified: true })

            const { person } = await handleIdentifyOrAlias({
                event: '$identify',
                distinct_id: newUserDistinctId,
                properties: {
                    $anon_distinct_id: oldUserDistinctId,
                },
            })

            expect(person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: newUserUuid,
                    properties: {},
                    created_at: timestamp2,
                    is_identified: true,
                })
            )

            await waitForPersons(
                { uuid: oldUserUuid, properties: {}, created_at: timestamp, is_identified: true },
                { uuid: newUserUuid, properties: {}, created_at: timestamp2, is_identified: true }
            )
            await waitForDistinctIds(oldUserUuid, [oldUserDistinctId])
            await waitForDistinctIds(newUserUuid, [newUserDistinctId])
        })

        it(`merge into distinct_id person and updates properties with $set/$set_once`, async () => {
            const feed = await tailPersonFeed()
            await seed(oldUserDistinctId, { properties: { a: 1, b: 2 } })
            await seed(newUserDistinctId, { createdAt: timestamp2, properties: { b: 3, c: 4, d: 5 } })

            const { person } = await handleIdentifyOrAlias({
                event: '$identify',
                distinct_id: newUserDistinctId,
                properties: {
                    $set: { d: 6, e: 7 },
                    $set_once: { a: 8, f: 9 },
                    $anon_distinct_id: oldUserDistinctId,
                },
            })

            expect(person).toMatchObject({
                id: expect.any(String),
                uuid: expect.any(String),
                properties: { a: 1, b: 3, c: 4, d: 6, e: 7, f: 9 },
                created_at: timestamp,
                is_identified: true,
            })

            await waitForPersons({
                uuid: newUserUuid,
                properties: { a: 1, b: 3, c: 4, d: 6, e: 7, f: 9 },
                created_at: timestamp,
                is_identified: true,
            })
            await waitForDistinctIds(newUserUuid, [oldUserDistinctId, newUserDistinctId])

            await waitForMergeOnPersonFeed(feed, {
                survivorUuid: newUserUuid,
                survivorDistinctId: newUserDistinctId,
                properties: { a: 1, b: 3, c: 4, d: 6, e: 7, f: 9 },
                sourceUuid: oldUserUuid,
                movedDistinctId: oldUserDistinctId,
            })
        })

        it(`merge leaves the survivor with exactly the merged properties, including the event's $unset`, async () => {
            await seed(oldUserDistinctId, { properties: { a: 1, b: 2 } })
            await seed(newUserDistinctId, {
                createdAt: timestamp2,
                properties: { b: 3, c: 4, d: 5, constructor: 'x', nested: { k: [1, 2] } },
            })

            // The merge carries the event's $set and $set_once; its $unset lands with the update that follows the merge.
            const store = stores.openStore()
            const result = await personProcessor(
                {
                    event: '$identify',
                    distinct_id: newUserDistinctId,
                    properties: { $set: { d: 6 }, $unset: ['c', 'constructor'], $anon_distinct_id: oldUserDistinctId },
                },
                { store }
            ).processEvent()
            expect(result.type).toBe(PipelineResultType.OK)
            await store.flush()

            // The survivor's own key (b) stays; the source's key (a) only fills a gap; a prototype-named key unsets like any other.
            await waitForPersons({
                uuid: newUserUuid,
                properties: { a: 1, b: 3, d: 6, nested: { k: [1, 2] } },
            })
        })

        it.each([
            ["survives the merge's own write", {}],
            ["lands over the merge event's $set of the value the merge read", { $set: { k: 'v1' } }],
        ])(`a source's update flushed from another pod after a merge %s`, async (_case, eventProperties) => {
            await seed(oldUserDistinctId, { properties: { k: 'v1' } })
            await seed(newUserDistinctId, { createdAt: timestamp2, properties: { own: 'x' } })

            // Pod B holds the source's newer value, unflushed.
            const podB = stores.openStore()
            const source = await podB.fetchForUpdate(teamId, oldUserDistinctId, 0)
            await podB.applyEventOps(source!, setOps({ k: 'v2' }), oldUserDistinctId, 0)

            const podA = stores.openStore()
            const mergeService = personMergeService(
                {
                    event: '$identify',
                    distinct_id: newUserDistinctId,
                    properties: { ...eventProperties, $anon_distinct_id: oldUserDistinctId },
                },
                { store: podA }
            )
            mergedPerson(await mergeService.handleIdentifyOrAlias())

            // Pod B's flush finds the source gone and re-targets; pod A's flush comes after.
            await podB.flush()
            await podA.flush()

            // Read from PersonHog first: the Postgres row passes through earlier states on its way here.
            expect((await personInPersonhog(newUserDistinctId))?.properties).toEqual({ own: 'x', k: 'v2' })
            await waitForPersons({ uuid: newUserUuid, properties: { own: 'x', k: 'v2' } })
        })

        it.each([
            ['holds the key', { k: 'target' }, {}],
            ['lacks the key', {}, { k: 'pending' }],
        ])(
            `merge lands a source's key over the survivor's unflushed unset when the row %s`,
            async (_case, row, set) => {
                await seed(oldUserDistinctId, { properties: { k: 'source' } })
                await seed(newUserDistinctId, { createdAt: timestamp2, properties: row })

                const store = stores.openStore()
                const target = await store.fetchForUpdate(teamId, newUserDistinctId, 0)
                await store.applyEventOps(target!, setOps(set), newUserDistinctId, 0)
                await store.applyEventOps(target!, setOps({}, ['k']), newUserDistinctId, 0)

                await handleIdentifyOrAlias(
                    {
                        event: '$identify',
                        distinct_id: newUserDistinctId,
                        properties: { $anon_distinct_id: oldUserDistinctId },
                    },
                    { store }
                )

                expect((await personInPersonhog(newUserDistinctId))?.properties).toEqual({ k: 'source' })
                await waitForPersons({ uuid: newUserUuid, properties: { k: 'source' } })
            }
        )

        it(`merge carries a property this batch set on the source but has not flushed yet`, async () => {
            await seed(oldUserDistinctId, { properties: { a: 1 } })
            await seed(newUserDistinctId, { createdAt: timestamp2, properties: { b: 2 } })

            // A $set on the source, buffered in the store; PersonHog does not have it yet.
            const store = stores.openStore()
            const source = await store.fetchForUpdate(teamId, oldUserDistinctId, 0)
            // `b` collides with the target's key: applied to the source before the merge, the target's value wins.
            await store.applyEventOps(source!, setOps({ pending: 'yes', b: 'from-source' }), oldUserDistinctId, 0)
            expect((await personInPersonhog(oldUserDistinctId))?.properties).toEqual({ a: 1 })

            await handleIdentifyOrAlias(
                {
                    event: '$identify',
                    distinct_id: newUserDistinctId,
                    properties: { $anon_distinct_id: oldUserDistinctId },
                },
                { store }
            )

            expect((await personInPersonhog(newUserDistinctId))?.properties).toEqual({ a: 1, b: 2, pending: 'yes' })
            await waitForPersons({ uuid: newUserUuid, properties: { a: 1, b: 2, pending: 'yes' } })
        })

        it(`a merge chain in one batch carries the oldest birth and properties through the middle person`, async () => {
            const oldest = DateTime.fromISO('2019-01-01T00:00:00.000Z').toUTC()
            await seed('oldest-anon', { createdAt: oldest, properties: { first: 1 } })
            await seed(oldUserDistinctId)
            await seed(newUserDistinctId, { createdAt: timestamp2 })

            // oldest-anon into old-user, then old-user into new-user before anything flushes.
            const store = stores.openStore()
            const first = await personMergeService(
                {
                    event: '$identify',
                    distinct_id: oldUserDistinctId,
                    properties: { $anon_distinct_id: 'oldest-anon' },
                },
                { store }
            ).handleIdentifyOrAlias()
            expect(first.success).toBe(true)
            await handleIdentifyOrAlias(
                {
                    event: '$merge_dangerously',
                    distinct_id: newUserDistinctId,
                    properties: { alias: oldUserDistinctId },
                },
                { store }
            )

            await waitForPersons({ uuid: newUserUuid, created_at: oldest, properties: { first: 1 } })
        })
    })

    describe('on $create_alias events', () => {
        it.each([
            ['$identify', { $anon_distinct_id: oldUserDistinctId }],
            ['$create_alias', { alias: oldUserDistinctId }],
            ['$merge_dangerously', { alias: oldUserDistinctId }],
        ])('calls merge on %s as expected', async (event, properties) => {
            const state = personMergeService({ event, distinct_id: newUserDistinctId, properties })
            const mergeSpy = jest.spyOn(state, 'merge').mockResolvedValue({
                success: true,
                person: undefined,
                kafkaAck: Promise.resolve(),
                needsPersonUpdate: true,
            })

            await state.handleIdentifyOrAlias()

            expect(mergeSpy).toHaveBeenCalledWith(oldUserDistinctId, newUserDistinctId, teamId, timestamp)
        })

        it.each([
            ['attaches a new id', []],
            ['names an id the person already has', ['alias-1']],
        ])('an alias that %s keeps the properties on its event and on the next capture', async (_case, existingIds) => {
            await seed(newUserDistinctId, {
                extraDistinctIds: existingIds,
                properties: { email: 'a@example.com' },
                isIdentified: true,
            })
            const store = stores.openStore()
            const process = async (event: string, properties: Properties): Promise<Properties> => {
                const result = await personProcessor(
                    { event, distinct_id: newUserDistinctId, properties },
                    { store }
                ).processEvent()
                if (!isOkResult(result)) {
                    throw new Error(`expected ${event} to be processed`)
                }
                return result.value.properties
            }

            expect(await process('$create_alias', { alias: 'alias-1' })).toMatchObject({ email: 'a@example.com' })
            expect(await process('custom event', {})).toMatchObject({ email: 'a@example.com' })
        })
    })

    describe('on $merge_dangerously events', () => {
        it(`merge_dangerously can merge people when alias id user is identified`, async () => {
            const feed = await tailPersonFeed()
            await seed(oldUserDistinctId, { isIdentified: true })
            await seed(newUserDistinctId, { createdAt: timestamp2, isIdentified: true })

            const { person } = await handleIdentifyOrAlias({
                event: '$merge_dangerously',
                distinct_id: newUserDistinctId,
                properties: {
                    alias: oldUserDistinctId,
                },
            })

            expect(person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: expect.any(String),
                    properties: {},
                    created_at: timestamp,
                    is_identified: true,
                })
            )

            await waitForPersons({ uuid: newUserUuid, created_at: timestamp, is_identified: true, properties: {} })
            await waitForDistinctIds(newUserUuid, [oldUserDistinctId, newUserDistinctId])

            await waitForMergeOnPersonFeed(feed, {
                survivorUuid: newUserUuid,
                survivorDistinctId: newUserDistinctId,
                properties: {},
                sourceUuid: oldUserUuid,
                movedDistinctId: oldUserDistinctId,
            })
        })
    })

    describe('illegal aliasing', () => {
        const illegalIds = [
            '',
            '   ',
            'null',
            'undefined',
            '"undefined"',
            '[object Object]',
            '"[object Object]"',
            '$posthog_cookieless',
        ]

        async function expectMergeStopped(event: Partial<PluginEvent>): Promise<void> {
            const store = stores.openStore()
            const mergePersons = jest.spyOn(store, 'mergePersons')

            const { person } = await handleIdentifyOrAlias(event, { store })

            expect(person).toEqual(undefined)
            expect(mergePersons).not.toHaveBeenCalled()
            expect(await fetchPostgresPersons(infra.postgres, teamId)).toHaveLength(0)
        }

        it.each(illegalIds)('stops $identify if current distinct_id is illegal: `%s`', async (illegalId: string) => {
            await expectMergeStopped({
                event: '$identify',
                distinct_id: illegalId,
                properties: {
                    $anon_distinct_id: 'anonymous_id',
                },
            })
        })

        it.each(illegalIds)('stops $identify if $anon_distinct_id is illegal: `%s`', async (illegalId: string) => {
            await expectMergeStopped({
                event: '$identify',
                distinct_id: 'some_distinct_id',
                properties: {
                    $anon_distinct_id: illegalId,
                },
            })
        })

        it('stops $create_alias if current distinct_id is illegal', async () => {
            await expectMergeStopped({
                event: '$create_alias',
                distinct_id: 'false',
                properties: {
                    alias: 'some_distinct_id',
                },
            })
        })

        it('stops $create_alias if alias is illegal', async () => {
            await expectMergeStopped({
                event: '$create_alias',
                distinct_id: 'some_distinct_id',
                properties: {
                    alias: 'null',
                },
            })
        })
    })

    describe('foreign key updates in other tables', () => {
        interface HashKeyOverride {
            feature_flag_key: string
            person_id: string
            hash_key: string
        }

        /** Seeds the anonymous and the identified person, answering their Postgres row ids for the override rows. */
        async function seedOverridePersons(): Promise<{ anonPersonId: string; identifiedPersonId: string }> {
            const anonPerson = await seed('anonymous_id', { createdAt: timestamp.minus({ hours: 1 }) })
            const identifiedPerson = await seed('new_distinct_id')
            const persons = await waitForPersons({ uuid: anonPerson.uuid }, { uuid: identifiedPerson.uuid })
            return {
                anonPersonId: persons.find((p) => p.uuid === anonPerson.uuid)!.id,
                identifiedPersonId: persons.find((p) => p.uuid === identifiedPerson.uuid)!.id,
            }
        }

        const insertOverride = (personId: string, featureFlagKey: string, hashKey: string): Promise<void> =>
            insertRow(infra.postgres, 'posthog_featureflaghashkeyoverride', {
                team_id: teamId,
                person_id: personId,
                feature_flag_key: featureFlagKey,
                hash_key: hashKey,
            })

        /** Merges the anonymous person into the identified one and answers the survivor's override rows. */
        async function mergeAndFetchOverrides(): Promise<{ survivorId: string; overrides: HashKeyOverride[] }> {
            await handleIdentifyOrAlias({
                event: '$identify',
                distinct_id: 'new_distinct_id',
                properties: {
                    $anon_distinct_id: 'anonymous_id',
                },
            })

            const [person] = await waitForPersons({
                uuid: uuidFromDistinctId(teamId, 'new_distinct_id'),
                is_identified: true,
            })
            await waitForDistinctIds(person.uuid, ['anonymous_id', 'new_distinct_id'])

            const result = await infra.postgres.query<HashKeyOverride>(
                PostgresUse.PERSONS_WRITE,
                `SELECT "feature_flag_key", "person_id", "hash_key" FROM "posthog_featureflaghashkeyoverride" WHERE "team_id" = $1`,
                [teamId],
                'testQueryHashKeyOverride'
            )
            return { survivorId: person.id, overrides: result.rows }
        }

        it('handles feature flag hash key overrides with no conflicts', async () => {
            const { anonPersonId, identifiedPersonId } = await seedOverridePersons()
            await insertOverride(anonPersonId, 'beta-feature', 'example_id')
            await insertOverride(identifiedPersonId, 'multivariate-flag', 'example_id')

            const { survivorId, overrides } = await mergeAndFetchOverrides()

            expect(overrides).toEqual(
                expect.arrayContaining([
                    { feature_flag_key: 'beta-feature', person_id: survivorId, hash_key: 'example_id' },
                    { feature_flag_key: 'multivariate-flag', person_id: survivorId, hash_key: 'example_id' },
                ])
            )
        })

        it('handles feature flag hash key overrides with some conflicts handled gracefully', async () => {
            const { anonPersonId, identifiedPersonId } = await seedOverridePersons()
            // Both persons hold an override for one flag, which clashes when they merge.
            await insertOverride(anonPersonId, 'beta-feature', 'anon_id')
            await insertOverride(identifiedPersonId, 'beta-feature', 'identified_id')
            await insertOverride(anonPersonId, 'multivariate-flag', 'other_different_id')

            const { survivorId, overrides } = await mergeAndFetchOverrides()

            expect(overrides).toEqual(
                expect.arrayContaining([
                    expect.objectContaining({
                        feature_flag_key: 'beta-feature',
                        person_id: survivorId,
                        hash_key: expect.any(String),
                    }),
                    { feature_flag_key: 'multivariate-flag', person_id: survivorId, hash_key: 'other_different_id' },
                ])
            )
        })

        it('handles feature flag hash key overrides with no old overrides but existing new person overrides', async () => {
            const { identifiedPersonId } = await seedOverridePersons()
            await insertOverride(identifiedPersonId, 'beta-feature', 'example_id')
            await insertOverride(identifiedPersonId, 'multivariate-flag', 'different_id')

            const { survivorId, overrides } = await mergeAndFetchOverrides()

            expect(overrides).toEqual(
                expect.arrayContaining([
                    { feature_flag_key: 'beta-feature', person_id: survivorId, hash_key: 'example_id' },
                    { feature_flag_key: 'multivariate-flag', person_id: survivorId, hash_key: 'different_id' },
                ])
            )
        })
    })

    describe('on persons merges', () => {
        /** Answers the ingestion warnings produced after this call. */
        function recordWarnings(): () => Array<{ type: string }> {
            const records = kafkaRecordsOn(KAFKA_INGESTION_WARNINGS)
            return () => records().map((value) => parseJSON(value.toString()))
        }

        it(`no-op if persons already merged`, async () => {
            await seed(firstUserDistinctId, { isIdentified: true, extraDistinctIds: [secondUserDistinctId] })

            const { result } = await merge(secondUserDistinctId, firstUserDistinctId)

            expect(mergedPerson(result)).toMatchObject({
                id: expect.any(String),
                uuid: firstUserUuid,
                properties: {},
                created_at: timestamp,
                is_identified: true,
            })
            await waitForPersons({ uuid: firstUserUuid })
            await waitForDistinctIds(firstUserUuid, [firstUserDistinctId, secondUserDistinctId])
            expect((await personInPersonhog(firstUserDistinctId))?.uuid).toBe(firstUserUuid)
            expect((await personInPersonhog(secondUserDistinctId))?.uuid).toBe(firstUserUuid)
        })

        it(`postgres and clickhouse get updated`, async () => {
            const feed = await tailPersonFeed()
            await seed(firstUserDistinctId)
            await seed(secondUserDistinctId)

            const { result } = await merge(secondUserDistinctId, firstUserDistinctId)

            expect(mergedPerson(result)).toMatchObject({
                id: expect.any(String),
                uuid: firstUserUuid,
                properties: {},
                created_at: timestamp,
                is_identified: true,
            })

            await waitForPersons({ uuid: firstUserUuid, created_at: timestamp, is_identified: true, properties: {} })
            await waitForDistinctIds(firstUserUuid, [firstUserDistinctId, secondUserDistinctId])

            await waitForMergeOnPersonFeed(feed, {
                survivorUuid: firstUserUuid,
                survivorDistinctId: firstUserDistinctId,
                properties: {},
                sourceUuid: secondUserUuid,
                movedDistinctId: secondUserDistinctId,
            })
        })

        describe('person_merge_events', () => {
            let mergeEvents: KafkaTopicTail

            beforeEach(async () => {
                mergeEvents = await tailTopic(KAFKA_PERSON_MERGE_EVENTS)
            })

            /**
             * Merges a fresh pair and waits for its merge event, which the stack's single publisher sends after
             * everything queued before it. Answers the team's other merge events.
             */
            async function mergeEventsBeforeSentinel(): Promise<Array<{ key: string; payload: Record<string, any> }>> {
                await seed('sentinel-target')
                await seed('sentinel-source')
                const { result } = await merge('sentinel-source', 'sentinel-target')
                expect(result.success).toBe(true)

                const sentinelKey = `${teamId}:${uuidFromDistinctId(teamId, 'sentinel-source')}`
                return await waitForExpect(async () => {
                    const keyed = (await mergeEvents.read())
                        .map((message) => ({
                            key: message.key?.toString() ?? '',
                            payload: parseJSON(message.value!.toString()),
                        }))
                        .filter(({ key }) => key.startsWith(`${teamId}:`))
                    expect(keyed.map(({ key }) => key)).toContain(sentinelKey)
                    return keyed.filter(({ key }) => key !== sentinelKey)
                }, 30_000)
            }

            it(`emits exactly one person_merge_events message with correct key and payload`, async () => {
                await seed(firstUserDistinctId)
                await seed(secondUserDistinctId)

                const { result } = await merge(secondUserDistinctId, firstUserDistinctId)
                expect(result.success).toBe(true)

                const messages = await mergeEventsBeforeSentinel()
                expect(messages).toHaveLength(1)
                // The merged-away person keys the message; the survivor is the new person.
                expect(messages[0].key).toBe(`${teamId}:${secondUserUuid}`)
                expect(messages[0].payload).toMatchObject({
                    team_id: teamId,
                    old_person_uuid: secondUserUuid,
                    new_person_uuid: firstUserUuid,
                    schema_version: 1,
                })
                expect(typeof messages[0].payload.merged_at_ms).toBe('number')
            })

            it(`does not emit a person_merge_events message when the persons are already merged`, async () => {
                await seed(firstUserDistinctId, { isIdentified: true, extraDistinctIds: [secondUserDistinctId] })

                const { result } = await merge(secondUserDistinctId, firstUserDistinctId)
                expect(result.success).toBe(true)

                expect(await mergeEventsBeforeSentinel()).toHaveLength(0)
            })

            it(`does not emit a person_merge_events message when the merge is not allowed (already identified)`, async () => {
                await seed(oldUserDistinctId, { isIdentified: true })
                await seed(newUserDistinctId, { createdAt: timestamp2, isIdentified: true })

                await handleIdentifyOrAlias({
                    event: '$identify',
                    distinct_id: newUserDistinctId,
                    properties: { $anon_distinct_id: oldUserDistinctId },
                })

                expect(await mergeEventsBeforeSentinel()).toHaveLength(0)
                // Both persons survive beside the sentinel merge's survivor.
                await waitForPersons(
                    { uuid: oldUserUuid },
                    { uuid: newUserUuid },
                    { uuid: uuidFromDistinctId(teamId, 'sentinel-target') }
                )
            })
        })

        it(`hitting the move limit drops the event: no merge, no IDs moved, goes to DLQ`, async () => {
            await seed(firstUserDistinctId)
            await seed(secondUserDistinctId, { extraDistinctIds: ['second-2', 'second-3'] })

            const { result } = await merge(secondUserDistinctId, firstUserDistinctId, {
                mergeMode: { type: 'LIMIT', limit: 2 },
            })

            expect(result.success).toBe(false)
            if (result.success) {
                throw new Error('Expected merge to fail due to limit exceeded')
            }
            expect(result.error.message).toContain('person_merge_move_limit_hit')

            await waitForPersons({ uuid: firstUserUuid }, { uuid: secondUserUuid })
            await waitForDistinctIds(firstUserUuid, [firstUserDistinctId])
            await waitForDistinctIds(secondUserUuid, [secondUserDistinctId, 'second-2', 'second-3'])
        })

        it(`exact limit hit: delete source and do not emit warning`, async () => {
            await seed(firstUserDistinctId)
            await seed(secondUserDistinctId, { extraDistinctIds: ['second-2'] })
            const warnings = recordWarnings()

            const { result } = await merge(secondUserDistinctId, firstUserDistinctId, {
                mergeMode: { type: 'LIMIT', limit: 2 },
            })
            expect(result.success).toBe(true)

            await waitForPersons({ uuid: firstUserUuid })
            await waitForDistinctIds(firstUserUuid, [firstUserDistinctId, secondUserDistinctId, 'second-2'])

            expect(warnings()).toEqual([])
        })

        it(`retries merges up to retry limit if the merge call fails`, async () => {
            await seed(firstUserDistinctId)
            await seed(secondUserDistinctId)

            const store = stores.openStore()
            const error = new PersonMergeCallFailedError('testing', new Error('test'))
            const mergePersons = jest.spyOn(store, 'mergePersons').mockRejectedValue(error)

            await expect(
                personMergeService({}, { store }).merge(secondUserDistinctId, firstUserDistinctId, teamId, timestamp)
            ).rejects.toThrow(error)

            expect(mergePersons).toHaveBeenCalledTimes(3)
            await waitForPersons(
                { uuid: firstUserUuid, properties: {}, created_at: timestamp, is_identified: false },
                { uuid: secondUserUuid, properties: {}, created_at: timestamp, is_identified: false }
            )
        })

        it(`handleIdentifyOrAlias does not throw on merge failure`, async () => {
            await seed(firstUserDistinctId)
            await seed(secondUserDistinctId)

            const store = stores.openStore()
            const mergePersons = jest
                .spyOn(store, 'mergePersons')
                .mockRejectedValue(new PersonMergeCallFailedError('testing', new Error('test')))

            const { person } = await handleIdentifyOrAlias(
                {
                    event: '$merge_dangerously',
                    distinct_id: firstUserDistinctId,
                    properties: { alias: secondUserDistinctId },
                },
                { store }
            )

            expect(person).toBeUndefined()
            expect(mergePersons).toHaveBeenCalledTimes(3)
            await waitForPersons(
                { uuid: firstUserUuid, properties: {}, created_at: timestamp, is_identified: false },
                { uuid: secondUserUuid, properties: {}, created_at: timestamp, is_identified: false }
            )
        })

        it('merge held off by a live lifecycle claim drops with a warning', async () => {
            await seed(firstUserDistinctId)
            await seed(secondUserDistinctId)
            const persons = await waitForPersons({ uuid: firstUserUuid }, { uuid: secondUserUuid })
            const target = persons.find((p) => p.uuid === firstUserUuid)!

            // Another lifecycle operation, such as a delete, holds the target through every merge retry.
            const holderOpId = new UUIDT().toString()
            await infra.postgres.query(
                PostgresUse.PERSONS_WRITE,
                `INSERT INTO lifecycle_op (op_id, op_type, team_id, step, request, completed_at)
                 VALUES ($1, 'merge', $2, 'completed', '{}'::jsonb, now())`,
                [holderOpId, teamId],
                'testClaimLifecycleOp'
            )
            await infra.postgres.query(
                PostgresUse.PERSONS_WRITE,
                `INSERT INTO lifecycle_op_person (op_id, team_id, person_id, person_uuid, role, status, mark_active)
                 VALUES ($1, $2, $3, $4, 'source', 'marked', true)`,
                [holderOpId, teamId, target.id, target.uuid],
                'testClaimLifecycleMark'
            )
            const warnings = recordWarnings()

            try {
                const { person } = await handleIdentifyOrAlias({
                    event: '$merge_dangerously',
                    distinct_id: firstUserDistinctId,
                    properties: { alias: secondUserDistinctId },
                })

                // The merge is dropped, not failed: success with no person, plus the warning.
                expect(person).toBeUndefined()
                expect(warnings().filter((warning) => warning.type === 'merge_race_condition')).toHaveLength(1)
            } finally {
                await infra.postgres.query(
                    PostgresUse.PERSONS_WRITE,
                    'DELETE FROM lifecycle_op WHERE op_id = $1 AND team_id = $2',
                    [holderOpId, teamId],
                    'testReleaseLifecycleOp'
                )
            }
        })

        it('merge stamps the same death version on the source row and its death message', async () => {
            const feed = await tailPersonFeed()
            await seed(firstUserDistinctId)
            await seed(secondUserDistinctId, { properties: { plan: 'pro' } })

            const { result } = await merge(secondUserDistinctId, firstUserDistinctId)
            expect(result.success).toBe(true)

            // The source row survives as a tombstone with scrubbed properties, hidden from filtered reads.
            await waitForPersons({ uuid: firstUserUuid })
            const tombstone = await waitForExpect(async () => {
                const { rows } = await infra.postgres.query<{
                    is_deleted: boolean
                    version: string
                    properties: Properties
                }>(
                    PostgresUse.PERSONS_WRITE,
                    'SELECT is_deleted, version, properties FROM posthog_person WHERE team_id = $1 AND uuid = $2',
                    [teamId, secondUserUuid],
                    'fetchTombstonedSource'
                )
                expect(rows).toEqual([{ is_deleted: true, version: expect.any(String), properties: {} }])
                return rows[0]
            })

            // The death document outranks every earlier version of the source and carries the row's death version.
            await waitForExpect(async () => {
                const source = (await latestPersons(feed)).find((p) => p.id === secondUserUuid)
                expect(source).toMatchObject({ is_deleted: 1, properties: '{}', version: Number(tombstone.version) })
            }, 30_000)
        })

        describe('Merge Mode Testing', () => {
            const sourceDistinctIds = (extra: number): string[] =>
                Array.from({ length: extra }, (_, i) => `second-${i + 2}`)

            async function mergeSourceWithExtraIds(extra: number, mergeMode: MergeMode): Promise<PersonMergeResult> {
                await seed(firstUserDistinctId)
                await seed(secondUserDistinctId, { extraDistinctIds: sourceDistinctIds(extra) })
                const { result } = await merge(secondUserDistinctId, firstUserDistinctId, { mergeMode })
                return result
            }

            async function expectAllIdsMoved(extra: number, mergeMode: MergeMode): Promise<void> {
                const result = await mergeSourceWithExtraIds(extra, mergeMode)

                expect(result.success).toBe(true)
                await waitForPersons({ uuid: firstUserUuid })
                await waitForDistinctIds(firstUserUuid, [
                    firstUserDistinctId,
                    secondUserDistinctId,
                    ...sourceDistinctIds(extra),
                ])
            }

            async function expectLimitExceeded(extra: number, mergeMode: MergeMode): Promise<void> {
                const result = await mergeSourceWithExtraIds(extra, mergeMode)

                expect(result.success).toBe(false)
                if (result.success) {
                    throw new Error('Expected merge to fail due to limit exceeded')
                }
                expect(result.error.message).toContain('person_merge_move_limit_hit')

                await waitForPersons({ uuid: firstUserUuid }, { uuid: secondUserUuid })
                await waitForDistinctIds(secondUserUuid, [secondUserDistinctId, ...sourceDistinctIds(extra)])
            }

            describe('LIMIT mode', () => {
                it('successfully merges when distinct ID count is within limit', async () => {
                    await expectAllIdsMoved(2, { type: 'LIMIT', limit: 5 })
                })

                it('fails with PersonMergeLimitExceededError when distinct ID count exceeds limit', async () => {
                    await expectLimitExceeded(4, { type: 'LIMIT', limit: 3 })
                })

                it('successfully merges when distinct ID count exactly equals limit', async () => {
                    await expectAllIdsMoved(2, { type: 'LIMIT', limit: 3 })
                })
            })

            describe('SYNC mode', () => {
                it('moves every distinct ID of a source that holds several', async () => {
                    await expectAllIdsMoved(9, { type: 'SYNC', batchSize: undefined })
                })
            })

            describe('ASYNC mode', () => {
                it('successfully merges when distinct ID count is within limit', async () => {
                    await expectAllIdsMoved(1, { type: 'ASYNC', limit: 5 })
                })

                it('fails with PersonMergeLimitExceededError when distinct ID count exceeds limit', async () => {
                    await expectLimitExceeded(4, { type: 'ASYNC', limit: 3 })
                })

                it('successfully merges when distinct ID count exactly equals limit', async () => {
                    await expectAllIdsMoved(2, { type: 'ASYNC', limit: 3 })
                })
            })

            describe('PersonEventProcessor integration with merge modes', () => {
                const identifyEvent: Partial<PluginEvent> = {
                    event: '$identify',
                    distinct_id: firstUserDistinctId,
                    properties: {
                        $anon_distinct_id: secondUserDistinctId,
                    },
                }

                function processorWithMergeResult(
                    mergeMode: MergeMode,
                    event: Partial<PluginEvent>,
                    mergeResult: PersonMergeResult
                ): PersonEventProcessor {
                    const mergeService = personMergeService(event, { mergeMode })
                    jest.spyOn(mergeService, 'handleIdentifyOrAlias').mockResolvedValue(mergeResult)
                    return personProcessor(event, { mergeMode, mergeService })
                }

                const limitExceeded = (): PersonMergeResult => ({
                    success: false,
                    error: new PersonMergeLimitExceededError('person_merge_move_limit_hit'),
                })

                it('SYNC mode routes the event to the DLQ when the saga-side limit is exceeded', async () => {
                    const processor = processorWithMergeResult(
                        { type: 'SYNC', batchSize: undefined },
                        identifyEvent,
                        limitExceeded()
                    )

                    // The saga's move limit can refuse a SYNC merge; the event keeps its payload on the DLQ for replay.
                    const result = await processor.processEvent()
                    expect(result.type).toBe(PipelineResultType.DLQ)
                    expect(result.warnings).toEqual([
                        expect.objectContaining({
                            type: 'merge_move_limit_exceeded',
                            details: expect.objectContaining({ eventUuid: expect.any(String) }),
                        }),
                    ])
                })

                it('LIMIT mode returns DLQ result when limit exceeded', async () => {
                    const processor = processorWithMergeResult(
                        { type: 'LIMIT', limit: 2 },
                        identifyEvent,
                        limitExceeded()
                    )

                    const result = await processor.processEvent()

                    expect(result.type).toBe(PipelineResultType.DLQ)
                    if (isDlqResult(result)) {
                        expect(result.reason).toBe('Merge limit exceeded')
                        expect((result.error as Error).message).toContain('person_merge_move_limit_hit')
                    }
                })

                it('ASYNC mode returns redirect result when limit exceeded', async () => {
                    const processor = processorWithMergeResult(
                        { type: 'ASYNC', limit: 2 },
                        identifyEvent,
                        limitExceeded()
                    )

                    const result = await processor.processEvent()

                    expect(result.type).toBe(PipelineResultType.REDIRECT)
                    if (isRedirectResult(result)) {
                        expect(result.reason).toBe('Event redirected to async merge topic')
                        expect(result.output).toBe(ASYNC_OUTPUT)
                    }
                })

                it('all modes continue normally when merge succeeds', async () => {
                    const modes: MergeMode[] = [
                        { type: 'SYNC', batchSize: undefined },
                        { type: 'LIMIT', limit: 10 },
                        { type: 'ASYNC', limit: 10 },
                    ]

                    for (const mode of modes) {
                        const distinctId = `test-${mode.type.toLowerCase()}`
                        const person = await seed(distinctId, { isIdentified: true })
                        const processor = processorWithMergeResult(
                            mode,
                            {
                                event: '$identify',
                                distinct_id: distinctId,
                                properties: {
                                    $anon_distinct_id: `anon-${mode.type.toLowerCase()}`,
                                },
                            },
                            { success: true, person, kafkaAck: Promise.resolve(), needsPersonUpdate: true }
                        )

                        const result = await processor.processEvent()

                        expect(result.type).toBe(PipelineResultType.OK)
                        if (isOkResult(result)) {
                            expect(result.value).toEqual(person)
                        }
                    }
                })
            })
        })
    })
})
