import { mockProducer } from '~/tests/helpers/mocks/producer.mock'

import { DateTime } from 'luxon'

import { defaultConfig } from '~/common/config/config'
import {
    KAFKA_INGESTION_WARNINGS,
    KAFKA_PERSON,
    KAFKA_PERSON_DISTINCT_ID,
    KAFKA_PERSON_MERGE_EVENTS,
} from '~/common/config/kafka-topics'
import { TopicMessage } from '~/common/kafka/producer'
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
import { normalizeEvent, normalizeProcessPerson } from '~/common/utils/event'
import { parseJSON } from '~/common/utils/json-parse'
import { UUIDT } from '~/common/utils/utils'
import { PersonOutputs } from '~/ingestion/common/persons/person-context'
import { MergeFoldPlan } from '~/ingestion/common/persons/person-merge-fold'
import { PersonhogPersonsStore } from '~/ingestion/common/persons/personhog-persons-store'
import { BatchBoundPersonsStore } from '~/ingestion/common/persons/persons-store-for-batch'
import { EventPipelineRunnerOptions } from '~/ingestion/common/steps/event-processing/event-pipeline-options'
import {
    ProcessPersonsInput,
    createProcessPersonsStep,
} from '~/ingestion/common/steps/event-processing/process-persons-step'
import { parseEventTimestamp } from '~/ingestion/common/timestamps'
import { PipelineResultType, isDlqResult, isOkResult, isRedirectResult } from '~/ingestion/framework/results'
import { PluginEvent } from '~/plugin-scaffold'
import { InternalPerson, Person, Team } from '~/types'

import { waitForExpect } from '../../helpers/expectations'
import { IngestionTestInfra, createIngestionTestInfra } from '../../helpers/ingestion-e2e'
import { PersonhogTestStores, createPersonhogTestStores } from '../../helpers/personhog-persons'
import { PersonhogTestStack, startPersonhogTestStack } from '../../helpers/personhog-stack'
import { createOrganization, createTeam, fetchPostgresPersons, getTeam } from '../../helpers/sql'

jest.setTimeout(300_000)

describe('createProcessPersonsStep', () => {
    let stack: PersonhogTestStack
    let stores: PersonhogTestStores
    let infra: IngestionTestInfra
    let teamId: number
    let team: Team
    let pluginEvent: PluginEvent
    let timestamp: DateTime
    let personsStore: PersonhogPersonsStore
    let personOutputs: PersonOutputs

    const options: EventPipelineRunnerOptions = {
        SKIP_UPDATE_EVENT_AND_PROPERTIES_STEP: false,
        PERSON_MERGE_MOVE_DISTINCT_ID_LIMIT: 100,
        PERSON_MERGE_ASYNC_ENABLED: false,
        PERSON_MERGE_SYNC_BATCH_SIZE: 1,
        PERSON_MERGE_FOLD_ENABLED: false,
        PERSON_MERGE_FOLD_TEAM_ALLOWLIST: '*',
        PERSONHOG_IDENTITY_EMITS_MERGE_WARNINGS: false,
        PERSON_MERGE_NOT_APPLIED_WAIT_MS: 0,
        PERSON_JSONB_SIZE_ESTIMATE_ENABLE: 0,
        PERSON_PROPERTIES_UPDATE_ALL: false,
        FLAG_CALLED_PERSONLESS_DEFAULT_TEAMS: '*',
        FLAG_CALLED_PERSONLESS_EXCLUDED_TEAMS: '',
        EXPERIMENT_EXPOSURE_DUPLICATION_TEAMS: '',
    }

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
        const organizationId = await createOrganization(infra.postgres)
        teamId = await createTeam(infra.postgres, organizationId)
        team = (await getTeam(infra.postgres, teamId))!

        stores = createPersonhogTestStores({ ...infra.config, ...stack.config })
        personsStore = stores.openStore()
        // The step's type asks for the person outputs; under PersonHog only the warnings output is produced to.
        const output = (name: string, topic: string): SingleIngestionOutput =>
            new SingleIngestionOutput(name, topic, mockProducer, 'test')
        personOutputs = new IngestionOutputs({
            [PERSONS_OUTPUT]: output(PERSONS_OUTPUT, KAFKA_PERSON),
            [PERSON_DISTINCT_IDS_OUTPUT]: output(PERSON_DISTINCT_IDS_OUTPUT, KAFKA_PERSON_DISTINCT_ID),
            [INGESTION_WARNINGS_OUTPUT]: output(INGESTION_WARNINGS_OUTPUT, KAFKA_INGESTION_WARNINGS),
            [PERSON_MERGE_EVENTS_OUTPUT]: output(PERSON_MERGE_EVENTS_OUTPUT, KAFKA_PERSON_MERGE_EVENTS),
        })

        pluginEvent = {
            distinct_id: 'my_id',
            ip: null,
            site_url: 'http://localhost',
            team_id: teamId,
            now: '2020-02-23T02:15:00Z',
            timestamp: '2020-02-23T02:15:00Z',
            event: 'default event',
            properties: {
                $set: {
                    a: 5,
                },
            },
            uuid: new UUIDT().toString(),
        }
        timestamp = DateTime.fromISO(pluginEvent.timestamp!)
    })

    afterEach(async () => {
        stores?.close()
        await infra?.close()
    })

    const createInput = (overrides: Partial<ProcessPersonsInput> = {}): ProcessPersonsInput => ({
        normalizedEvent: pluginEvent,
        team,
        timestamp,
        personsStoreForBatch: new BatchBoundPersonsStore(personsStore, 0),
        mergeFold: { type: 'immediate' },
        ...overrides,
    })

    const createPersonWithDistinctIds = (distinctId: string, ...extraDistinctIds: string[]): Promise<InternalPerson> =>
        stores.seedPerson({ teamId, distinctId, extraDistinctIds })

    // The store's writes reach the persons tables through the PersonHog writer, so reads wait for them.
    const livePersons = (count: number, ofTeamId: number = teamId): Promise<InternalPerson[]> =>
        waitForExpect(async () => {
            const persons = await fetchPostgresPersons(infra.postgres, ofTeamId)
            expect(persons).toHaveLength(count)
            return persons
        })

    const distinctIdsOf = async (person: InternalPerson): Promise<string[]> =>
        (await fetchDistinctIdValues(infra.postgres, person)).sort()

    async function versionOf(distinctId: string): Promise<number> {
        const result = await infra.postgres.query<{ version: string | null }>(
            PostgresUse.PERSONS_WRITE,
            'SELECT version FROM posthog_persondistinctid WHERE team_id = $1 AND distinct_id = $2',
            [teamId, distinctId],
            'fetchDistinctIdVersion'
        )
        expect(result.rows).toHaveLength(1)
        return Number(result.rows[0].version ?? 0)
    }

    it('creates person with $set properties', async () => {
        const step = createProcessPersonsStep(options, personOutputs)
        const result = await step(createInput())

        expect(result.type).toBe(PipelineResultType.OK)
        if (isOkResult(result)) {
            expect(result.value.person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: expect.any(String),
                    properties: { a: 5, $creator_event_uuid: expect.any(String) },
                    is_identified: false,
                    team_id: teamId,
                })
            )

            await personsStore.flush()
            const { uuid, properties, is_identified } = result.value.person as InternalPerson
            await waitForExpect(async () => {
                expect(await fetchPostgresPersons(infra.postgres, teamId)).toEqual([
                    expect.objectContaining({ uuid, properties, is_identified }),
                ])
            })
        }
    })

    it('creates person with normalized properties from event $set', async () => {
        const event = {
            ...pluginEvent,
            properties: {
                $browser: 'Chrome',
            },
            $set: {
                someProp: 'value',
            },
        }

        const processPerson = true
        const normalizedEvent = normalizeProcessPerson(normalizeEvent(event), processPerson)
        const normalizedTimestamp = parseEventTimestamp(normalizedEvent)

        const step = createProcessPersonsStep(options, personOutputs)
        const result = await step(createInput({ normalizedEvent, timestamp: normalizedTimestamp }))

        expect(result.type).toBe(PipelineResultType.OK)
        if (isOkResult(result)) {
            expect(result.value.normalizedEvent).toEqual({
                ...event,
                properties: {
                    $browser: 'Chrome',
                    $set: {
                        someProp: 'value',
                        $browser: 'Chrome',
                    },
                    $set_once: {
                        $initial_browser: 'Chrome',
                    },
                },
            })
            expect(result.value.person).toEqual(
                expect.objectContaining({
                    id: expect.any(String),
                    uuid: expect.any(String),
                    properties: {
                        $initial_browser: 'Chrome',
                        someProp: 'value',
                        $creator_event_uuid: expect.any(String),
                        $browser: 'Chrome',
                    },
                    is_identified: false,
                })
            )

            await personsStore.flush()
            const { uuid, properties, is_identified } = result.value.person as InternalPerson
            await waitForExpect(async () => {
                expect(await fetchPostgresPersons(infra.postgres, teamId)).toEqual([
                    expect.objectContaining({ uuid, properties, is_identified }),
                ])
            })
        }
    })

    it('skips person processing when personlessPerson provided without force_upgrade', async () => {
        const personlessPerson: Person = {
            team_id: teamId,
            properties: {},
            uuid: new UUIDT().toString(),
            created_at: DateTime.fromISO('1970-01-01T00:00:05.000Z'),
        }

        const step = createProcessPersonsStep(options, personOutputs)
        const result = await step(createInput({ personlessPerson }))

        expect(result.type).toBe(PipelineResultType.OK)
        if (isOkResult(result)) {
            expect(result.value.person).toBe(personlessPerson)
            expect(result.sideEffects).toEqual([])
        }

        const persons = await fetchPostgresPersons(infra.postgres, teamId)
        expect(persons).toEqual([])
    })

    it('processes person when personlessPerson has force_upgrade', async () => {
        const personlessPerson: Person = {
            team_id: teamId,
            properties: {},
            uuid: new UUIDT().toString(),
            created_at: DateTime.fromISO('1970-01-01T00:00:05.000Z'),
            force_upgrade: true,
        }

        const step = createProcessPersonsStep(options, personOutputs)
        const result = await step(createInput({ personlessPerson }))

        expect(result.type).toBe(PipelineResultType.OK)
        if (isOkResult(result)) {
            expect(result.value.person.force_upgrade).toBe(true)
            expect(result.sideEffects.length).toBeGreaterThan(0)
        }

        await personsStore.flush()
        await livePersons(1)
    })

    it('preserves additional input fields in the output', async () => {
        const step = createProcessPersonsStep(options, personOutputs)
        const input = { ...createInput(), extraField: 'preserved' }

        const result = await step(input)

        expect(result.type).toBe(PipelineResultType.OK)
        if (isOkResult(result)) {
            expect((result.value as any).extraField).toBe('preserved')
            expect(result.value.team).toBe(input.team)
            expect(result.value.timestamp).toBe(input.timestamp)
        }
    })

    it('returns DLQ result when merge limit is exceeded in LIMIT mode', async () => {
        await createPersonWithDistinctIds('person-1')
        await createPersonWithDistinctIds('person-2', 'person-2-extra-1', 'person-2-extra-2')

        const identifyEvent: PluginEvent = {
            ...pluginEvent,
            event: '$identify',
            distinct_id: 'person-1',
            properties: {
                $anon_distinct_id: 'person-2',
            },
        }

        const limitOptions: EventPipelineRunnerOptions = {
            ...options,
            PERSON_MERGE_MOVE_DISTINCT_ID_LIMIT: 2,
        }

        const step = createProcessPersonsStep(limitOptions, personOutputs)
        const result = await step(
            createInput({
                normalizedEvent: identifyEvent,
                timestamp: DateTime.fromISO(identifyEvent.timestamp!),
            })
        )

        expect(result.type).toBe(PipelineResultType.DLQ)
        if (isDlqResult(result)) {
            expect(result.reason).toBe('Merge limit exceeded')
        }
    })

    it('returns a refused merge before its warning is acked and defers the ack to the side effects', async () => {
        for (const distinctId of ['identified-source', 'target']) {
            await stores.seedPerson({ teamId, distinctId, isIdentified: true })
        }

        let ackWarning!: () => void
        const heldWarning = new Promise<void>((resolve) => (ackWarning = resolve))
        const topicOf = (batch: TopicMessage | TopicMessage[]) => (Array.isArray(batch) ? batch[0] : batch).topic
        const queueMessages = jest.spyOn(mockProducer, 'queueMessages').mockImplementation((batch) => {
            return topicOf(batch) === KAFKA_INGESTION_WARNINGS ? heldWarning : Promise.resolve()
        })

        try {
            const step = createProcessPersonsStep(options, personOutputs)
            const result = await step(
                createInput({
                    normalizedEvent: {
                        ...pluginEvent,
                        event: '$identify',
                        distinct_id: 'target',
                        properties: { $anon_distinct_id: 'identified-source' },
                    },
                })
            )

            expect(isOkResult(result)).toBe(true)
            if (!isOkResult(result)) {
                return
            }

            const warningBatches = queueMessages.mock.calls
                .map(([batch]) => (Array.isArray(batch) ? batch[0] : batch))
                .filter((batch) => batch.topic === KAFKA_INGESTION_WARNINGS)
            expect(warningBatches).toHaveLength(1)
            expect(parseJSON(warningBatches[0].messages[0].value!.toString())).toMatchObject({
                team_id: teamId,
                type: 'cannot_merge_already_identified',
            })

            let settled = false
            void Promise.all(result.sideEffects).then(() => (settled = true))
            await new Promise((resolve) => setImmediate(resolve))
            expect(settled).toBe(false)

            ackWarning()
            await Promise.all(result.sideEffects)
            expect(settled).toBe(true)
        } finally {
            queueMessages.mockRestore()
        }

        for (const person of await livePersons(2)) {
            expect(await distinctIdsOf(person)).toHaveLength(1)
        }
    })

    it('does not update last_seen_at when person_last_seen_at_enabled is not set', async () => {
        await createPersonWithDistinctIds('my_id')

        const personsBefore = await livePersons(1)
        const initialLastSeenAt = personsBefore[0].last_seen_at

        const futureTimestamp = DateTime.utc().plus({ hours: 2 }).toISO()!
        const laterEvent: PluginEvent = {
            ...pluginEvent,
            timestamp: futureTimestamp,
            now: futureTimestamp,
            uuid: new UUIDT().toString(),
        }

        const step = createProcessPersonsStep(options, personOutputs)
        const result = await step(
            createInput({
                normalizedEvent: laterEvent,
                timestamp: DateTime.fromISO(laterEvent.timestamp!),
            })
        )

        expect(result.type).toBe(PipelineResultType.OK)
        await personsStore.flush()
        // Read from PersonHog, which holds a write before the Postgres row shows it.
        const inPersonhog = await stores.openStore().fetchForUpdate(teamId, 'my_id', 0)
        expect(inPersonhog!.last_seen_at?.toISO() ?? null).toEqual(initialLastSeenAt?.toISO() ?? null)
    })

    it('updates last_seen_at when person_last_seen_at_enabled is true', async () => {
        const organizationId = await createOrganization(infra.postgres)
        const enabledTeamId = await createTeam(infra.postgres, organizationId, undefined, {
            extra_settings: JSON.stringify({ person_last_seen_at_enabled: true }),
        })
        const enabledTeam = (await getTeam(infra.postgres, enabledTeamId))!

        await stores.seedPerson({ teamId: enabledTeamId, distinctId: 'my_id' })

        const futureTimestamp = DateTime.utc().plus({ hours: 2 })
        const laterEvent: PluginEvent = {
            ...pluginEvent,
            team_id: enabledTeamId,
            timestamp: futureTimestamp.toISO()!,
            now: futureTimestamp.toISO()!,
            uuid: new UUIDT().toString(),
        }

        const step = createProcessPersonsStep(options, personOutputs)
        const result = await step(
            createInput({
                normalizedEvent: laterEvent,
                team: enabledTeam,
                timestamp: DateTime.fromISO(laterEvent.timestamp!),
            })
        )

        expect(result.type).toBe(PipelineResultType.OK)
        await personsStore.flush()
        await waitForExpect(async () => {
            const persons = await fetchPostgresPersons(infra.postgres, enabledTeamId)
            expect(persons).toHaveLength(1)
            expect(persons[0].last_seen_at?.toISO()).toBe(futureTimestamp.startOf('hour').toISO())
        })
    })

    it('does not update last_seen_at when the event sets $update_person_last_seen_at to false', async () => {
        const organizationId = await createOrganization(infra.postgres)
        const enabledTeamId = await createTeam(infra.postgres, organizationId, undefined, {
            extra_settings: JSON.stringify({ person_last_seen_at_enabled: true }),
        })
        const enabledTeam = (await getTeam(infra.postgres, enabledTeamId))!

        await stores.seedPerson({ teamId: enabledTeamId, distinctId: 'my_id' })
        const before = await stores.openStore().fetchForUpdate(enabledTeamId, 'my_id', 0)

        const futureTimestamp = DateTime.utc().plus({ hours: 2 }).toISO()!
        const laterEvent: PluginEvent = {
            ...pluginEvent,
            team_id: enabledTeamId,
            timestamp: futureTimestamp,
            now: futureTimestamp,
            uuid: new UUIDT().toString(),
            properties: { ...pluginEvent.properties, $update_person_last_seen_at: false },
        }

        const step = createProcessPersonsStep(options, personOutputs)
        const result = await step(
            createInput({
                normalizedEvent: laterEvent,
                team: enabledTeam,
                timestamp: DateTime.fromISO(laterEvent.timestamp!),
            })
        )

        expect(result.type).toBe(PipelineResultType.OK)
        await personsStore.flush()
        const after = await stores.openStore().fetchForUpdate(enabledTeamId, 'my_id', 0)
        expect(after!.last_seen_at?.toISO() ?? null).toEqual(before!.last_seen_at?.toISO() ?? null)
    })

    it('returns redirect result when merge limit is exceeded in ASYNC mode', async () => {
        await createPersonWithDistinctIds('person-1')
        await createPersonWithDistinctIds('person-2', 'person-2-extra-1', 'person-2-extra-2')

        const identifyEvent: PluginEvent = {
            ...pluginEvent,
            event: '$identify',
            distinct_id: 'person-1',
            properties: {
                $anon_distinct_id: 'person-2',
            },
        }

        const asyncOptions: EventPipelineRunnerOptions = {
            ...options,
            PERSON_MERGE_MOVE_DISTINCT_ID_LIMIT: 2,
            PERSON_MERGE_ASYNC_ENABLED: true,
        }

        const step = createProcessPersonsStep(asyncOptions, personOutputs)
        const result = await step(
            createInput({
                normalizedEvent: identifyEvent,
                timestamp: DateTime.fromISO(identifyEvent.timestamp!),
            })
        )

        expect(result.type).toBe(PipelineResultType.REDIRECT)
        if (isRedirectResult(result)) {
            expect(result.reason).toBe('Event redirected to async merge topic')
            expect(result.output).toBe(ASYNC_OUTPUT)
        }
    })

    describe('merge distinct id versioning', () => {
        function identify(anonDistinctId: string, targetDistinctId: string): PluginEvent {
            return {
                ...pluginEvent,
                event: '$identify',
                distinct_id: targetDistinctId,
                uuid: new UUIDT().toString(),
                properties: { $anon_distinct_id: anonDistinctId },
            }
        }

        async function runIdentify(event: PluginEvent): Promise<void> {
            const step = createProcessPersonsStep(options, personOutputs)
            const result = await step(
                createInput({ normalizedEvent: event, timestamp: DateTime.fromISO(event.timestamp!) })
            )
            expect(isOkResult(result)).toBe(true)
        }

        it('writes version 1 for a merge-added distinct id', async () => {
            await createPersonWithDistinctIds('user-1')

            await runIdentify(identify('anon-1', 'user-1'))

            expect(await versionOf('anon-1')).toBe(1)
        })

        it('gives the non-primary distinct id version 1 when neither points at a person', async () => {
            await runIdentify(identify('anon-new', 'user-new'))

            // The event distinct id derives the person uuid, so it stays at version 0.
            expect(await versionOf('user-new')).toBe(0)
            expect(await versionOf('anon-new')).toBe(1)
        })
    })

    describe('merge folding', () => {
        const foldOptions: EventPipelineRunnerOptions = {
            ...options,
            PERSON_MERGE_MOVE_DISTINCT_ID_LIMIT: 0,
            PERSON_MERGE_SYNC_BATCH_SIZE: 0,
            PERSON_MERGE_FOLD_ENABLED: true,
        }

        function identifyEvent(
            anonDistinctId: string,
            targetDistinctId: string,
            set: Record<string, any> = {}
        ): PluginEvent {
            return {
                ...pluginEvent,
                event: '$identify',
                distinct_id: targetDistinctId,
                uuid: new UUIDT().toString(),
                properties: { $anon_distinct_id: anonDistinctId, $set: set },
            }
        }

        function planFor(targetDistinctId: string, ...anonDistinctIds: string[]): MergeFoldPlan {
            return {
                targetDistinctId,
                pairs: anonDistinctIds.map((anonDistinctId) => ({
                    anonDistinctId,
                    eventUuid: new UUIDT().toString(),
                })),
                status: 'planned',
            }
        }

        const createPersonWithProps = (
            distinctId: string,
            properties: Record<string, any>,
            isIdentified: boolean = false,
            extraDistinctIds: string[] = []
        ): Promise<InternalPerson> =>
            stores.seedPerson({ teamId, distinctId, properties, isIdentified, extraDistinctIds })

        async function runIdentifies(
            events: PluginEvent[],
            plan: MergeFoldPlan | undefined,
            stepOptions: EventPipelineRunnerOptions
        ) {
            const step = createProcessPersonsStep(stepOptions, personOutputs)
            const results = []
            for (const event of events) {
                const result = await step(
                    createInput({
                        normalizedEvent: event,
                        timestamp: DateTime.fromISO(event.timestamp!),
                        mergeFold: plan ? { type: 'planned', plan } : { type: 'immediate' },
                    })
                )
                expect(isOkResult(result)).toBe(true)
                results.push(result)
            }
            return results
        }

        it('produces the same persons as sequential merges for a storm of identifies', async () => {
            // Sequential arm
            await createPersonWithProps('seq-anon-1', { a: 1, shared: 'first' })
            await createPersonWithProps('seq-anon-2', { b: 2, shared: 'second' })
            await createPersonWithProps('seq-user', { t: 1 })
            await runIdentifies(
                [
                    identifyEvent('seq-anon-1', 'seq-user', { s1: true }),
                    identifyEvent('seq-anon-2', 'seq-user', { s2: true }),
                ],
                undefined,
                foldOptions
            )

            // Folded arm, identical fixtures under different distinct ids
            await createPersonWithProps('fold-anon-1', { a: 1, shared: 'first' })
            await createPersonWithProps('fold-anon-2', { b: 2, shared: 'second' })
            await createPersonWithProps('fold-user', { t: 1 })
            const plan = planFor('fold-user', 'fold-anon-1', 'fold-anon-2')
            await runIdentifies(
                [
                    identifyEvent('fold-anon-1', 'fold-user', { s1: true }),
                    identifyEvent('fold-anon-2', 'fold-user', { s2: true }),
                ],
                plan,
                foldOptions
            )

            expect(plan.status).toBe('executed')
            await personsStore.flush()
            // Read from PersonHog first: both Postgres rows pass through earlier states on their way to the last one.
            const foldedInPersonhog = await stores.openStore().fetchForUpdate(teamId, 'fold-user', 0)
            const sequentialInPersonhog = await stores.openStore().fetchForUpdate(teamId, 'seq-user', 0)
            expect(foldedInPersonhog!.properties).toEqual(sequentialInPersonhog!.properties)
            expect(foldedInPersonhog!.properties).toMatchObject({
                t: 1,
                a: 1,
                b: 2,
                shared: 'first',
                s1: true,
                s2: true,
            })
            await waitForExpect(async () => {
                const persons = await fetchPostgresPersons(infra.postgres, teamId)
                expect(persons).toHaveLength(2)
                const foldPerson = persons.find((p) => p.uuid === plan.mergedPerson!.uuid)!
                const sequential = persons.find((p) => p.uuid !== foldPerson.uuid)!

                expect(foldPerson.properties).toEqual(sequential.properties)
                expect(foldPerson.is_identified).toBe(true)
                expect(await distinctIdsOf(sequential)).toEqual(['seq-anon-1', 'seq-anon-2', 'seq-user'])
                expect(await distinctIdsOf(foldPerson)).toEqual(['fold-anon-1', 'fold-anon-2', 'fold-user'])
            })
        })

        it('short-circuits later events in an executed run without extra persons', async () => {
            await createPersonWithProps('anon-1', { a: 1 })
            await createPersonWithProps('anon-2', { b: 2 })
            await createPersonWithProps('user-1', {})
            const plan = planFor('user-1', 'anon-1', 'anon-2')

            const results = await runIdentifies(
                [identifyEvent('anon-1', 'user-1'), identifyEvent('anon-2', 'user-1')],
                plan,
                foldOptions
            )

            expect(plan.status).toBe('executed')
            const persons = await livePersons(1)
            for (const result of results) {
                if (isOkResult(result)) {
                    expect(result.value.person.uuid).toBe(persons[0].uuid)
                }
            }
        })

        it('skips already-identified sources with a warning and folds the rest', async () => {
            await createPersonWithProps('anon-identified', { a: 1 }, true)
            await createPersonWithProps('anon-2', { b: 2 })
            await createPersonWithProps('user-1', {})
            const plan = planFor('user-1', 'anon-identified', 'anon-2')

            await runIdentifies([identifyEvent('anon-identified', 'user-1')], plan, foldOptions)

            expect(plan.status).toBe('executed')
            const persons = await livePersons(2)
            const target = persons.find((p) => p.uuid === plan.mergedPerson!.uuid)!
            expect(await distinctIdsOf(target)).toEqual(['anon-2', 'user-1'])
        })

        it('bootstraps a missing target and folds remaining pairs, including personless adds', async () => {
            await createPersonWithProps('anon-1', { a: 1 })
            // anon-2 has no person row (personless-style)
            const plan = planFor('user-1', 'anon-1', 'anon-2')

            await runIdentifies([identifyEvent('anon-1', 'user-1')], plan, foldOptions)

            expect(plan.status).toBe('executed')
            const persons = await livePersons(1)
            expect(await distinctIdsOf(persons[0])).toEqual(['anon-1', 'anon-2', 'user-1'])
        })

        it('folds an unseen target and an unseen source onto the one existing person', async () => {
            const anon1 = await createPersonWithProps('anon-1', { a: 1 })
            // anon-2 has no person row, and anon-1's event was dropped before
            // the person step, so anon-2's event triggers the fold.
            const plan = planFor('user-1', 'anon-1', 'anon-2')

            await runIdentifies([identifyEvent('anon-2', 'user-1')], plan, foldOptions)

            expect(plan.status).toBe('executed')
            await personsStore.flush()
            // anon-1 holds the only existing person, so it survives and the two unseen ids attach to it.
            await waitForExpect(async () => {
                const persons = await fetchPostgresPersons(infra.postgres, teamId)
                expect(persons).toHaveLength(1)
                expect(persons[0].uuid).toBe(anon1.uuid)
                expect(persons[0].properties).toEqual(expect.objectContaining({ a: 1 }))
                expect(await distinctIdsOf(persons[0])).toEqual(['anon-1', 'anon-2', 'user-1'])
            })
        })

        it('folded adds for distinct ids without a person get version 1', async () => {
            await createPersonWithProps('anon-1', { a: 1 })
            const plan = planFor('user-1', 'anon-1', 'anon-2')

            await runIdentifies([identifyEvent('anon-1', 'user-1')], plan, foldOptions)

            expect(plan.status).toBe('executed')
            expect(await versionOf('anon-2')).toBe(1)
        })

        it('folds under LIMIT merge mode when sources are within the move limit', async () => {
            await createPersonWithProps('anon-1', { a: 1 })
            await createPersonWithProps('anon-2', { b: 2 })
            await createPersonWithProps('user-1', {})
            const plan = planFor('user-1', 'anon-1', 'anon-2')

            // Default options carry PERSON_MERGE_MOVE_DISTINCT_ID_LIMIT=100 (LIMIT mode)
            await runIdentifies([identifyEvent('anon-1', 'user-1')], plan, {
                ...options,
                PERSON_MERGE_FOLD_ENABLED: true,
            })

            expect(plan.status).toBe('executed')
            const persons = await livePersons(1)
            expect(await distinctIdsOf(persons[0])).toEqual(['anon-1', 'anon-2', 'user-1'])
        })

        it('abandons the fold when a source exceeds the move limit and merges sequentially', async () => {
            const bigSource = await createPersonWithProps('anon-1', { a: 1 }, false, [
                'anon-1-extra-1',
                'anon-1-extra-2',
            ])
            await createPersonWithProps('anon-2', { b: 2 })
            await createPersonWithProps('user-1', {})
            const plan = planFor('user-1', 'anon-1', 'anon-2')

            // LIMIT mode with a limit of 2: anon-1 owns 3 distinct ids, so the fold is refused;
            // the sequential path then merges anon-2 normally.
            await runIdentifies([identifyEvent('anon-2', 'user-1')], plan, {
                ...options,
                PERSON_MERGE_MOVE_DISTINCT_ID_LIMIT: 2,
                PERSON_MERGE_FOLD_ENABLED: true,
            })

            expect(plan.status).toBe('abandoned')
            // anon-1's person survives untouched; anon-2 merged into user-1
            const persons = await livePersons(2)
            const target = persons.find((p) => p.uuid !== bigSource.uuid)!
            expect(await distinctIdsOf(target)).toEqual(['anon-2', 'user-1'])
        })
    })

    // The person repair tooling (`person_consistency fold` and `merge`) sends these events and relies on these outcomes.
    describe('merge outcomes the person repair tooling relies on', () => {
        it.each([
            ['$identify', { $anon_distinct_id: 'a-moved' }],
            ['$merge_dangerously', { alias: 'a-moved' }],
        ])(
            '%s whose two ids already share a person marks it identified and applies $set_once',
            async (event, extra) => {
                const person = await createPersonWithDistinctIds('b-own', 'a-moved')
                expect(person.is_identified).toBe(false)

                const step = createProcessPersonsStep(options, personOutputs)
                const result = await step(
                    createInput({
                        normalizedEvent: {
                            ...pluginEvent,
                            event,
                            distinct_id: 'b-own',
                            properties: { ...extra, $set_once: { plan: 'pro' } },
                        },
                    })
                )
                expect(isOkResult(result)).toBe(true)
                await personsStore.flush()

                await waitForExpect(async () => {
                    const persons = await fetchPostgresPersons(infra.postgres, teamId)
                    expect(persons).toHaveLength(1)
                    expect(persons[0].uuid).toBe(person.uuid)
                    expect(persons[0].is_identified).toBe(true)
                    expect(persons[0].properties).toMatchObject({ plan: 'pro' })
                    expect(await distinctIdsOf(persons[0])).toEqual(['a-moved', 'b-own'])
                })
            }
        )

        it('$merge_dangerously folds an older identified source into the survivor with the earlier created_at', async () => {
            const olderCreatedAt = DateTime.fromISO('2024-01-01T00:00:00Z', { zone: 'utc' })
            await stores.seedPerson({
                teamId,
                distinctId: 'a-ghost',
                properties: { email: 'old@example.com', plan: 'pro' },
                isIdentified: true,
                createdAt: olderCreatedAt,
            })
            const survivor = await stores.seedPerson({
                teamId,
                distinctId: 'b-own',
                properties: { email: 'new@example.com' },
                createdAt: DateTime.fromISO('2026-09-01T00:00:00Z', { zone: 'utc' }),
            })

            const step = createProcessPersonsStep(options, personOutputs)
            const result = await step(
                createInput({
                    normalizedEvent: {
                        ...pluginEvent,
                        event: '$merge_dangerously',
                        distinct_id: 'b-own',
                        properties: { alias: 'a-ghost' },
                    },
                })
            )
            expect(isOkResult(result)).toBe(true)
            await personsStore.flush()

            await waitForExpect(async () => {
                const live = await fetchPostgresPersons(infra.postgres, teamId)
                expect(live).toHaveLength(1)
                expect(live[0].uuid).toBe(survivor.uuid)
                expect(live[0].is_identified).toBe(true)
                expect(live[0].created_at.toISO()).toBe(olderCreatedAt.toISO())
                expect(live[0].properties).toMatchObject({ email: 'new@example.com', plan: 'pro' })
                expect(await distinctIdsOf(live[0])).toEqual(['a-ghost', 'b-own'])
            })
        })
    })
})
