import { Code, ConnectError, createClient, createRouterTransport } from '@connectrpc/connect'

import {
    GetDistinctIdsForPersonsRequest,
    GetOrCreatePersonsByDistinctIdsRequest,
    GetPersonsByDistinctIdsRequest,
    MergePersonsRequest,
    PersonHogIdentity,
} from '~/common/generated/personhog/personhog/identity/v1/identity_pb'
import { PersonPropertiesSizeViolationError } from '~/common/persons/repositories/person-repository'

import { DistinctIdKey, PersonhogIdentityOperations } from './identity'
import { createIdentityClients } from './identity-clients'

describe('PersonhogIdentityOperations', () => {
    it.each([
        ['merge', {}, { mergeTimeoutMs: 0 }, 'PERSONHOG_MERGE_TIMEOUT_MS'],
        ['request', { timeoutMs: 0 }, {}, 'PERSONHOG_IDENTITY_TIMEOUT_MS'],
    ])(
        'refuses a zero %s timeout, which would kill or unbound every call client-side',
        (_name, config, options, key) => {
            expect(() => createIdentityClients(config as never, options)).toThrow(key)
        }
    )

    function makeOps(handlers: {
        getOrCreatePersonsByDistinctIds?: jest.Mock
        getPersonsByDistinctIds?: jest.Mock
        getDistinctIdsForPersons?: jest.Mock
        mergePersons?: jest.Mock
    }) {
        const transport = createRouterTransport(({ service }) => {
            service(PersonHogIdentity, {
                getOrCreatePersonByDistinctId: jest.fn(() => ({ person: undefined, created: false })),
                getOrCreatePersonsByDistinctIds:
                    handlers.getOrCreatePersonsByDistinctIds ?? jest.fn(() => ({ results: [] })),
                getPersonsByDistinctIds: handlers.getPersonsByDistinctIds ?? jest.fn(() => ({ results: [] })),
                getDistinctIdsForPersons:
                    handlers.getDistinctIdsForPersons ?? jest.fn(() => ({ personDistinctIds: [] })),
                mergePersons: handlers.mergePersons ?? jest.fn(() => ({ opId: '', results: [] })),
            })
        })
        return new PersonhogIdentityOperations(createClient(PersonHogIdentity, transport))
    }

    // Both fields are new on this RPC and nothing else exercises the wire,
    // where a dropped mapping is silent: no newborn would carry its
    // creating event, and every verdict would read as unsettled.
    it('carries the creator event uuid out and the settled bit back', async () => {
        const handler = jest.fn((req: MergePersonsRequest) => ({
            opId: req.opId,
            survivor: {
                id: 7n,
                uuid: 'survivor-uuid',
                teamId: 1n,
                properties: new TextEncoder().encode('{}'),
                createdAt: 3_600_000n,
                version: 1n,
                isIdentified: true,
            },
            results: [{ sourceDistinctId: 'anon-1', outcome: 1, settled: true }],
        }))
        const ops = makeOps({ mergePersons: handler })

        const result = await ops.mergePersons({
            teamId: 1,
            targetDistinctId: 'd1',
            sources: [{ distinctId: 'anon-1', eventUuid: 'source-event-uuid' }],
            eventSet: {},
            eventSetOnce: {},
            opId: 'op-id',
            allowIdentifiedSources: false,
            moveLimit: 0,
            createdAtMs: 3_600_000,
            creatorEventUuid: 'event-uuid',
        })

        expect(handler.mock.calls[0][0].creatorEventUuid).toBe('event-uuid')
        expect(result.results[0].settled).toBe(true)
        expect(result.survivor?.id).toBe('7')
    })

    it.each([
        ["identity's own record, which has no property bytes, as a person without properties", '', undefined],
        ['a document with no properties as a person with none', '{}', {}],
    ])('decodes %s', async (_case, propertyBytes, expected) => {
        const ops = makeOps({
            mergePersons: jest.fn((req: MergePersonsRequest) => ({
                opId: req.opId,
                survivor: { id: 7n, uuid: 'survivor-uuid', properties: new TextEncoder().encode(propertyBytes) },
                results: [],
            })),
        })

        const { survivor } = await ops.mergePersons({
            teamId: 1,
            targetDistinctId: 'd1',
            sources: [{ distinctId: 'anon-1', eventUuid: 'source-event-uuid' }],
            eventSet: {},
            eventSetOnce: {},
            opId: 'op-id',
            allowIdentifiedSources: false,
            moveLimit: 0,
            createdAtMs: 3_600_000,
            creatorEventUuid: 'event-uuid',
        })

        expect(survivor).toMatchObject({ id: '7' })
        expect((survivor as { properties?: unknown }).properties).toEqual(expected)
    })

    it('a merge call carries its own deadline instead of the transport default', async () => {
        // The saga is a multi-step drive bounded server-side at
        // lifecycle_execute_timeout_secs; the transport default is sized
        // for point reads and would cancel drives mid-lease, serializing
        // progress behind lease expiry.
        const client = {
            mergePersons: jest.fn((_req: unknown, _options?: unknown) => Promise.resolve({ opId: '', results: [] })),
        }
        const ops = new PersonhogIdentityOperations(client as never, { mergeTimeoutMs: 35_000 })

        await ops.mergePersons({
            teamId: 1,
            targetDistinctId: 'd1',
            sources: [{ distinctId: 'anon-1', eventUuid: 'source-event-uuid' }],
            eventSet: {},
            eventSetOnce: {},
            opId: 'op-id',
            allowIdentifiedSources: false,
            moveLimit: 0,
            createdAtMs: 3_600_000,
            creatorEventUuid: 'event-uuid',
        })

        expect(client.mergePersons.mock.calls[0][1]).toMatchObject({ timeoutMs: 35_000 })
    })

    it.each([
        ['an outcome added by a newer service', 99],
        ['no outcome at all, which proto3 reads as zero', 0],
    ])('names %s as unknown rather than as a refusal', async (_case, wire) => {
        // 'error' is a verdict the caller acks and records as a lost merge.
        // Neither of these is a verdict, and the merge may well have
        // happened, so they must not arrive wearing that name.
        const ops = makeOps({
            mergePersons: jest.fn((req: MergePersonsRequest) => ({
                opId: req.opId,
                survivor: undefined,
                results: [{ sourceDistinctId: 'anon-1', outcome: wire }],
            })),
        })

        const result = await ops.mergePersons({
            teamId: 1,
            targetDistinctId: 'd1',
            sources: [{ distinctId: 'anon-1', eventUuid: 'source-event-uuid' }],
            eventSet: {},
            eventSetOnce: {},
            opId: 'op-id',
            allowIdentifiedSources: false,
            moveLimit: 0,
            createdAtMs: 3_600_000,
            creatorEventUuid: 'event-uuid',
        })

        expect(result.results[0].outcome).toBe('unknown')
    })

    // The identity service rejects batches above 250, so the wrappers must
    // chunk — without this, a large-batch prefetch degrades to a silent
    // no-op on exactly the batches it exists for.
    it.each([
        [
            'getPersonsByDistinctIds',
            false,
            async (ops: PersonhogIdentityOperations, keys: DistinctIdKey[]): Promise<(string | null)[]> =>
                (await ops.getPersonsByDistinctIds(keys)).map((result) => result.person?.id ?? null),
        ],
        [
            'getPersonIdsByDistinctIds',
            true,
            async (ops: PersonhogIdentityOperations, keys: DistinctIdKey[]): Promise<(string | null)[]> =>
                (await ops.getPersonIdsByDistinctIds(keys)).map((result) => result.personId),
        ],
    ])('%s chunks resolve requests to the service batch cap', async (_method, idsOnly, resolveIds) => {
        const handler = jest.fn((req: GetPersonsByDistinctIdsRequest) => ({
            results: req.keys.map((key) => ({
                teamId: key.teamId,
                distinctId: key.distinctId,
                person: key.distinctId === 'd0' ? { id: 9007199254740993n, teamId: key.teamId } : undefined,
            })),
        }))
        const ops = makeOps({ getPersonsByDistinctIds: handler })

        const keys = Array.from({ length: 251 }, (_, i) => ({ teamId: 1, distinctId: `d${i}` }))
        const ids = await resolveIds(ops, keys)

        expect(handler).toHaveBeenCalledTimes(2)
        expect(handler.mock.calls.map(([req]) => [req.keys.length, req.idsOnly])).toEqual([
            [250, idsOnly],
            [1, idsOnly],
        ])
        expect(ids).toHaveLength(251)
        expect(ids.slice(0, 2)).toEqual(['9007199254740993', null])
    })

    it('chunks expansion requests to the service batch cap', async () => {
        const handler = jest.fn((req: GetDistinctIdsForPersonsRequest) => ({
            personDistinctIds: req.personIds.map((id) => ({
                personId: id,
                distinctIds: [{ distinctId: `d-${id}`, version: undefined }],
            })),
        }))
        const ops = makeOps({ getDistinctIdsForPersons: handler })

        const ids = Array.from({ length: 251 }, (_, i) => String(i + 1))
        const byPerson = await ops.getDistinctIdsForPersons(1, ids)

        expect(handler).toHaveBeenCalledTimes(2)
        expect(Object.keys(byPerson)).toHaveLength(251)
    })

    it('decodes each batch get-or-create entry: created, found, refused, oversized, uncoded, empty', async () => {
        const person = {
            id: 7n,
            uuid: 'uuid-7',
            teamId: 1n,
            properties: new TextEncoder().encode('{"k":1}'),
            createdAt: 3_600_000n,
            version: 1n,
            isIdentified: false,
        }
        const handler = jest.fn((_req: GetOrCreatePersonsByDistinctIdsRequest) => ({
            results: [
                { teamId: 1n, distinctId: 'created', person, created: true },
                { teamId: 1n, distinctId: 'found', person, created: false },
                { teamId: 1n, distinctId: 'refused', created: false, error: 'Aborted: concurrent identity operation' },
                { teamId: 1n, distinctId: 'oversized', created: false, error: 'InvalidArgument: over the size limit' },
                { teamId: 1n, distinctId: 'uncoded', created: false, error: 'connection reset' },
                { teamId: 1n, distinctId: 'empty', created: false },
            ],
        }))
        const ops = makeOps({ getOrCreatePersonsByDistinctIds: handler })

        const entries = ['created', 'found', 'refused', 'oversized', 'uncoded', 'empty'].map((distinctId) => ({
            teamId: 1,
            distinctId,
            eventName: '$pageview',
            createdAtMs: 0,
        }))
        const results = await ops.getOrCreatePersonsByDistinctIds(entries, 'tag')

        expect(handler.mock.calls[0][0].entries.map((e) => e.distinctId)).toEqual(entries.map((e) => e.distinctId))
        expect(results[0]).toMatchObject({
            distinctId: 'created',
            outcome: { created: true, person: { properties: { k: 1 } } },
        })
        expect(results[1]).toMatchObject({ distinctId: 'found', outcome: { created: false, person: { id: '7' } } })
        expect(results[2].error).toBeInstanceOf(ConnectError)
        expect((results[2].error as ConnectError).code).toBe(Code.Aborted)
        expect(results[3].error).toBeInstanceOf(PersonPropertiesSizeViolationError)
        expect(results[4].error).toMatchObject({ code: Code.Unknown, rawMessage: 'connection reset' })
        expect(results[5].error?.message).toContain('returned no person for team 1 distinct_id empty')
    })
})
