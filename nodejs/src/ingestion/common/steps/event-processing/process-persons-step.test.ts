import { Code, ConnectError } from '@connectrpc/connect'
import { DateTime } from 'luxon'

import { PersonHogPersonWriteRepository } from '~/common/personhog/personhog-person-write-repository'
import { PersonhogUnprocessablePersonError } from '~/common/personhog/persons'
import { parseJSON } from '~/common/utils/json-parse'
import { IngestionWarningLimiter } from '~/common/utils/token-bucket'
import { FakePersonhog } from '~/ingestion/common/persons/_tests/fake-personhog'
import { PersonSession } from '~/ingestion/common/persons/person-session'
import { PipelineResultType, isOkResult } from '~/ingestion/framework/results'
import { withStepRetry } from '~/ingestion/framework/retry'
import { PluginEvent } from '~/plugin-scaffold'
import { InternalPerson, Team } from '~/types'

import { EventPipelineRunnerOptions } from './event-pipeline-options'
import { ProcessPersonsInput, createProcessPersonsStep } from './process-persons-step'

type EventFields = Pick<PluginEvent, 'event' | 'properties'>

describe('createProcessPersonsStep with the personhog store', () => {
    const TEAM_ID = 1
    const DISTINCT_ID = 'known-id'
    const PERSON_ID = '7'
    const TIMESTAMP = '2026-08-07T00:00:00Z'

    const options: EventPipelineRunnerOptions = {
        SKIP_UPDATE_EVENT_AND_PROPERTIES_STEP: false,
        PERSON_MERGE_FOLD_ENABLED: false,
        PERSON_MERGE_FOLD_TEAM_ALLOWLIST: '*',
        PERSONHOG_IDENTITY_EMITS_MERGE_WARNINGS: false,
        PERSON_MERGE_RESEND_WAIT_MS: 0,
        PERSON_PROPERTIES_UPDATE_ALL: false,
        FLAG_CALLED_PERSONLESS_DEFAULT_TEAMS: '*',
        FLAG_CALLED_PERSONLESS_EXCLUDED_TEAMS: '',
        EXPERIMENT_EXPOSURE_DUPLICATION_TEAMS: '',
    }

    const person: InternalPerson = {
        id: PERSON_ID,
        uuid: 'person-uuid',
        team_id: TEAM_ID,
        properties: {},
        created_at: DateTime.fromMillis(3_600_000, { zone: 'utc' }),
        version: 1,
        is_user_id: null,
        is_identified: false,
        last_seen_at: null,
    }

    let repository: jest.Mocked<PersonHogPersonWriteRepository>
    let store: PersonSession

    beforeEach(() => {
        repository = {
            resolvePersonsByDistinctIds: jest.fn((keys: { teamId: number; distinctId: string }[]) =>
                Promise.resolve(
                    keys.map(({ teamId, distinctId }) => ({
                        teamId,
                        distinctId,
                        person: distinctId === DISTINCT_ID ? person : null,
                    }))
                )
            ),
            fetchPersonById: jest.fn(),
            updatePersonProperties: jest.fn(),
            mergePersons: jest.fn(),
            getOrCreatePersonByDistinctId: jest.fn(),
        } as unknown as jest.Mocked<PersonHogPersonWriteRepository>
        repository.resolvePersonIdsByDistinctIds = jest.fn((keys, callerTag) =>
            repository.resolvePersonsByDistinctIds(keys, callerTag).then((results) =>
                results.map(({ teamId, distinctId, person }) => ({
                    teamId,
                    distinctId,
                    personId: person?.id ?? null,
                }))
            )
        ) as never
        store = new PersonSession(repository)
        jest.useFakeTimers()
    })

    afterEach(() => {
        jest.useRealTimers()
    })

    const settle = async <T>(pending: Promise<T>): Promise<T> => {
        await jest.advanceTimersByTimeAsync(60_000)
        return await pending
    }

    const runStep = async (event: EventFields, { prefetch }: { prefetch: boolean }) => {
        const normalizedEvent: PluginEvent = {
            uuid: 'event-uuid',
            distinct_id: DISTINCT_ID,
            team_id: TEAM_ID,
            ip: null,
            site_url: '',
            now: TIMESTAMP,
            timestamp: TIMESTAMP,
            ...event,
        }
        const batch = store.forBatch(0)
        if (prefetch) {
            batch.prefetch([{ teamId: TEAM_ID, distinctId: DISTINCT_ID, needsDocument: true }])
        }
        const input: ProcessPersonsInput = {
            normalizedEvent,
            team: { id: TEAM_ID } as Team,
            timestamp: DateTime.fromISO(TIMESTAMP),
            personsStoreForBatch: batch,
            mergeFold: { type: 'immediate' },
        }
        const step = withStepRetry(
            createProcessPersonsStep(options, { queueMessages: jest.fn().mockResolvedValue(undefined) } as never),
            { tries: 5, sleepMs: 1, name: 'process_persons' }
        )
        return await step(input)
    }

    const refusal = 'stored person properties cannot be parsed'
    const events: [string, EventFields][] = [
        ['a $set event', { event: '$set', properties: { $set: { plan: 'pro' } } }],
        ['an $identify', { event: '$identify', properties: { $anon_distinct_id: 'anon-id', $set: { plan: 'pro' } } }],
    ]
    const cases = events.flatMap(([name, event]) =>
        [true, false].map((prefetch) => ({ name, event, prefetch, read: prefetch ? 'a prefetch' : 'no prefetch' }))
    )

    it.each(cases)(
        'drops $name with $read when the leader cannot parse the stored person',
        async ({ event, prefetch }) => {
            repository.fetchPersonById.mockRejectedValue(
                new PersonhogUnprocessablePersonError(refusal, TEAM_ID, PERSON_ID)
            )
            repository.mergePersons.mockRejectedValue(new ConnectError(refusal, Code.DataLoss))

            const result = await settle(runStep(event, { prefetch }))
            await settle(store.flush())

            expect(result).toMatchObject({
                type: PipelineResultType.DROP,
                reason: 'unprocessable_person',
                warnings: [
                    {
                        type: 'person_properties_depth_violation',
                        details: {
                            distinctId: DISTINCT_ID,
                            eventUuid: 'event-uuid',
                            message: expect.stringContaining('Delete this person'),
                        },
                        key: DISTINCT_ID,
                    },
                ],
            })
            expect(repository.fetchPersonById).toHaveBeenCalledTimes(prefetch ? 2 : 1)
            expect(repository.updatePersonProperties).not.toHaveBeenCalled()
            expect(repository.getOrCreatePersonByDistinctId).not.toHaveBeenCalled()
        }
    )

    it('keeps the DLQ for a non-retriable error of another kind', async () => {
        repository.fetchPersonById.mockRejectedValue(
            Object.assign(new Error('another refusal'), { isRetriable: false })
        )

        const result = await settle(
            runStep({ event: '$set', properties: { $set: { plan: 'pro' } } }, { prefetch: false })
        )

        expect(result).toMatchObject({ type: PipelineResultType.DLQ, reason: 'Processing error - non-retriable' })
    })
})

describe('createProcessPersonsStep with the person session', () => {
    const TEAM_ID = 1
    const team = { id: TEAM_ID, extra_settings: {} } as unknown as Team
    const options: EventPipelineRunnerOptions = {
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

    let backend: FakePersonhog
    let outputs: { queueMessages: jest.Mock }

    beforeEach(() => {
        backend = new FakePersonhog()
        outputs = { queueMessages: jest.fn().mockResolvedValue(undefined) }
        IngestionWarningLimiter.storage.buckets.clear()
    })

    const run = async (event: Partial<PluginEvent>, session = new PersonSession(backend)) => {
        const result = await createProcessPersonsStep(
            options,
            outputs as never
        )({
            normalizedEvent: {
                uuid: 'event-uuid',
                team_id: TEAM_ID,
                ip: null,
                site_url: '',
                now: '2026-11-01T10:00:00Z',
                timestamp: '2026-11-01T10:00:00Z',
                properties: {},
                ...event,
            } as PluginEvent,
            team,
            timestamp: DateTime.fromISO('2026-11-01T10:00:00Z', { zone: 'utc' }),
            personsStoreForBatch: session.forBatch(0),
            mergeFold: { type: 'immediate' },
        })
        await session.flush()
        await Promise.all(isOkResult(result) ? result.sideEffects : [])
        return result
    }

    const warned = (): string[] =>
        outputs.queueMessages.mock.calls
            .flat(3)
            .filter((entry: any) => entry?.value)
            .map((entry: any) => parseJSON(Buffer.from(entry.value).toString()).type)

    it('writes nothing more after a merge whose properties identity already delivered', async () => {
        backend.seed(TEAM_ID, ['user-1'])
        backend.seed(TEAM_ID, ['anon-1'])

        const result = await run({
            event: '$identify',
            distinct_id: 'user-1',
            properties: { $anon_distinct_id: 'anon-1', $set: { plan: 'pro' } },
        })

        expect(result.type).toBe(PipelineResultType.OK)
        expect(backend.calls.updatePersonProperties).toBe(0)
        expect(backend.personOf(TEAM_ID, 'anon-1')).toMatchObject({ properties: { plan: 'pro' }, is_identified: true })
    })

    it('warns about an unmergeable id and applies the event without merging', async () => {
        const result = await run({
            event: '$identify',
            distinct_id: 'user-1',
            properties: { $anon_distinct_id: 'null', $set: { plan: 'pro' } },
        })

        expect(result.type).toBe(PipelineResultType.OK)
        expect(backend.calls.mergePersons).toBe(0)
        expect(warned()).toEqual(['cannot_merge_with_illegal_distinct_id'])
        expect(backend.personOf(TEAM_ID, 'user-1')).toMatchObject({ properties: { plan: 'pro' }, is_identified: false })
    })

    it('dead-letters a merge whose source holds more distinct ids than one merge may move', async () => {
        backend.seed(TEAM_ID, ['user-1'])
        backend.seed(TEAM_ID, ['anon-1', 'anon-2'])

        const result = await run(
            { event: '$identify', distinct_id: 'user-1', properties: { $anon_distinct_id: 'anon-1' } },
            new PersonSession(backend, { mergeMoveLimit: 1 })
        )

        expect(result).toMatchObject({ type: PipelineResultType.DLQ, reason: 'Merge limit exceeded' })
        expect(backend.personOf(TEAM_ID, 'anon-1')?.uuid).not.toBe(backend.personOf(TEAM_ID, 'user-1')?.uuid)
    })
})
