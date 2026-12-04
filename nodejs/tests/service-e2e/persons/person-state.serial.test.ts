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
import { INGESTION_WARNINGS_OUTPUT, IngestionWarningsOutput } from '~/common/outputs'
import { IngestionOutputs } from '~/common/outputs/ingestion-outputs'
import { SingleIngestionOutput } from '~/common/outputs/single-ingestion-output'
import { PersonHogPersonWriteRepository } from '~/common/personhog/personhog-person-write-repository'
import { PersonIdentity } from '~/common/personhog/persons'
import { fetchDistinctIdValues } from '~/common/persons/repositories/test-helpers'
import { PostgresUse } from '~/common/utils/db/postgres'
import { parseJSON } from '~/common/utils/json-parse'
import { UUIDT } from '~/common/utils/utils'
import { personIntent } from '~/ingestion/common/persons/person-intent'
import { PersonMergeService } from '~/ingestion/common/persons/person-merge-service'
import {
    PersonMergeCallFailedError,
    PersonMergeLimitExceededError,
    PersonMergeResult,
} from '~/ingestion/common/persons/person-merge-types'
import { PersonSession } from '~/ingestion/common/persons/person-session'
import { EventOps, extractEventOps } from '~/ingestion/common/persons/person-update'
import { uuidFromDistinctId } from '~/ingestion/common/persons/person-uuid'
import { EventPipelineRunnerOptions } from '~/ingestion/common/steps/event-processing/event-pipeline-options'
import { createProcessPersonsStep } from '~/ingestion/common/steps/event-processing/process-persons-step'
import { PipelineResult, PipelineResultType, isOkResult, ok } from '~/ingestion/framework/results'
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
    store?: PersonSession
    team?: Team
}

const STEP_OPTIONS: EventPipelineRunnerOptions = {
    SKIP_UPDATE_EVENT_AND_PROPERTIES_STEP: false,
    PERSON_MERGE_FOLD_ENABLED: false,
    PERSON_MERGE_FOLD_TEAM_ALLOWLIST: '',
    PERSONHOG_IDENTITY_EMITS_MERGE_WARNINGS: false,
    PERSON_MERGE_RESEND_WAIT_MS: 0,
    PERSON_PROPERTIES_UPDATE_ALL: false,
    FLAG_CALLED_PERSONLESS_DEFAULT_TEAMS: '',
    FLAG_CALLED_PERSONLESS_EXCLUDED_TEAMS: '',
    EXPERIMENT_EXPOSURE_DUPLICATION_TEAMS: '',
}

describe('PersonState.processEvent()', () => {
    let stack: PersonhogTestStack
    let stores: PersonhogTestStores
    let infra: IngestionTestInfra
    let outputs: IngestionOutputs<IngestionWarningsOutput>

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
        outputs = new IngestionOutputs({
            [INGESTION_WARNINGS_OUTPUT]: new SingleIngestionOutput(
                INGESTION_WARNINGS_OUTPUT,
                KAFKA_INGESTION_WARNINGS,
                mockProducer,
                'test'
            ),
        })
    })

    afterEach(async () => {
        jest.restoreAllMocks()
        await Promise.allSettled(tails.splice(0).map((tail) => tail.close()))
        stores?.close()
        await infra?.close()
    })

    function fullEvent(event: Partial<PluginEvent>, team: Team): PluginEvent {
        // The event uuid derives the merge op id, so every event carries one.
        return { team_id: team.id, properties: {}, uuid: new UUIDT().toString(), ...event } as PluginEvent
    }

    async function processEvent(
        event: Partial<PluginEvent>,
        options: ContextOptions = {}
    ): Promise<PipelineResult<InternalPerson>> {
        const team = options.team ?? mainTeam
        const store = options.store ?? stores.openStore()
        const result = await createProcessPersonsStep(
            STEP_OPTIONS,
            outputs
        )({
            normalizedEvent: fullEvent(event, team),
            team,
            timestamp,
            personsStoreForBatch: store.forBatch(0),
            mergeFold: { type: 'immediate' },
        })
        return isOkResult(result) ? ok(result.value.person as InternalPerson, result.sideEffects) : result
    }

    const personProcessor = (event: Partial<PluginEvent>, options: ContextOptions = {}) => ({
        processEvent: () => processEvent(event, options),
    })

    async function applyEvent(event: Partial<PluginEvent>, options: ContextOptions = {}): Promise<InternalPerson> {
        const result = await processEvent(event, options)
        if (!isOkResult(result)) {
            throw new Error(`expected the event to be processed, got ${result.type}`)
        }
        return result.value
    }

    const personPropertyService = (event: Partial<PluginEvent>, options: ContextOptions = {}) => ({
        updateProperties: () => applyEvent(event, options),
        handleUpdate: () => applyEvent(event, options),
    })

    /** The next identity resolve answers no person, as it does when another writer creates the person right after it. */
    function missNextResolve(): void {
        const real = PersonHogPersonWriteRepository.prototype.resolvePersonsByDistinctIds
        jest.spyOn(PersonHogPersonWriteRepository.prototype, 'resolvePersonsByDistinctIds').mockImplementationOnce(
            async function (this: PersonHogPersonWriteRepository, keys, callerTag) {
                const answers = await real.call(this, keys, callerTag)
                return answers.map((answer) => ({ ...answer, person: null }))
            }
        )
    }

    function personMergeService(event: Partial<PluginEvent>, options: ContextOptions = {}): PersonMergeService {
        const team = options.team ?? mainTeam
        const store = options.store ?? stores.openStore()
        const full = fullEvent(event, team)
        return new PersonMergeService({
            event: full,
            team,
            distinctId: String(full.distinct_id),
            timestamp,
            outputs,
            batch: store.forBatch(0),
            ops: extractEventOps(full),
            identityEmitsMergeWarnings: false,
            mergeResendWaitMs: 0,
        })
    }

    async function identify(
        event: Partial<PluginEvent>,
        options: ContextOptions = {}
    ): Promise<{ result: PersonMergeResult | null; identified: boolean }> {
        const team = options.team ?? mainTeam
        const intent = personIntent(fullEvent(event, team), timestamp, {
            updateAllProperties: false,
            lastSeenEnabled: false,
        })
        if (intent.kind !== 'merge') {
            return { result: null, identified: false }
        }
        const result = await personMergeService(event, options).merge(intent.sourceDistinctId)
        return { result, identified: true }
    }

    const seed = (
        distinctId: string,
        options: Omit<SeedPersonOptions, 'teamId' | 'distinctId'> = {}
    ): Promise<InternalPerson> => stores.seedPerson({ teamId, distinctId, createdAt: timestamp, ...options })

    function mergedPerson(result: PersonMergeResult | null): PersonIdentity | undefined {
        if (result === null) {
            return undefined
        }
        if (!result.success) {
            throw new Error(`Expected a successful merge result, got ${result.error}`)
        }
        return result.person
    }

    async function handleIdentifyOrAlias(
        event: Partial<PluginEvent>,
        options: ContextOptions = {}
    ): Promise<{ person: InternalPerson | undefined; identified: boolean }> {
        const store = options.store ?? stores.openStore()
        const { result, identified } = await identify(event, { ...options, store })
        const person = mergedPerson(result) as InternalPerson | undefined
        await store.flush()
        return { person, identified }
    }

    async function merge(
        sourceDistinctId: string,
        targetDistinctId: string,
        options: ContextOptions = {}
    ): Promise<{ result: PersonMergeResult; mergeService: PersonMergeService }> {
        const store = options.store ?? stores.openStore()
        const mergeService = personMergeService(
            { event: '$identify', distinct_id: targetDistinctId },
            { ...options, store }
        )
        const result = await mergeService.merge(sourceDistinctId)
        await store.flush()
        return { result, mergeService }
    }

    const applyOps = (store: PersonSession, distinctId: string, eventOps: EventOps): Promise<InternalPerson> =>
        store.forBatch(0).apply(teamId, distinctId, eventOps, {
            properties: {},
            createdAtMs: timestamp.toMillis(),
            isIdentified: false,
        })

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
        stores.readPerson(teamId, distinctId)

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
            const personPrimaryTeam = await personPropertyService(event).updateProperties()

            const otherTeamId = await createTeam(infra.postgres, organizationId)
            const otherTeam = (await getTeam(infra.postgres, otherTeamId))!
            const personOtherTeam = await personPropertyService(event, { team: otherTeam }).updateProperties()

            expect(personPrimaryTeam.uuid).toEqual(uuidFromDistinctId(teamId, newUserDistinctId))
            expect(personOtherTeam.uuid).toEqual(uuidFromDistinctId(otherTeamId, newUserDistinctId))
            expect(personPrimaryTeam.uuid).not.toEqual(personOtherTeam.uuid)
        })

        it('creates person if they are new', async () => {
            const event_uuid = new UUIDT().toString()
            const store = stores.openStore()
            const person = await personPropertyService(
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

            const { uuid, properties, is_identified, created_at } = person
            await waitForPersons({ uuid, properties, is_identified, created_at })
            await waitForDistinctIds(newUserUuid, [newUserDistinctId])
        })

        it('handles person being created in a race condition', async () => {
            await seed(newUserDistinctId)

            const store = stores.openStore()
            missNextResolve()

            const person = await personPropertyService(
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
            missNextResolve()

            const person = await personPropertyService(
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
            const person = await personPropertyService(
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

            const { uuid, properties, is_identified, created_at } = person
            await waitForPersons({ uuid, properties, is_identified, created_at })
            await waitForDistinctIds(newUserUuid, [newUserDistinctId])
        })
    })

    describe('on person update', () => {
        it('updates person properties', async () => {
            await seed(newUserDistinctId, { properties: { b: 3, c: 4, toString: {} } })

            const store = stores.openStore()
            const person = await personPropertyService(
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
            const person = await personPropertyService(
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

            expect((await personInPersonhog(newUserDistinctId))?.properties).toEqual(originalPersonProperties)
            await waitForPersons({ uuid: newUserUuid, properties: originalPersonProperties, is_identified: false })
        })

        it('skips database write when only filtered properties change (batch-level filtering)', async () => {
            await seed(newUserDistinctId, { properties: { $current_url: 123 } })

            const store = stores.openStore()
            const person = await personPropertyService(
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
            const person = await personPropertyService(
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
            const person = await personPropertyService(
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
            const person = await personPropertyService(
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

            await waitForPersons({
                uuid: newUserUuid,
                created_at: timestamp,
                is_identified: false,
                properties: { $initial_current_url: 4 },
            })
        })

        it('does not update person if not needed', async () => {
            await seed(newUserDistinctId, { properties: { b: 3, c: 4 } })
            const versionBefore = (await personInPersonhog(newUserDistinctId))!.version

            const store = stores.openStore()
            const person = await personPropertyService(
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

            const after = await personInPersonhog(newUserDistinctId)
            expect(after?.properties).toEqual({ b: 3, c: 4 })
            expect(after?.version).toBe(versionBefore)
            const { uuid, properties, is_identified, created_at } = person
            await waitForPersons({ uuid, properties, is_identified, created_at })
        })

        it('marks user as is_identified', async () => {
            await seed(newUserDistinctId)

            const store = stores.openStore()
            const person = await applyOps(store, newUserDistinctId, {
                ...extractEventOps({ event: '$pageview', properties: {} } as PluginEvent),
                isIdentified: true,
            })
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

            await waitForPersons({ uuid: newUserUuid, created_at: timestamp, is_identified: true, properties: {} })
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

            const { person, identified } = await handleIdentifyOrAlias({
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
            expect(identified).toBe(true)

            await waitForPersons({ uuid: newUserUuid, created_at: timestamp, is_identified: true, properties: {} })
        })

        it(`add distinct id and marks user is_identified when passed $anon_distinct_id person does not exists and distinct_id does`, async () => {
            await seed(newUserDistinctId)

            const { person, identified } = await handleIdentifyOrAlias({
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
            expect(identified).toBe(true)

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

            const { person, identified } = await handleIdentifyOrAlias({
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
            expect(identified).toBe(true)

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

            const { person, identified } = await handleIdentifyOrAlias({
                event: '$identify',
                distinct_id: newUserDistinctId,
                properties: {
                    $anon_distinct_id: oldUserDistinctId,
                },
            })

            expect(identified).toBe(true)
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
            await applyOps(podB, oldUserDistinctId, setOps({ k: 'v2' }))

            const podA = stores.openStore()
            mergedPerson(
                (
                    await identify(
                        {
                            event: '$identify',
                            distinct_id: newUserDistinctId,
                            properties: { ...eventProperties, $anon_distinct_id: oldUserDistinctId },
                        },
                        { store: podA }
                    )
                ).result
            )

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
                await applyOps(store, newUserDistinctId, setOps(set))
                await applyOps(store, newUserDistinctId, setOps({}, ['k']))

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
            // `b` collides with the target's key: applied to the source before the merge, the target's value wins.
            await applyOps(store, oldUserDistinctId, setOps({ pending: 'yes', b: 'from-source' }))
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
            const { result: first } = await identify(
                {
                    event: '$identify',
                    distinct_id: oldUserDistinctId,
                    properties: { $anon_distinct_id: 'oldest-anon' },
                },
                { store }
            )
            expect(first?.success).toBe(true)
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

        it(`hitting the move limit moves no IDs and returns the limit error`, async () => {
            await seed(firstUserDistinctId)
            await seed(secondUserDistinctId, { extraDistinctIds: ['second-2', 'second-3'] })

            const { result } = await merge(secondUserDistinctId, firstUserDistinctId, {
                store: stores.openStore({ PERSON_MERGE_MOVE_DISTINCT_ID_LIMIT: 2 }),
            })

            expect(result).toEqual({ success: false, error: expect.any(PersonMergeLimitExceededError) })

            await waitForPersons({ uuid: firstUserUuid }, { uuid: secondUserUuid })
            await waitForDistinctIds(firstUserUuid, [firstUserDistinctId])
            await waitForDistinctIds(secondUserUuid, [secondUserDistinctId, 'second-2', 'second-3'])
        })

        it(`exact limit hit: delete source and do not emit warning`, async () => {
            await seed(firstUserDistinctId)
            await seed(secondUserDistinctId, { extraDistinctIds: ['second-2'] })
            const warnings = recordWarnings()

            const { result } = await merge(secondUserDistinctId, firstUserDistinctId, {
                store: stores.openStore({ PERSON_MERGE_MOVE_DISTINCT_ID_LIMIT: 2 }),
            })
            expect(result.success).toBe(true)

            await waitForPersons({ uuid: firstUserUuid })
            await waitForDistinctIds(firstUserUuid, [firstUserDistinctId, secondUserDistinctId, 'second-2'])

            expect(warnings()).toEqual([])
        })

        it(`a merge call that keeps failing retries, then gives up without failing the event`, async () => {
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
    })
})
