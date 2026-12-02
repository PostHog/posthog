// Serial e2e: the persons store against the real PersonHog services (identity, leader-mode router, leader,
// writer), not a model, so this catches contract drift a Jest mock cannot: proto encoding, uuid derivation,
// the merge saga's verdict vocabulary, and the identity repointing a merge leaves behind.
import { Code, ConnectError } from '@connectrpc/connect'
import { DateTime } from 'luxon'

import { defaultConfig } from '~/common/config/config'
import { PersonHogPersonWriteRepository } from '~/common/personhog/personhog-person-write-repository'
import { PostgresUse } from '~/common/utils/db/postgres'
import { UUIDT } from '~/common/utils/utils'
import { MergeMode, createDefaultSyncMergeMode } from '~/ingestion/common/persons/person-merge-types'
import { extractEventOps } from '~/ingestion/common/persons/person-update'
import { uuidFromDistinctId } from '~/ingestion/common/persons/person-uuid'
import { PersonhogPersonsStore } from '~/ingestion/common/persons/personhog-persons-store'
import { MergePersonsResult } from '~/ingestion/common/persons/persons-store'
import { InternalPerson } from '~/types'

import { waitForExpect } from '../../helpers/expectations'
import { IngestionTestInfra, createIngestionTestInfra } from '../../helpers/ingestion-e2e'
import { PersonhogTestStores, createPersonhogTestStores } from '../../helpers/personhog-persons'
import { PersonhogTestStack, startPersonhogTestStack } from '../../helpers/personhog-stack'
import { createOrganization, createTeam } from '../../helpers/sql'

jest.setTimeout(300_000)

describe('PersonhogPersonsStore against the PersonHog services', () => {
    let stack: PersonhogTestStack
    let infra: IngestionTestInfra
    let stores: PersonhogTestStores
    let store: PersonhogPersonsStore
    let teamId: number
    let batchId = 0

    const ops = (properties: Record<string, unknown>, event = '$set') =>
        extractEventOps({
            event,
            distinct_id: 'e2e',
            properties,
            team_id: teamId,
            uuid: new UUIDT().toString(),
            ip: null,
            now: new Date().toISOString(),
            site_url: '',
        } as any)

    const create = async (
        distinctId: string,
        properties: Record<string, unknown> = {},
        options: { extraDistinctIds?: string[]; isIdentified?: boolean; through?: PersonhogPersonsStore } = {}
    ): Promise<InternalPerson> => {
        const result = await (options.through ?? store).createPerson(
            DateTime.utc(),
            properties,
            teamId,
            null,
            options.isIdentified ?? false,
            uuidFromDistinctId(teamId, distinctId),
            { distinctId },
            options.extraDistinctIds?.map((extra) => ({ distinctId: extra })),
            undefined,
            batchId
        )
        if (!result.success) {
            throw new Error('creation failed')
        }
        return result.person
    }

    const runMerge = async (
        targetDistinctId: string,
        sourceDistinctIds: string[],
        opts: {
            allowIdentifiedSources?: boolean
            mergeMode?: MergeMode
            eventUuid?: string
            sourceEventUuids?: string[]
            set?: Record<string, unknown>
        } = {}
    ): Promise<{ result: MergePersonsResult; mergeOps: ReturnType<typeof ops> }> => {
        const mergeOps = ops({ $set: opts.set ?? {} }, '$identify')
        const result = await store.mergePersons(
            {
                teamId,
                targetDistinctId,
                sources: sourceDistinctIds.map((distinctId, i) => ({
                    distinctId,
                    eventUuid: opts.sourceEventUuids?.[i] ?? new UUIDT().toString(),
                })),
                eventOps: mergeOps,
                eventUuid: opts.eventUuid ?? new UUIDT().toString(),
                allowIdentifiedSources: opts.allowIdentifiedSources ?? false,
                mergeMode: opts.mergeMode ?? createDefaultSyncMergeMode(),
                createdAtMs: Date.now(),
            },
            batchId
        )
        await result.kafkaAck
        return { result, mergeOps }
    }

    /** The property update the processor runs after a merge when the store asks for it. */
    const applyMergeFollowUp = async (
        result: MergePersonsResult,
        mergeOps: ReturnType<typeof ops>,
        targetDistinctId: string
    ): Promise<void> => {
        if ((result.survivorNeedsUpdate ?? true) && result.survivor) {
            await store.applyEventOps(result.survivor, mergeOps, targetDistinctId, batchId)
        }
    }

    const endBatch = async (...flushed: PersonhogPersonsStore[]): Promise<void> => {
        for (const each of flushed.length > 0 ? flushed : [store]) {
            await each.flush()
            each.releaseBatch(batchId)
        }
        batchId += 1
    }

    /** What PersonHog resolves the distinct id to, read by a store with nothing cached. */
    const readFresh = (distinctId: string): Promise<InternalPerson | null> =>
        stores.openStore().fetchForUpdate(teamId, distinctId, 0)

    /** Waits for the writer to bring the row behind the distinct id in the persons tables to the expected state. */
    const expectDurableRow = (
        distinctId: string,
        expected: { uuid: string; properties?: Record<string, unknown>; absentProperties?: string[] }
    ): Promise<void> =>
        waitForExpect(async () => {
            const { rows } = await infra.postgres.query<{ uuid: string; properties: Record<string, unknown> }>(
                PostgresUse.PERSONS_WRITE,
                `SELECT p.uuid, p.properties
                   FROM posthog_persondistinctid d
                   JOIN posthog_person p ON p.id = d.person_id AND p.team_id = d.team_id
                  WHERE d.team_id = $1 AND d.distinct_id = $2 AND p.is_deleted = false`,
                [teamId, distinctId],
                'personhog-persons-store-durable-row'
            )
            expect(rows).toHaveLength(1)
            expect(rows[0].uuid).toBe(expected.uuid)
            if (expected.properties) {
                expect(rows[0].properties).toMatchObject(expected.properties)
            }
            for (const key of expected.absentProperties ?? []) {
                expect(rows[0].properties).not.toHaveProperty(key)
            }
        })

    beforeAll(async () => {
        stack = await startPersonhogTestStack({
            personsDatabaseUrl: defaultConfig.PERSONS_DATABASE_URL,
            kafkaHosts: defaultConfig.KAFKA_HOSTS,
        })
        infra = await createIngestionTestInfra()
        const organizationId = await createOrganization(infra.postgres)
        teamId = await createTeam(infra.postgres, organizationId)
        stores = createPersonhogTestStores({ ...infra.config, ...stack.config })
    })

    afterAll(async () => {
        try {
            stores?.close()
            await infra?.close()
        } finally {
            await stack?.stop()
        }
    })

    beforeEach(() => {
        batchId += 1
        store = stores.openStore()
    })

    beforeEach(() => {
        stack.assertRunning()
    })

    afterEach(() => {
        jest.restoreAllMocks()
    })

    describe('a create whose first call fails', () => {
        /**
         * Fails the first create of the distinct id. With `after`, identity commits the person first and the failure
         * follows, which leaves the person without its properties: what a cancellation between the stub commit and
         * the property push leaves.
         */
        const failFirstCreate = (distinctId: string, failure: () => Error, after = false): void => {
            const real = PersonHogPersonWriteRepository.prototype.getOrCreatePersonByDistinctId
            let failed = false
            jest.spyOn(PersonHogPersonWriteRepository.prototype, 'getOrCreatePersonByDistinctId').mockImplementation(
                async function (this: PersonHogPersonWriteRepository, entry, callerTag) {
                    if (failed || entry.distinctId !== distinctId) {
                        return real.call(this, entry, callerTag)
                    }
                    failed = true
                    if (after) {
                        await real.call(this, { ...entry, setProperties: {}, setOnceProperties: {} }, callerTag)
                    }
                    throw failure()
                }
            )
        }

        /**
         * The caller's retry of the event that failed. A create that finds the person already there applies
         * nothing, so the caller applies the event's properties as an update, as the property service does.
         */
        const retryCreate = async (
            distinctId: string,
            set: Record<string, unknown>,
            operation: '$set' | '$set_once' = '$set'
        ): Promise<boolean> => {
            const result = await store.createPerson(
                DateTime.utc(),
                set,
                teamId,
                null,
                false,
                uuidFromDistinctId(teamId, distinctId),
                { distinctId },
                undefined,
                undefined,
                batchId
            )
            if (!result.success) {
                throw new Error('creation failed')
            }
            if (!result.created) {
                await store.applyEventOps(result.person, ops({ [operation]: set }), distinctId, batchId)
            }
            return result.created
        }

        const retriableUnavailable = (): Error =>
            Object.assign(new ConnectError('Server at capacity', Code.Unavailable), { isRetriable: true })

        it.each([
            ['refused before identity committed', false, retriableUnavailable],
            ['cancelled after identity committed', true, () => new ConnectError('canceled', Code.Canceled)],
        ])('%s, still lands the person and its creation properties on the retry', async (_name, after, failure) => {
            const distinctId = `create-${after ? 'cancelled' : 'refused'}`
            failFirstCreate(distinctId, failure, after)

            await expect(create(distinctId, { plan: 'free' })).rejects.toThrow()
            // After identity committed, the retry finds the person; before, it creates it.
            expect(await retryCreate(distinctId, { plan: 'free' })).toBe(!after)
            await endBatch()

            const person = await store.fetchForUpdate(teamId, distinctId, batchId)
            await store.applyEventOps(person!, ops({ $set: { visits: 2 } }, '$pageview'), distinctId, batchId)
            await endBatch()

            expect((await readFresh(distinctId))?.properties).toMatchObject({ plan: 'free', visits: 2 })
            await expectDurableRow(distinctId, {
                uuid: uuidFromDistinctId(teamId, distinctId),
                properties: { plan: 'free', visits: 2 },
            })
        })

        it('a set-once right behind a create that failed after identity committed yields to the creation value', async () => {
            const distinctId = 'create-order'
            failFirstCreate(distinctId, () => new ConnectError('canceled', Code.Canceled), true)

            await expect(create(distinctId, { plan: 'free' })).rejects.toThrow()
            // Both values are set-once, so the one applied first wins.
            expect(await retryCreate(distinctId, { plan: 'free' }, '$set_once')).toBe(false)
            const person = await store.fetchForUpdate(teamId, distinctId, batchId)
            await store.applyEventOps(person!, ops({ $set_once: { plan: 'pro' } }), distinctId, batchId)
            await endBatch()

            expect((await readFresh(distinctId))?.properties).toMatchObject({ plan: 'free' })
        })
    })

    it('creation and updates read back through both read paths', async () => {
        const distinctId = 'reader'
        await create(distinctId, { plan: 'free', level: 1 })
        const person = await store.fetchForUpdate(teamId, distinctId, batchId)
        expect(person).not.toBeNull()
        const [afterSet] = await store.applyEventOps(
            person!,
            ops({ $set: { plan: 'pro', level: 3 } }),
            distinctId,
            batchId
        )
        // $set_once must not beat the standing value and $unset must land; chained on the returned person, as
        // the processor chains events.
        await store.applyEventOps(
            afterSet,
            ops({ $set_once: { plan: 'ignored', fresh: 'kept' }, $unset: ['level'] }),
            distinctId,
            batchId
        )
        await endBatch()

        // The durable row shows the writer applied the batch; the reads after it come from identity and the leader.
        await expectDurableRow(distinctId, {
            uuid: uuidFromDistinctId(teamId, distinctId),
            properties: { plan: 'pro', fresh: 'kept' },
            absentProperties: ['level'],
        })
        const checked = await store.fetchForChecking(teamId, distinctId, batchId)
        expect(checked?.uuid).toBe(uuidFromDistinctId(teamId, distinctId))
        const reread = await store.fetchForUpdate(teamId, distinctId, batchId)
        expect(reread?.uuid).toBe(uuidFromDistinctId(teamId, distinctId))
        expect(reread?.properties).toEqual({ plan: 'pro', fresh: 'kept' })
    })

    it('a merge of two unseen ids births the person with both', async () => {
        const { result, mergeOps } = await runMerge('birth-target', ['birth-source'], { set: { born: 'yes' } })

        expect(result.results[0]?.outcome).toBe('attached')
        expect(result.survivor?.uuid).toBe(uuidFromDistinctId(teamId, 'birth-target'))
        await applyMergeFollowUp(result, mergeOps, 'birth-target')
        await endBatch()

        const viaSource = await readFresh('birth-source')
        expect(viaSource?.uuid).toBe(uuidFromDistinctId(teamId, 'birth-target'))
        expect(viaSource?.properties).toMatchObject({ born: 'yes' })
        await expectDurableRow('birth-source', {
            uuid: uuidFromDistinctId(teamId, 'birth-target'),
            properties: { born: 'yes' },
        })
    })

    it('an unseen target attaches to the one existing person', async () => {
        await create('attach-source', { origin: 'source' })

        const { result, mergeOps } = await runMerge('attach-target', ['attach-source'])

        // The saga establishes the unresolved target on the existing person first, so by execution both ids
        // share one person.
        expect(result.results[0]?.outcome).toBe('noop_same_person')
        expect(result.survivor?.uuid).toBe(uuidFromDistinctId(teamId, 'attach-source'))
        await applyMergeFollowUp(result, mergeOps, 'attach-target')
        await endBatch()

        expect((await readFresh('attach-target'))?.uuid).toBe(uuidFromDistinctId(teamId, 'attach-source'))
        await expectDurableRow('attach-target', {
            uuid: uuidFromDistinctId(teamId, 'attach-source'),
            properties: { origin: 'source' },
        })
    })

    it('a merge of two ids already on one person answers noop', async () => {
        await create('same-target', {}, { extraDistinctIds: ['same-source'] })

        const { result } = await runMerge('same-target', ['same-source'])

        expect(result.results[0]?.outcome).toBe('noop_same_person')
        expect(result.survivor?.uuid).toBe(uuidFromDistinctId(teamId, 'same-target'))
    })

    it.each([
        [false, 'skipped_already_identified'],
        [true, 'merged'],
    ])('an identified source with allowIdentifiedSources=%p answers %s', async (allowIdentifiedSources, expected) => {
        const target = `ident-${allowIdentifiedSources}-target`
        const source = `ident-${allowIdentifiedSources}-source`
        await create(target)
        await create(source, {}, { isIdentified: true })

        const { result, mergeOps } = await runMerge(target, [source], { allowIdentifiedSources })

        expect(result.results[0]?.outcome).toBe(expected)
        await applyMergeFollowUp(result, mergeOps, target)
        await endBatch()
        const survivorOfSource = expected === 'merged' ? target : source
        expect((await readFresh(source))?.uuid).toBe(uuidFromDistinctId(teamId, survivorOfSource))
    })

    it('a two-source fold settles every verdict', async () => {
        await create('fold-target', { origin: 'target' })
        await create('fold-first', { fromFirst: 'yes' })
        await create('fold-second', { fromSecond: 'yes' })

        const { result, mergeOps } = await runMerge('fold-target', ['fold-first', 'fold-second'], {
            set: { folded: 'yes' },
        })

        expect(result.foldAborted).toBeUndefined()
        expect(result.results.map((source) => source.outcome)).toEqual(['merged', 'merged'])
        expect(result.survivor?.uuid).toBe(uuidFromDistinctId(teamId, 'fold-target'))
        await applyMergeFollowUp(result, mergeOps, 'fold-target')
        await endBatch()

        const viaFirst = await readFresh('fold-first')
        expect(viaFirst?.uuid).toBe(uuidFromDistinctId(teamId, 'fold-target'))
        expect(viaFirst?.properties).toMatchObject({
            origin: 'target',
            fromFirst: 'yes',
            fromSecond: 'yes',
            folded: 'yes',
        })
    })

    it('a replayed merge answers its recorded verdict and leaves the merged pair on the target', async () => {
        await create('replay-target')
        await create('replay-source')
        const eventUuid = new UUIDT().toString()
        const sourceEventUuids = [new UUIDT().toString()]
        const { result: firstRun, mergeOps } = await runMerge('replay-target', ['replay-source'], {
            eventUuid,
            sourceEventUuids,
        })
        expect(firstRun.results[0]?.outcome).toBe('merged')
        await applyMergeFollowUp(firstRun, mergeOps, 'replay-target')
        await endBatch()

        // A redelivery of the same event: the saga replays the verdict recorded for the op id.
        store = stores.openStore()
        const { result: replay } = await runMerge('replay-target', ['replay-source'], { eventUuid, sourceEventUuids })

        expect(replay.results[0]?.outcome).toBe('merged')
        expect(replay.survivor?.uuid).toBe(uuidFromDistinctId(teamId, 'replay-target'))
        expect((await readFresh('replay-source'))?.uuid).toBe(uuidFromDistinctId(teamId, 'replay-target'))
        expect((await readFresh('replay-target'))?.uuid).toBe(uuidFromDistinctId(teamId, 'replay-target'))
    })

    it('an over-limit source skips the merge in LIMIT mode', async () => {
        await create('limit-target')
        await create('limit-source', {}, { extraDistinctIds: ['limit-source-extra'] })

        const { result } = await runMerge('limit-target', ['limit-source'], { mergeMode: { type: 'LIMIT', limit: 1 } })

        expect(result.results[0]?.outcome).toBe('skipped_move_limit')
        await endBatch()
        expect((await readFresh('limit-source'))?.uuid).toBe(uuidFromDistinctId(teamId, 'limit-source'))
        expect((await readFresh('limit-source-extra'))?.uuid).toBe(uuidFromDistinctId(teamId, 'limit-source'))
    })

    it('a single-source merge settles on the target', async () => {
        await create('merge-target', { origin: 'target' })
        await create('merge-source', { origin: 'source' })

        const { result } = await runMerge('merge-target', ['merge-source'])

        expect(result.survivor?.uuid).toBe(uuidFromDistinctId(teamId, 'merge-target'))
        expect(result.results[0]?.outcome).toBe('merged')
    })

    it('updates and a merge interleaved in one batch all settle on the survivor', async () => {
        await create('weave-target', { shared: 'target', origin: 'target' })
        await create('weave-source', { shared: 'source', extra: 'source' })

        // A buffered update on the source before the merge: the store drains the lane to the leader before the
        // saga runs, so it reaches the survivor and `shared` still settles to the target's value.
        const sourcePerson = await store.fetchForUpdate(teamId, 'weave-source', batchId)
        await store.applyEventOps(
            sourcePerson!,
            ops({ $set: { updated: 'pre-merge', shared: 'source-buffered' } }),
            'weave-source',
            batchId
        )

        const { result, mergeOps } = await runMerge('weave-target', ['weave-source'], { set: { mergedBy: 'event' } })
        expect(result.results[0]?.outcome).toBe('merged')
        await applyMergeFollowUp(result, mergeOps, 'weave-target')

        // A post-merge update addressed by the merged-away id, still in the same batch.
        const viaOldId = await store.fetchForUpdate(teamId, 'weave-source', batchId)
        expect(viaOldId?.uuid).toBe(uuidFromDistinctId(teamId, 'weave-target'))
        await store.applyEventOps(viaOldId!, ops({ $set: { postMerge: 'yes' } }), 'weave-source', batchId)
        await endBatch()

        const expected = {
            shared: 'target',
            origin: 'target',
            extra: 'source',
            updated: 'pre-merge',
            mergedBy: 'event',
            postMerge: 'yes',
        }
        expect((await readFresh('weave-target'))?.properties).toMatchObject(expected)
        await expectDurableRow('weave-source', {
            uuid: uuidFromDistinctId(teamId, 'weave-target'),
            properties: expected,
        })
    })

    it.each([['before'], ['after']])(
        "another pod's pending update to a merged-away id lands on the survivor when flushed %s the merge's own update",
        async (order) => {
            const target = `pods-${order}-target`
            const source = `pods-${order}-source`
            await create(target, { origin: 'target' })
            await create(source, { origin: 'source', extra: 'source' })

            // The other pod reads the source and holds an update to it, with a newer last-seen, while this pod
            // merges the source away. Its flush is redirected to the survivor.
            const other = stores.openStore()
            const held = await other.fetchForUpdate(teamId, source, batchId)
            expect(held?.uuid).toBe(uuidFromDistinctId(teamId, source))
            const otherOps = ops({ $set: { fromOtherPod: 'yes' } })
            otherOps.lastSeenAtMs = DateTime.utc().plus({ hours: 1 }).startOf('hour').toMillis()
            await other.applyEventOps(held!, otherOps, source, batchId)

            const { result, mergeOps } = await runMerge(target, [source], { set: { mergedBy: 'this pod' } })
            expect(result.results[0]?.outcome).toBe('merged')
            await applyMergeFollowUp(result, mergeOps, target)
            await endBatch(...(order === 'before' ? [other, store] : [store, other]))

            const survivor = await readFresh(target)
            expect(survivor?.properties).toMatchObject({
                origin: 'target',
                extra: 'source',
                mergedBy: 'this pod',
                fromOtherPod: 'yes',
            })
            expect(survivor?.last_seen_at?.toMillis()).toBe(otherOps.lastSeenAtMs)
        }
    )

    it('a merged-away id reads the survivor', async () => {
        await create('heal-target')
        await create('heal-source')
        await runMerge('heal-target', ['heal-source'])
        await endBatch()

        // Nothing is cached for either id, so this read resolves through identity, whose mappings the saga repointed.
        expect((await readFresh('heal-source'))?.uuid).toBe(uuidFromDistinctId(teamId, 'heal-target'))
    })
})
