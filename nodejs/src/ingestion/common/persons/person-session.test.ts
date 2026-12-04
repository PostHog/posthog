import { Code, ConnectError } from '@connectrpc/connect'

import { PersonhogFencedError, PersonhogPropertiesSizeError } from '~/common/personhog/persons'
import { PluginEvent, Properties } from '~/plugin-scaffold'

import { FakePersonhog } from './_tests/fake-personhog'
import { MergePersonsRequest, PersonCreation, PersonSession, PersonSessionOptions } from './person-session'
import { EventOps, extractEventOps } from './person-update'
import { mergeOpIdFromRequest } from './person-uuid'

const TEAM = 1
const HOUR = Date.parse('2026-11-01T10:00:00Z')

function ops(properties: Properties, extra: Partial<EventOps> = {}, name = '$pageview'): EventOps {
    return { ...extractEventOps({ event: name, properties } as PluginEvent), ...extra }
}

function creation(properties: Properties = {}): PersonCreation {
    return { properties, createdAtMs: HOUR, isIdentified: false }
}

function mergeRequest(
    target: string,
    source: string,
    eventOps: EventOps = ops({}, {}, '$identify')
): MergePersonsRequest {
    return {
        teamId: TEAM,
        targetDistinctId: target,
        sources: [{ distinctId: source, eventUuid: 'merge-event' }],
        eventOps,
        eventUuid: 'merge-event',
        allowIdentifiedSources: false,
        createdAtMs: HOUR,
    }
}

describe('PersonSession', () => {
    let backend: FakePersonhog
    let session: PersonSession

    const open = (options: Partial<PersonSessionOptions> = {}): void => {
        session = new PersonSession(backend, options)
    }

    beforeEach(() => {
        backend = new FakePersonhog()
        open()
    })

    afterEach(() => {
        jest.useRealTimers()
    })

    it('creates a person from its first event and writes later events of the batch in one call', async () => {
        const batch = session.forBatch(1)

        await batch.apply(TEAM, 'd1', ops({ $set: { a: 1 } }), creation({ a: 1 }))
        await batch.apply(TEAM, 'd1', ops({ $set: { b: 2 } }), creation())
        const seen = await batch.apply(TEAM, 'd1', ops({ $set_once: { a: 9, c: 3 } }), creation())
        await session.flush()

        expect(seen.properties).toEqual({ a: 1, b: 2, c: 3 })
        expect(backend.calls.updatePersonProperties).toBe(1)
        expect(backend.personOf(TEAM, 'd1')?.properties).toMatchObject({ a: 1, b: 2, c: 3 })
    })

    it.each([
        ['an event with no ops', {}, 0],
        ['a last-seen the person already has', { lastSeenAtMs: HOUR }, 0],
        ['a later last-seen', { lastSeenAtMs: HOUR + 3_600_000 }, 1],
        ['an identify of an identified person', { isIdentified: true }, 0],
    ])('%s writes %s times', async (_label, extra, writes) => {
        const person = backend.seed(TEAM, ['d1'], {}, true)
        await backend.updatePersonProperties({
            teamId: TEAM,
            personId: person.id,
            eventName: '$pageview',
            setProperties: {},
            setOnceProperties: {},
            unsetProperties: [],
            lastSeenAtMs: HOUR,
        })
        backend.resetCounters()

        await session.forBatch(1).apply(TEAM, 'd1', ops({}, extra), creation())
        await session.flush()

        expect(backend.calls.updatePersonProperties).toBe(writes)
    })

    it.each([
        [false, 1],
        [true, 0],
    ])('with unchanged-property elision %s, re-sending held values writes %s times', async (elide, writes) => {
        open({ elideUnchangedProperties: elide })
        backend.seed(TEAM, ['d1'], { email: 'a@example.com', first: 'x' })

        await session
            .forBatch(1)
            .apply(
                TEAM,
                'd1',
                ops({ $set: { email: 'a@example.com' }, $set_once: { first: 'y' }, $unset: ['gone'] }),
                creation()
            )
        await session.flush()

        expect(backend.calls.updatePersonProperties).toBe(writes)
        expect(backend.personOf(TEAM, 'd1')?.properties).toEqual({ email: 'a@example.com', first: 'x' })
    })

    it('prefetches every distinct id in one identity call and reads only the documents events need', async () => {
        backend.seed(TEAM, ['personful'], { a: 1 })
        backend.seed(TEAM, ['personless'])
        const batch = session.forBatch(1)

        batch.prefetch([
            { teamId: TEAM, distinctId: 'personful', needsDocument: true },
            { teamId: TEAM, distinctId: 'personless', needsDocument: false },
            { teamId: TEAM, distinctId: 'unknown', needsDocument: true },
        ])
        const personful = await batch.apply(TEAM, 'personful', ops({ $set: { b: 2 } }), creation())
        const personless = await batch.observe(TEAM, 'personless')
        const unknown = await batch.observe(TEAM, 'unknown')

        expect(personful.properties).toEqual({ a: 1, b: 2 })
        expect(personless).not.toBeNull()
        expect(unknown).toBeNull()
        expect(backend.calls.resolvePersonsByDistinctIds).toBe(1)
        expect(backend.calls.fetchPersonById).toBe(1)
    })

    it("writes the source's unwritten ops before a merge, so the target's value wins", async () => {
        backend.seed(TEAM, ['user-1'], { plan: 'target' })
        backend.seed(TEAM, ['anon-1'])
        const batch = session.forBatch(1)
        await batch.apply(TEAM, 'anon-1', ops({ $set: { plan: 'anon', seen: true } }), creation())

        const result = await batch.merge(mergeRequest('user-1', 'anon-1'))
        await session.flush()

        expect(result.results[0].outcome).toBe('merged')
        expect(backend.personOf(TEAM, 'user-1')?.properties).toEqual({ plan: 'target', seen: true })
    })

    it('lands later events of either merged id on the survivor without asking identity or the leader again', async () => {
        backend.seed(TEAM, ['user-1'], { plan: 'target' })
        backend.seed(TEAM, ['anon-1'], { source: true })
        const batch = session.forBatch(1)
        await batch.merge(mergeRequest('user-1', 'anon-1', ops({ $set: { email: 'a@example.com' } }, {}, '$identify')))
        backend.resetCounters()

        const fromSource = await batch.apply(TEAM, 'anon-1', ops({ $set: { x: 1 } }), creation())
        const fromTarget = await batch.apply(TEAM, 'user-1', ops({ $set: { y: 2 } }), creation())
        await session.flush()

        expect(fromSource.uuid).toBe(fromTarget.uuid)
        expect(fromTarget.properties).toEqual({ plan: 'target', source: true, email: 'a@example.com', x: 1, y: 2 })
        expect(backend.calls).toMatchObject({
            resolvePersonsByDistinctIds: 0,
            fetchPersonById: 0,
            updatePersonProperties: 1,
        })
        expect(backend.personOf(TEAM, 'anon-1')?.properties).toEqual(fromTarget.properties)
    })

    it('sends ops for a person merged away elsewhere to whoever its distinct id belongs to now', async () => {
        backend.seed(TEAM, ['d-a'], { a: true })
        backend.seed(TEAM, ['d-b'])
        await session.forBatch(1).apply(TEAM, 'd-b', ops({ $set: { b: true } }), creation())
        await backend.mergePersons({
            ...mergeRequest('d-a', 'd-b'),
            eventSet: {},
            eventSetOnce: {},
            opId: 'elsewhere',
            moveLimit: 100,
            creatorEventUuid: 'elsewhere',
        })

        await session.flush()

        expect(backend.personOf(TEAM, 'd-b')?.properties).toEqual({ a: true, b: true })
    })

    it('drops ops for a deleted person and still completes the flush', async () => {
        const person = backend.seed(TEAM, ['d1'])
        await session.forBatch(1).apply(TEAM, 'd1', ops({ $set: { a: 1 } }), creation())
        backend.deletePerson(TEAM, person.id)

        await expect(session.flush()).resolves.toBeUndefined()
        expect(session.getFlushStats().dirtyEntryCount).toBe(0)
    })

    it('drops ops the leader refuses on size, without taking later events with them', async () => {
        backend.seed(TEAM, ['d1'])
        const batch = session.forBatch(1)
        await batch.apply(TEAM, 'd1', ops({ $set: { big: 'x' } }, { lastSeenAtMs: HOUR }), creation())
        backend.failNext('updatePersonProperties', new PersonhogPropertiesSizeError('size limit', TEAM, '1'))
        await session.flush()

        // Same hour as the refused write: it must not count as already written.
        await batch.apply(TEAM, 'd1', ops({ $set: { small: 1 } }, { lastSeenAtMs: HOUR }), creation())
        await session.flush()

        expect(backend.personOf(TEAM, 'd1')).toMatchObject({ properties: { small: 1 } })
        expect(backend.personOf(TEAM, 'd1')?.last_seen_at?.toMillis()).toBe(HOUR)
    })

    it('waits out a lifecycle fence before writing', async () => {
        jest.useFakeTimers()
        backend.seed(TEAM, ['d1'])
        await session.forBatch(1).apply(TEAM, 'd1', ops({ $set: { a: 1 } }), creation())
        backend.failNext('updatePersonProperties', new PersonhogFencedError('fenced', '1', 'other-op'))

        const flushed = session.flush()
        await jest.advanceTimersByTimeAsync(1_000)
        await flushed

        expect(backend.personOf(TEAM, 'd1')?.properties).toEqual({ a: 1 })
    })

    it('keeps the ops of a failed flush for the next one', async () => {
        open({ flushTransientRetryBudgetMs: 0 })
        backend.seed(TEAM, ['d1'])
        await session.forBatch(1).apply(TEAM, 'd1', ops({ $set: { a: 1 } }), creation())
        backend.failNext(
            'updatePersonProperties',
            Object.assign(new ConnectError('unavailable', Code.Unavailable), { isRetriable: true })
        )

        await expect(session.flush()).rejects.toThrow('unavailable')
        await session.flush()

        expect(backend.personOf(TEAM, 'd1')?.properties).toEqual({ a: 1 })
    })

    it("writes a person's ops in order, once each, when flushes overlap", async () => {
        jest.useFakeTimers()
        backend.seed(TEAM, ['d1'])
        const batch = session.forBatch(1)
        await batch.apply(TEAM, 'd1', ops({ $set: { plan: 'first' } }), creation())
        backend.delayNext('updatePersonProperties', 50)

        const first = session.flush()
        await batch.apply(TEAM, 'd1', ops({ $set: { plan: 'second' } }), creation())
        const second = session.flush()
        const third = session.flush()
        await jest.advanceTimersByTimeAsync(100)
        await Promise.all([first, second, third])

        expect(backend.calls.updatePersonProperties).toBe(2)
        expect(backend.personOf(TEAM, 'd1')?.properties).toEqual({ plan: 'second' })
    })

    it('keeps a person while an open batch may still read it, and its unwritten ops until written', async () => {
        backend.seed(TEAM, ['d1'])
        const first = session.forBatch(1)
        const second = session.forBatch(2)
        await first.apply(TEAM, 'd1', ops({ $set: { a: 1 } }), creation())
        await session.flush()
        await second.apply(TEAM, 'd1', ops({ $set: { b: 2 } }), creation())
        backend.resetCounters()

        session.releaseBatch(1)
        await second.apply(TEAM, 'd1', ops({ $set: { c: 3 } }), creation())
        session.releaseBatch(2)
        await session.flush()
        session.releaseBatch(2)

        expect(backend.calls).toMatchObject({ resolvePersonsByDistinctIds: 0, fetchPersonById: 0 })
        expect(backend.personOf(TEAM, 'd1')?.properties).toEqual({ a: 1, b: 2, c: 3 })
        expect(session.getFlushStats().cacheEntryCount).toBe(0)
    })

    it("writes a source's ops folded during a merge even when the verdict lands mid-flush", async () => {
        open({ maxConcurrentUpdates: 1 })
        backend.seed(TEAM, ['other'])
        backend.seed(TEAM, ['user-1'])
        backend.seed(TEAM, ['anon-1'])
        const later = session.forBatch(2)
        await later.apply(TEAM, 'other', ops({ $set: { queued: 'first' } }), creation())
        const held = backend.holdNextMerge()
        const merging = session.forBatch(1).merge(mergeRequest('user-1', 'anon-1'))
        await held.entered

        // Folded onto the source while the saga runs; the flush owes it before the verdict arrives.
        await later.apply(TEAM, 'anon-1', ops({ $set: { late: true } }), creation())
        backend.delayNext('updatePersonProperties', 20)
        const flushing = session.flush()
        held.release()
        await Promise.all([merging, flushing])

        expect(backend.personOf(TEAM, 'user-1')?.properties).toMatchObject({ late: true })
    })

    it('a flush that owed a person still writes its ops after an overlapping flush failed writing them elsewhere', async () => {
        const target = backend.seed(TEAM, ['d-a'])
        backend.seed(TEAM, ['d-b'])
        await session.forBatch(1).apply(TEAM, 'd-b', ops({ $set: { b: true } }), creation())
        await backend.mergePersons({
            ...mergeRequest('d-a', 'd-b'),
            eventSet: {},
            eventSetOnce: {},
            opId: 'elsewhere',
            moveLimit: 100,
            creatorEventUuid: 'elsewhere',
        })
        backend.failNextWriteTo(target.id, new Error('survivor write failed'))

        const [failed, succeeded] = await Promise.allSettled([session.flush(), session.flush()])

        expect(failed.status).toBe('rejected')
        expect(succeeded.status).toBe('fulfilled')
        expect(backend.personOf(TEAM, 'd-b')?.properties).toEqual({ b: true })
    })

    it('lets a merge resume its own fenced saga while a flush waits on that fence, and lands the ops in order', async () => {
        jest.useFakeTimers()
        backend.seed(TEAM, ['user-1'])
        const source = backend.seed(TEAM, ['anon-1'])
        const request = mergeRequest('user-1', 'anon-1')
        backend.fence(source.id, mergeOpIdFromRequest(TEAM, request.eventUuid, 'user-1', ['anon-1'], 10_000))
        const first = session.forBatch(1)
        await first.apply(TEAM, 'anon-1', ops({ $set: { plan: 'free' } }), creation())

        const flushing = session.flush()
        await jest.advanceTimersByTimeAsync(0)
        const second = session.forBatch(2)
        await second.apply(TEAM, 'anon-1', ops({ $set: { plan: 'pro' } }), creation())
        const merging = second.merge(request)
        await jest.advanceTimersByTimeAsync(1_000)
        const [merged] = await Promise.all([merging, flushing])

        expect(merged.results[0].outcome).toBe('merged')
        expect(backend.personOf(TEAM, 'user-1')?.properties).toEqual({ plan: 'pro' })
    })
})
