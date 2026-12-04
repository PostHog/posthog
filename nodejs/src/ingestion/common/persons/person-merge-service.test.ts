import { Code, ConnectError } from '@connectrpc/connect'
import { DateTime } from 'luxon'

import { MergeSagaSourceOutcome } from '~/common/personhog/identity'
import { PersonClaimedByLifecycleOpError } from '~/common/persons/repositories/person-repository'
import { parseJSON } from '~/common/utils/json-parse'
import { defaultRetryConfig } from '~/common/utils/retries'
import { IngestionWarningLimiter } from '~/common/utils/token-bucket'
import { ingestionWarningCounter } from '~/ingestion/common/ingestion-warnings'
import { PluginEvent } from '~/plugin-scaffold'
import { InternalPerson, Team } from '~/types'

import { MergeFoldPlan } from './person-merge-fold'
import {
    PersonMergeService,
    mergeClaimDroppedCounter,
    mergeFinalFailuresCounter,
    mergeFoldFallbackCounter,
    mergeNotAppliedRetriesCounter,
    mergeResponseMismatchCounter,
    mergeSettledFailureCounter,
    mergeUnavailableRetriesCounter,
    mergeUnsettledCounter,
} from './person-merge-service'
import {
    PersonMergeCallFailedError,
    PersonMergeLimitExceededError,
    PersonMergeNotAppliedError,
    PersonMergeResponseMismatchError,
} from './person-merge-types'
import { MergePersonsResult, PersonBatch } from './person-session'
import { extractEventOps } from './person-update'

const counterTotal = async (counter: { get: () => Promise<{ values: { value: number }[] }> }): Promise<number> =>
    (await counter.get()).values.reduce((sum, entry) => sum + entry.value, 0)

describe('PersonMergeService store-owned merges', () => {
    const timestamp = DateTime.fromMillis(3_600_000, { zone: 'utc' })

    const survivor: InternalPerson = {
        id: '7',
        uuid: 'person-uuid',
        team_id: 1,
        properties: { plan: 'merged' },
        created_at: timestamp,
        version: 5,
        is_user_id: null,
        is_identified: true,
        last_seen_at: null,
    }

    let store: {
        merge: jest.Mock
    }
    let outputs: { queueMessages: jest.Mock }

    const makeService = (
        eventName = '$identify',
        mergeFoldPlan?: MergeFoldPlan,
        identityEmitsMergeWarnings = false,
        mergeResendWaitMs = 0,
        eventTimestamp = timestamp
    ) => {
        const event = {
            event: eventName,
            uuid: 'event-uuid',
            distinct_id: 'd1',
            team_id: 1,
            properties: {
                $anon_distinct_id: 'anon-1',
                alias: 'anon-1',
                $set: { plan: 'pro' },
                $set_once: { first: 'x' },
            },
        } as unknown as PluginEvent
        return new PersonMergeService({
            event,
            team: { id: 1 } as Team,
            distinctId: 'd1',
            timestamp: eventTimestamp,
            outputs: outputs as never,
            batch: store as unknown as PersonBatch,
            ops: extractEventOps(event),
            mergeFoldPlan,
            identityEmitsMergeWarnings,
            mergeResendWaitMs,
        })
    }

    const result = (outcome: MergeSagaSourceOutcome): MergePersonsResult => ({
        survivor,
        results: [{ sourceDistinctId: 'anon-1', outcome, sourcePersonId: null, settled: true }],
        identityAnswered: true,
    })

    beforeEach(() => {
        defaultRetryConfig.RETRY_INTERVAL_DEFAULT = 0
        // The warning limiter is module-global; a leftover bucket would let
        // one test's emission suppress another's.
        IngestionWarningLimiter.storage.buckets.clear()
        store = {
            merge: jest.fn().mockResolvedValue(result('merged')),
        }
        outputs = { queueMessages: jest.fn().mockResolvedValue(undefined) }
    })

    it('passes a pre-epoch event timestamp through unchanged', async () => {
        // Events stamped before 1970 exist; the store applies the range the saga accepts.
        const service = makeService('$identify', undefined, false, 0, DateTime.fromMillis(-86_400_000, { zone: 'utc' }))
        await service.merge('anon-1')

        expect(store.merge).toHaveBeenCalledWith(expect.objectContaining({ createdAtMs: -86_400_000 }))
    })

    it('sends the store one request carrying the event identity and policy', async () => {
        const service = makeService()
        const mergeResult = await service.merge('anon-1')

        expect(store.merge).toHaveBeenCalledWith(
            expect.objectContaining({
                teamId: 1,
                targetDistinctId: 'd1',
                sources: [{ distinctId: 'anon-1', eventUuid: 'event-uuid' }],
                eventUuid: 'event-uuid',
                allowIdentifiedSources: false,
                createdAtMs: 3_600_000,
                eventOps: expect.objectContaining({
                    set: { plan: 'pro' },
                    setOnce: { first: 'x' },
                    eventName: '$identify',
                }),
            })
        )
        expect(mergeResult.success && mergeResult.person?.version).toBe(5)
    })

    it.each([
        ['merged', true, true],
        ['attached', true, true],
        ['noop_same_person', true, true],
        ['skipped_already_identified', true, true],
        ['skipped_conflict', true, false],
        ['error', true, false],
        ['noop_same_person', false, false],
    ] as const)(
        'a %s verdict answered by identity=%s reports the event ops delivered=%s',
        async (outcome, identityAnswered, delivered) => {
            store.merge.mockResolvedValue({ ...result(outcome), identityAnswered })

            const mergeResult = await makeService().merge('anon-1')

            expect(mergeResult).toMatchObject({ success: true, eventOpsDelivered: delivered })
        }
    )

    it('a settled merge failure acks with a signal rather than stalling the partition', async () => {
        store.merge.mockResolvedValue(result('error'))
        const service = makeService()

        const mergeResult = await service.merge('anon-1')

        // The verdict is recorded against the op id and replayed for the
        // retention window, so failing the batch would stall the partition
        // instead of healing. The warning is what keeps the lost merge findable.
        expect(mergeResult.success).toBe(true)
        const warned = outputs.queueMessages.mock.calls
            .flat(3)
            .filter((entry: any) => entry?.value)
            .map((entry: any) => parseJSON(Buffer.from(entry.value).toString()).type)
        expect(warned).toContain('merge_settled_failure')
    })

    it('attributes a multi-result answer to its own source', async () => {
        // A single-source call cannot legitimately receive two results.
        // Decoding is keyed by source rather than position, so an anomalous
        // answer reads this source's own verdict and stays inert.
        store.merge.mockResolvedValue({
            survivor,
            results: [
                { sourceDistinctId: 'anon-9', outcome: 'skipped_already_identified' },
                { sourceDistinctId: 'anon-1', outcome: 'merged' },
            ],
        })
        const service = makeService()

        const mergeResult = await service.merge('anon-1')

        expect(mergeResult.success && mergeResult.person).toBe(survivor)
        // Our source merged; the sibling did not. Reading the first result
        // rather than this source's would warn about an identified source we
        // never asked about.
        const warned = outputs.queueMessages.mock.calls
            .flat(3)
            .filter((entry: any) => entry?.value)
            .map((entry: any) => parseJSON(Buffer.from(entry.value).toString()).type)
        expect(warned).not.toContain('cannot_merge_already_identified')
    })

    it('$merge_dangerously legally merges identified sources', async () => {
        const service = makeService('$merge_dangerously')
        await service.merge('anon-1')
        expect(store.merge.mock.calls[0][0].allowIdentifiedSources).toBe(true)
    })

    it('a merge call failure retries, then acks with the settled-failure warning', async () => {
        store.merge.mockRejectedValue(
            new PersonMergeCallFailedError('personhog merge call failed with no verdict', new Error('transport'))
        )
        const service = makeService()

        const result = await service.merge('anon-1')
        expect(result.success).toBe(true)
        expect(store.merge.mock.calls.length).toBeGreaterThan(1)
        // Postgres gives this loss up silently; the warning is the one
        // deliberate step above parity, so the customer can see it.
        const warned = outputs.queueMessages.mock.calls
            .flat(3)
            .filter((entry: any) => entry?.value)
            .map((entry: any) => parseJSON(Buffer.from(entry.value).toString()).type)
        expect(warned).toContain('merge_settled_failure')
    })

    describe('a merge refused before it ran', () => {
        const refused = (): Error =>
            new PersonMergeNotAppliedError('refused before it ran', 'load_shed', new Error('shed'))
        const warningTypes = (): string[] =>
            outputs.queueMessages.mock.calls
                .flat(3)
                .filter((entry: any) => entry?.value)
                .map((entry: any) => parseJSON(Buffer.from(entry.value).toString()).type)
        const outcomes = async (): Promise<Record<string, number>> =>
            Object.fromEntries(
                (await mergeNotAppliedRetriesCounter.get()).values.map((entry) => [entry.labels.outcome, entry.value])
            )

        beforeEach(() => {
            mergeNotAppliedRetriesCounter.reset()
            jest.useFakeTimers()
        })

        afterEach(() => {
            jest.useRealTimers()
        })

        it('is re-sent past the bounded retries and keeps them once capacity returns', async () => {
            const finalBefore = await counterTotal(mergeFinalFailuresCounter)
            for (let i = 0; i < 5; i++) {
                store.merge.mockRejectedValueOnce(refused())
            }
            // The first accepted call answers unsettled: without its own bounded
            // retries the merge would drop with the race warning instead of settling.
            store.merge.mockResolvedValueOnce({
                survivor,
                results: [{ sourceDistinctId: 'anon-1', outcome: 'skipped_conflict' as const, settled: false }],
            })
            const service = makeService('$identify', undefined, false, 5_000)

            const merging = service.merge('anon-1')
            await jest.advanceTimersByTimeAsync(5_000)
            const mergeResult = await merging

            expect(mergeResult).toMatchObject({ success: true, person: survivor })
            expect(store.merge).toHaveBeenCalledTimes(7)
            expect(warningTypes()).toEqual([])
            expect(await counterTotal(mergeFinalFailuresCounter)).toBe(finalBefore)
            expect(await outcomes()).toEqual({ recovered: 1 })
        })

        it('escalates to the pipeline retry when the budget runs out, never settling', async () => {
            const finalBefore = await counterTotal(mergeFinalFailuresCounter)
            store.merge.mockRejectedValue(refused())
            const service = makeService('$identify', undefined, false, 1_000)

            const settled = service.merge('anon-1').catch((error) => error)
            await jest.advanceTimersByTimeAsync(10_000)
            const error = await settled

            expect(error).toBeInstanceOf(PersonMergeNotAppliedError)
            expect(error.isRetriable).toBe(true)
            expect(store.merge.mock.calls.length).toBeGreaterThan(4)
            expect(warningTypes()).not.toContain('merge_settled_failure')
            expect(await counterTotal(mergeFinalFailuresCounter)).toBe(finalBefore)
            expect(await outcomes()).toEqual({ escalated: 1 })
        })

        it('shares one budget across the batch, so a later merge escalates at once when it is spent', async () => {
            // Merges for one distinct id run serially within a batch; a fresh
            // budget per event would add up past the consumer stall threshold.
            store.merge.mockRejectedValue(refused())
            const first = makeService('$identify', undefined, false, 1_000)
                .merge('anon-1')
                .catch((e) => e)
            await jest.advanceTimersByTimeAsync(10_000)
            await first
            store.merge.mockClear()

            const second = makeService('$identify', undefined, false, 1_000)
                .merge('anon-1')
                .catch((e) => e)
            await jest.advanceTimersByTimeAsync(10)
            const error = await second

            expect(error).toBeInstanceOf(PersonMergeNotAppliedError)
            expect(error.isRetriable).toBe(true)
            expect(store.merge).toHaveBeenCalledTimes(3)
            // The second merge never waited, so it is not a second escalation.
            expect(await outcomes()).toEqual({ escalated: 1 })
        })

        it('an accepted re-send that then fails settles as before, counted apart from recovered', async () => {
            for (let i = 0; i < 3; i++) {
                store.merge.mockRejectedValueOnce(refused())
            }
            store.merge.mockRejectedValue(
                new PersonMergeCallFailedError('personhog merge call failed with no verdict', new Error('transport'))
            )
            const service = makeService('$identify', undefined, false, 5_000)

            const merging = service.merge('anon-1')
            await jest.advanceTimersByTimeAsync(5_000)
            const result = await merging

            expect(result.success).toBe(true)
            expect(warningTypes()).toContain('merge_settled_failure')
            expect(await outcomes()).toEqual({ accepted_failed: 1 })
        })
    })

    describe('a merge call that fails with the leader unavailable', () => {
        const leaderUnavailable = (): Error =>
            new PersonMergeCallFailedError(
                'personhog merge call failed with no verdict',
                new ConnectError(
                    'leader refused the write precondition (handoff or ownership); retries exhausted',
                    Code.Unavailable
                )
            )
        const warningTypes = (): string[] =>
            outputs.queueMessages.mock.calls
                .flat(3)
                .filter((entry: any) => entry?.value)
                .map((entry: any) => parseJSON(Buffer.from(entry.value).toString()).type)
        const outcomes = async (): Promise<Record<string, number>> =>
            Object.fromEntries(
                (await mergeUnavailableRetriesCounter.get()).values.map((entry) => [entry.labels.outcome, entry.value])
            )

        beforeEach(() => {
            mergeUnavailableRetriesCounter.reset()
            mergeNotAppliedRetriesCounter.reset()
            jest.useFakeTimers()
        })

        afterEach(() => {
            jest.useRealTimers()
        })

        it('is re-sent past the bounded retries until the leader answers', async () => {
            const finalBefore = await counterTotal(mergeFinalFailuresCounter)
            for (let i = 0; i < 5; i++) {
                store.merge.mockRejectedValueOnce(leaderUnavailable())
            }
            const service = makeService('$identify', undefined, false, 5_000)

            const merging = service.merge('anon-1')
            await jest.advanceTimersByTimeAsync(5_000)
            const mergeResult = await merging

            expect(mergeResult).toMatchObject({ success: true, person: survivor })
            expect(store.merge).toHaveBeenCalledTimes(6)
            expect(warningTypes()).toEqual([])
            expect(await counterTotal(mergeFinalFailuresCounter)).toBe(finalBefore)
            expect(await outcomes()).toEqual({ recovered: 1 })
        })

        it('settles as lost with the warning once the batch wait runs out', async () => {
            const finalBefore = await counterTotal(mergeFinalFailuresCounter)
            store.merge.mockRejectedValue(leaderUnavailable())
            const service = makeService('$identify', undefined, false, 1_000)

            const merging = service.merge('anon-1')
            await jest.advanceTimersByTimeAsync(10_000)
            const mergeResult = await merging

            expect(mergeResult.success).toBe(true)
            expect(store.merge.mock.calls.length).toBeGreaterThan(3)
            expect(warningTypes()).toContain('merge_settled_failure')
            expect(await counterTotal(mergeFinalFailuresCounter)).toBe(finalBefore + 1)
            expect(await outcomes()).toEqual({ exhausted: 1 })
        })

        it('a re-send that fails another way settles at once, counted apart from recovered', async () => {
            store.merge
                .mockRejectedValueOnce(leaderUnavailable())
                .mockRejectedValueOnce(leaderUnavailable())
                .mockRejectedValueOnce(leaderUnavailable())
                .mockRejectedValue(
                    new PersonMergeCallFailedError(
                        'personhog merge call failed with no verdict',
                        new Error('transport')
                    )
                )
            const service = makeService('$identify', undefined, false, 5_000)

            const merging = service.merge('anon-1')
            await jest.advanceTimersByTimeAsync(5_000)
            const mergeResult = await merging

            expect(mergeResult.success).toBe(true)
            expect(store.merge).toHaveBeenCalledTimes(4)
            expect(warningTypes()).toContain('merge_settled_failure')
            expect(await outcomes()).toEqual({ failed: 1 })
        })

        it('keeps waiting when a refused merge then meets an unavailable leader', async () => {
            for (let i = 0; i < 3; i++) {
                store.merge.mockRejectedValueOnce(
                    new PersonMergeNotAppliedError('refused before it ran', 'load_shed', new Error('shed'))
                )
            }
            for (let i = 0; i < 3; i++) {
                store.merge.mockRejectedValueOnce(leaderUnavailable())
            }
            const service = makeService('$identify', undefined, false, 5_000)

            const merging = service.merge('anon-1')
            await jest.advanceTimersByTimeAsync(5_000)
            const mergeResult = await merging

            expect(mergeResult).toMatchObject({ success: true, person: survivor })
            expect(warningTypes()).toEqual([])
            expect(await outcomes()).toEqual({ recovered: 1 })
            expect(await counterTotal(mergeNotAppliedRetriesCounter)).toBe(0)
        })

        it('counts a merge as exhausted when the leader goes away as the refused wait runs out', async () => {
            // Without jitter, the last re-send lands exactly when the 5 s wait ends.
            const random = jest.spyOn(Math, 'random').mockReturnValue(1)
            const start = Date.now()
            store.merge.mockImplementation(() =>
                Promise.reject(
                    Date.now() - start >= 5_000
                        ? leaderUnavailable()
                        : new PersonMergeNotAppliedError('refused before it ran', 'load_shed', new Error('shed'))
                )
            )
            const service = makeService('$identify', undefined, false, 5_000)

            try {
                const merging = service.merge('anon-1')
                await jest.advanceTimersByTimeAsync(10_000)
                await merging
            } finally {
                random.mockRestore()
            }

            expect(warningTypes()).toEqual(['merge_settled_failure'])
            expect(await outcomes()).toEqual({ exhausted: 1 })
            expect(await counterTotal(mergeNotAppliedRetriesCounter)).toBe(0)
        })

        it.each([
            { name: 'an internal error', failure: new ConnectError('saga failed', Code.Internal) },
            { name: 'a deadline', failure: new ConnectError('deadline exceeded', Code.DeadlineExceeded) },
            { name: 'a non-gRPC error', failure: new Error('transport') },
        ])('does not wait out a no-verdict failure from $name', async ({ failure }) => {
            store.merge.mockRejectedValue(
                new PersonMergeCallFailedError('personhog merge call failed with no verdict', failure)
            )
            const service = makeService('$identify', undefined, false, 5_000)

            const merging = service.merge('anon-1')
            await jest.advanceTimersByTimeAsync(10_000)
            const mergeResult = await merging

            expect(mergeResult.success).toBe(true)
            expect(store.merge).toHaveBeenCalledTimes(3)
            expect(warningTypes()).toContain('merge_settled_failure')
            expect(await outcomes()).toEqual({})
        })

        it('shares the batch wait with the not-applied re-sends, so a spent wait settles at once', async () => {
            store.merge.mockRejectedValue(
                new PersonMergeNotAppliedError('refused before it ran', 'load_shed', new Error('shed'))
            )
            const first = makeService('$identify', undefined, false, 1_000)
                .merge('anon-1')
                .catch((e) => e)
            await jest.advanceTimersByTimeAsync(10_000)
            await first
            store.merge.mockReset()
            store.merge.mockRejectedValue(leaderUnavailable())

            const second = makeService('$identify', undefined, false, 1_000).merge('anon-1')
            await jest.advanceTimersByTimeAsync(10_000)
            const mergeResult = await second

            expect(mergeResult.success).toBe(true)
            expect(store.merge).toHaveBeenCalledTimes(3)
            expect(await outcomes()).toEqual({})
        })
    })

    it('a deterministic raw refusal acks once with a warning instead of wedging the batch', async () => {
        // The op_id_reused refusal is deterministic, so rethrowing or
        // retrying would spin on the same refusal until the recorded op
        // ages out. It must ack once and leave a customer-visible trace.
        const before = await counterTotal(ingestionWarningCounter)
        const settledBefore = await counterTotal(mergeSettledFailureCounter)
        store.merge.mockRejectedValue(
            new ConnectError(
                'op_id was already used for a different request',
                Code.FailedPrecondition,
                new Headers({ 'x-semantic-refusal': 'op_id_reused' })
            )
        )
        const service = makeService()

        await expect(service.merge('anon-1')).resolves.not.toThrow()
        expect(store.merge).toHaveBeenCalledTimes(1)
        expect(await counterTotal(ingestionWarningCounter)).toBe(before + 1)
        // The settled-loss series is what a rollout watches; a refusal
        // counted only under the generic failure counter is invisible there.
        expect(await counterTotal(mergeSettledFailureCounter)).toBe(settledBefore + 1)
    })

    it('an unsettled verdict retries under one request and drops with the race warning', async () => {
        // A retry may change the answer, so it happens in-process under
        // the same op id; exhaustion drops the merge the way Postgres
        // drops a persistent conflict.
        // Snapshots taken per call, so a request mutated or rebuilt between
        // attempts cannot compare equal to itself.
        const seenRequests: unknown[] = []
        store.merge.mockImplementation((request: unknown) => {
            seenRequests.push(structuredClone(request))
            return Promise.resolve({
                survivor: null,
                results: [{ sourceDistinctId: 'anon-1', outcome: 'skipped_conflict' as const, settled: false }],
            })
        })
        mergeUnsettledCounter.reset()
        mergeClaimDroppedCounter.reset()
        const service = makeService()
        const result = await service.merge('anon-1')
        expect(result.success).toBe(true)
        expect(seenRequests.length).toBeGreaterThan(1)
        // Every attempt re-presented an identical request, which the op id
        // derives from.
        for (const seen of seenRequests) {
            expect(seen).toEqual(seenRequests[0])
        }
        // One drop, not one count per attempt, and it reads on the same
        // drop-rate series the other race drops feed.
        expect(await counterTotal(mergeUnsettledCounter)).toBe(1)
        expect(await counterTotal(mergeClaimDroppedCounter)).toBe(1)
        const warned = outputs.queueMessages.mock.calls
            .flat(3)
            .filter((entry: any) => entry?.value)
            .map((entry: any) => parseJSON(Buffer.from(entry.value).toString()).type)
        expect(warned).toContain('merge_race_condition')
    })

    it('a settled verdict this build cannot name acks as a settled loss', async () => {
        // The settled bit is the durability contract; the outcome name only
        // picks the warning. A newer backend's verdict therefore acks
        // instead of wedging the partition or routing to the DLQ.
        store.merge.mockResolvedValue(result('unknown'))
        mergeSettledFailureCounter.reset()
        const service = makeService()

        const mergeResult = await service.merge('anon-1')

        expect(mergeResult.success).toBe(true)
        // 'unknown' may in fact have merged, so it stays off the loss counter.
        expect((await mergeSettledFailureCounter.get()).values[0]?.value ?? 0).toBe(0)
    })

    it('a settled conflict drops with the race warning', async () => {
        store.merge.mockResolvedValue({
            survivor: null,
            results: [{ sourceDistinctId: 'anon-1', outcome: 'skipped_conflict' as const, settled: true }],
        })
        mergeClaimDroppedCounter.reset()
        const service = makeService()

        const mergeResult = await service.merge('anon-1')

        expect(mergeResult.success).toBe(true)
        expect(store.merge).toHaveBeenCalledTimes(1)
        const warned = outputs.queueMessages.mock.calls
            .flat(3)
            .filter((entry: any) => entry?.value)
            .map((entry: any) => parseJSON(Buffer.from(entry.value).toString()).type)
        expect(warned).toContain('merge_race_condition')
        expect(warned).not.toContain('merge_settled_failure')
        // The drop counts on the same series the fold path feeds.
        expect(await counterTotal(mergeClaimDroppedCounter)).toBe(1)
    })

    it('an over-limit source returns the limit error naming it', async () => {
        store.merge.mockResolvedValue(result('skipped_move_limit'))
        const service = makeService()
        const mergeResult = await service.merge('anon-1')
        expect(mergeResult).toEqual({ success: false, error: new PersonMergeLimitExceededError('anon-1') })
        expect(!mergeResult.success && mergeResult.error.sourceDistinctId).toBe('anon-1')
    })

    it('an already-identified source warns and keeps the survivor', async () => {
        store.merge.mockResolvedValue(result('skipped_already_identified'))
        const service = makeService()
        const mergeResult = await service.merge('anon-1')
        expect(mergeResult.success && mergeResult.person?.uuid).toBe('person-uuid')
        expect(outputs.queueMessages).toHaveBeenCalledTimes(1)
    })

    it('a response carrying no verdict for the requested source fails rather than acks', async () => {
        store.merge.mockResolvedValue({
            survivor,
            results: [{ sourceDistinctId: 'someone-else', outcome: 'merged' }],
        })
        const service = makeService()

        // Nothing is recorded against the op id for a malformed response, so a
        // retry can still succeed; acking would lose the merge permanently.
        await expect(service.merge('anon-1')).rejects.toBeInstanceOf(PersonMergeResponseMismatchError)
    })

    describe('folded merges', () => {
        const makePlan = (): MergeFoldPlan => ({
            targetDistinctId: 'd1',
            pairs: [
                { anonDistinctId: 'anon-1', eventUuid: 'event-uuid' },
                { anonDistinctId: 'anon-2', eventUuid: 'event-uuid-2' },
            ],
            status: 'planned',
        })

        it('sends every planned pair as one multi-source request and memoizes the survivor', async () => {
            store.merge.mockResolvedValue({
                survivor,
                results: [
                    { sourceDistinctId: 'anon-1', outcome: 'merged' },
                    { sourceDistinctId: 'anon-2', outcome: 'merged' },
                ],
            })
            const plan = makePlan()
            const service = makeService('$identify', plan)

            const mergeResult = await service.merge('anon-1')

            expect(store.merge).toHaveBeenCalledTimes(1)
            expect(store.merge.mock.calls[0][0].sources).toEqual([
                { distinctId: 'anon-1', eventUuid: 'event-uuid' },
                { distinctId: 'anon-2', eventUuid: 'event-uuid-2' },
            ])
            expect(plan.status).toBe('executed')
            expect(plan.mergedPerson).toBe(survivor)
            expect(mergeResult.success && mergeResult.person).toBe(survivor)
        })

        it.each([
            ['skipped_illegal', 'cannot_merge_with_illegal_distinct_id'],
            ['skipped_conflict', 'merge_race_condition'],
            ['skipped_already_identified', 'cannot_merge_already_identified'],
        ])('warns on a %s source the fold skipped', async (outcome, warningType) => {
            store.merge.mockResolvedValue({
                survivor,
                results: [
                    { sourceDistinctId: 'anon-1', outcome: 'merged' },
                    { sourceDistinctId: 'anon-2', outcome },
                ],
            })
            const service = makeService('$identify', makePlan())

            await service.merge('anon-1')

            const warned = outputs.queueMessages.mock.calls
                .flat(3)
                .filter((entry: any) => entry?.value)
                .map((entry: any) => parseJSON(Buffer.from(entry.value).toString()).type)
            expect(warned).toContain(warningType)
        })

        it('a source the fold settled as failed leaves a customer-visible trace', async () => {
            // The op is terminal and the source's own event later acks, so
            // dropping this arm would make the lost merge silent. Asserted
            // on the counter because the warning is debounced per team and
            // type.
            const before = await counterTotal(mergeSettledFailureCounter)
            store.merge.mockResolvedValue({
                survivor,
                results: [
                    { sourceDistinctId: 'anon-1', outcome: 'merged' },
                    { sourceDistinctId: 'anon-2', outcome: 'error' },
                ],
            })
            const service = makeService('$identify', makePlan())

            await service.merge('anon-1')

            expect(await counterTotal(mergeSettledFailureCounter)).toBe(before + 1)
        })

        it('a source dropped to a lifecycle claim counts on the rollout drop signal', async () => {
            const before = await counterTotal(mergeClaimDroppedCounter)
            store.merge.mockResolvedValue({
                survivor,
                results: [
                    { sourceDistinctId: 'anon-1', outcome: 'skipped_conflict' },
                    { sourceDistinctId: 'anon-2', outcome: 'merged' },
                ],
            })
            const service = makeService('$identify', makePlan())

            await service.merge('anon-1')

            // The single-source path counts this drop. Counting only that one
            // makes the rollout's drop rate read low by whatever folds.
            expect(await counterTotal(mergeClaimDroppedCounter)).toBe(before + 1)
        })

        it('a verdict this build cannot name abandons the fold rather than acking the run', async () => {
            store.merge
                .mockResolvedValueOnce({
                    survivor,
                    results: [
                        { sourceDistinctId: 'anon-1', outcome: 'unknown' },
                        { sourceDistinctId: 'anon-2', outcome: 'merged' },
                    ],
                })
                .mockResolvedValue(result('merged'))
            const plan = makePlan()
            const service = makeService('$identify', plan)

            await service.merge('anon-1')

            // Marking the plan executed would ack every event in the run on
            // a verdict nobody can read. Abandoning sends each event down the
            // single-source path, which fails the batch and redelivers once
            // the fleet has caught up.
            expect(plan.status).toBe('abandoned')
        })

        it('a later event of an executed plan short-circuits without a store call', async () => {
            const plan = makePlan()
            plan.status = 'executed'
            plan.mergedPerson = survivor
            const service = makeService('$identify', plan)

            const mergeResult = await service.merge('anon-1')

            expect(store.merge).not.toHaveBeenCalled()
            expect(mergeResult.success && mergeResult.person).toBe(survivor)
        })

        it('an aborted fold abandons the plan and falls back to the single-source merge', async () => {
            store.merge
                .mockResolvedValueOnce({ survivor: null, results: [], foldAborted: 'conflict' })
                .mockResolvedValueOnce(result('merged'))
            const plan = makePlan()
            const service = makeService('$identify', plan)

            const mergeResult = await service.merge('anon-1')

            expect(plan.status).toBe('abandoned')
            expect(store.merge).toHaveBeenCalledTimes(2)
            expect(store.merge.mock.calls[1][0].sources).toEqual([{ distinctId: 'anon-1', eventUuid: 'event-uuid' }])
            expect(mergeResult.success && mergeResult.person).toBe(survivor)
        })

        it('a fold response missing a verdict for a source fails the batch', async () => {
            store.merge.mockResolvedValue({ survivor, results: [] })
            mergeResponseMismatchCounter.reset()
            const plan = makePlan()
            const service = makeService('$identify', plan)

            await expect(service.merge('anon-1')).rejects.toThrow(PersonMergeResponseMismatchError)
            // The stall this causes must be attributable on the mismatch series.
            expect(await counterTotal(mergeResponseMismatchCounter)).toBe(1)
        })

        it('a fold whose call returned no verdict falls back to sequential merges', async () => {
            // A fence the saga still holds drops the sequential re-merges
            // with race warnings until the sweeper settles it.
            store.merge.mockRejectedValue(new PersonMergeCallFailedError('no verdict', new Error('transport')))
            const plan = makePlan()
            const service = makeService('$identify', plan)

            const result = await service.merge('anon-1')
            expect(result.success).toBe(true)
            expect(plan.status).toBe('abandoned')
        })

        it('a mismatched merge response fails the batch instead of acking', async () => {
            // The merge never happened, so acking would lose it permanently:
            // the generic catch below returns success, and redelivery is the
            // only thing that could still complete it.
            store.merge.mockRejectedValue(new PersonMergeResponseMismatchError('no verdict for anon-1'))
            const service = makeService('$identify', makePlan())

            await expect(service.merge('anon-1')).rejects.toThrow(PersonMergeResponseMismatchError)
        })

        it('carries the triggering source for the cold-start bootstrap', async () => {
            store.merge.mockResolvedValue({
                survivor,
                results: [
                    { sourceDistinctId: 'anon-1', outcome: 'merged' },
                    { sourceDistinctId: 'anon-2', outcome: 'merged' },
                ],
            })
            const service = makeService('$identify', makePlan())

            await service.merge('anon-1')

            expect(store.merge.mock.calls[0][0].triggerSourceDistinctId).toBe('anon-1')
        })

        it('a committed fold still succeeds when warning emission fails', async () => {
            store.merge.mockResolvedValue({
                survivor,
                results: [
                    { sourceDistinctId: 'anon-1', outcome: 'merged' },
                    { sourceDistinctId: 'anon-2', outcome: 'skipped_already_identified' },
                ],
            })
            const plan = makePlan()
            const service = makeService('$identify', plan)
            // Stubbed on the service rather than through queueMessages:
            // emitIngestionWarning swallows a produce rejection and answers
            // false, so a rejecting broker never reaches the catch this pins.
            jest.spyOn(service as any, 'emitFoldWarnings').mockRejectedValue(new Error('warning emission failed'))

            const mergeResult = await service.merge('anon-1')

            expect(plan.status).toBe('executed')
            expect(mergeResult.success && mergeResult.person).toBe(survivor)
        })

        it('a thrown claim conflict abandons the fold under the conflict label', async () => {
            defaultRetryConfig.RETRY_INTERVAL_DEFAULT = 0
            const before =
                (await mergeFoldFallbackCounter.get()).values.find((v) => v.labels.reason === 'conflict')?.value ?? 0
            store.merge.mockRejectedValue(new PersonClaimedByLifecycleOpError('held', 1))
            const plan = makePlan()
            const service = makeService('$identify', plan)

            const mergeResult = await service.merge('anon-1')

            expect(plan.status).toBe('abandoned')
            const after =
                (await mergeFoldFallbackCounter.get()).values.find((v) => v.labels.reason === 'conflict')?.value ?? 0
            expect(after).toBe(before + 1)
            // The sequential fallback then exhausts its retries on the same
            // claim and drops the merge, which reports success with no person.
            expect(mergeResult.success && mergeResult.person).toBeUndefined()
        })
    })

    describe('when the identity service publishes the verdict warnings', () => {
        const warnedTypes = (): string[] =>
            outputs.queueMessages.mock.calls
                .flat(3)
                .filter((entry: any) => entry?.value)
                .map((entry: any) => parseJSON(Buffer.from(entry.value).toString()).type)

        it.each(['skipped_already_identified', 'skipped_illegal', 'skipped_refused', 'error'] as const)(
            'a settled %s verdict acks without a consumer-side warning',
            async (outcome) => {
                store.merge.mockResolvedValue(result(outcome))
                const service = makeService('$identify', undefined, true)

                const mergeResult = await service.merge('anon-1')

                expect(mergeResult.success).toBe(true)
                expect(warnedTypes()).toEqual([])
            }
        )

        it('a settled conflict still counts the drop but leaves the warning to the identity service', async () => {
            store.merge.mockResolvedValue({
                survivor: null,
                results: [{ sourceDistinctId: 'anon-1', outcome: 'skipped_conflict' as const, settled: true }],
            })
            mergeClaimDroppedCounter.reset()
            const service = makeService('$identify', undefined, true)

            await service.merge('anon-1')

            expect(warnedTypes()).toEqual([])
            expect(await counterTotal(mergeClaimDroppedCounter)).toBe(1)
        })

        it.each([
            [
                'an unsettled conflict that outlasts every retry',
                () =>
                    store.merge.mockResolvedValue({
                        survivor: null,
                        results: [{ sourceDistinctId: 'anon-1', outcome: 'skipped_conflict' as const, settled: false }],
                    }),
                'merge_race_condition',
            ],
            [
                'a call that fails with no verdict',
                () =>
                    store.merge.mockRejectedValue(new PersonMergeCallFailedError('no verdict', new Error('transport'))),
                'merge_settled_failure',
            ],
            [
                'a raw refusal',
                () =>
                    store.merge.mockRejectedValue(
                        new ConnectError(
                            'op_id was already used for a different request',
                            Code.FailedPrecondition,
                            new Headers({ 'x-semantic-refusal': 'op_id_reused' })
                        )
                    ),
                'merge_settled_failure',
            ],
            [
                'a verdict this build cannot name',
                () => store.merge.mockResolvedValue(result('unknown')),
                'merge_settled_failure',
            ],
        ])('%s still warns from the consumer', async (_label, arrange, warningType) => {
            arrange()
            const service = makeService('$identify', undefined, true)

            await service.merge('anon-1')

            expect(warnedTypes()).toContain(warningType)
        })

        it('a fold leaves its settled verdicts to the identity service and still counts them', async () => {
            const before = await counterTotal(mergeSettledFailureCounter)
            store.merge.mockResolvedValue({
                survivor,
                results: [
                    { sourceDistinctId: 'anon-1', outcome: 'skipped_already_identified' },
                    { sourceDistinctId: 'anon-2', outcome: 'error' },
                ],
            })
            const plan: MergeFoldPlan = {
                targetDistinctId: 'd1',
                pairs: [
                    { anonDistinctId: 'anon-1', eventUuid: 'event-uuid' },
                    { anonDistinctId: 'anon-2', eventUuid: 'event-uuid-2' },
                ],
                status: 'planned',
            }
            const service = makeService('$identify', plan, true)

            await service.merge('anon-1')

            expect(plan.status).toBe('executed')
            expect(warnedTypes()).toEqual([])
            expect(await counterTotal(mergeSettledFailureCounter)).toBe(before + 1)
        })
    })

    describe('non-blocking warning acks', () => {
        it('a refused verdict returns before its warning is acked and hands the ack back', async () => {
            let ackWarning!: () => void
            outputs.queueMessages.mockReturnValue(new Promise<void>((resolve) => (ackWarning = resolve)))
            store.merge.mockResolvedValue(result('skipped_already_identified'))
            const service = makeService()

            const mergeResult = await service.merge('anon-1')

            expect(mergeResult.success && mergeResult.person?.uuid).toBe('person-uuid')
            if (!mergeResult.success) {
                throw new Error('unreachable')
            }
            let acked = false
            void mergeResult.warningAck.then(() => (acked = true))
            await Promise.resolve()
            expect(acked).toBe(false)
            ackWarning()
            await mergeResult.warningAck
            expect(acked).toBe(true)
        })

        it('a failed warning produce does not fail the event', async () => {
            outputs.queueMessages.mockRejectedValue(new Error('broker down'))
            store.merge.mockResolvedValue(result('skipped_already_identified'))
            const service = makeService()

            const mergeResult = await service.merge('anon-1')

            expect(mergeResult.success).toBe(true)
            if (mergeResult.success) {
                await expect(mergeResult.warningAck).resolves.toBe(false)
            }
        })
    })
})
