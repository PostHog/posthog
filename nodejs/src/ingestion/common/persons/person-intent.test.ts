import { DateTime } from 'luxon'

import { PluginEvent } from '~/plugin-scaffold'

import { isEmptyOps, opsAfterMerge, personIntent } from './person-intent'
import { extractEventOps } from './person-update'

describe('personIntent', () => {
    const timestamp = DateTime.fromISO('2026-11-01T10:42:00Z', { zone: 'utc' })
    const options = { updateAllProperties: false, lastSeenEnabled: false }

    const event = (name: string, properties: Record<string, unknown>, distinctId = 'user-1'): PluginEvent =>
        ({ event: name, distinct_id: distinctId, uuid: 'event-uuid', team_id: 1, properties }) as PluginEvent

    it.each([
        ['$identify', { $anon_distinct_id: 'anon-1' }, false],
        ['$create_alias', { alias: 'anon-1' }, false],
        ['$merge_dangerously', { alias: 'anon-1' }, true],
    ])('%s merges its source into the event person and marks it identified', (name, properties, allowIdentified) => {
        const intent = personIntent(event(name, { ...properties, $set: { plan: 'pro' } }), timestamp, options)

        expect(intent).toMatchObject({
            kind: 'merge',
            targetDistinctId: 'user-1',
            sourceDistinctId: 'anon-1',
            allowIdentifiedSources: allowIdentified,
            ops: { set: { plan: 'pro' }, isIdentified: true },
        })
    })

    it.each([
        ['an identify naming its own distinct id', '$identify', { $anon_distinct_id: 'user-1' }],
        ['an alias without an alias', '$create_alias', {}],
        ['an identify without an anonymous id', '$identify', {}],
        ['an ordinary event naming an alias', '$pageview', { alias: 'anon-1' }],
    ])('%s applies without marking the person identified', (_label, name, properties) => {
        const intent = personIntent(event(name, properties), timestamp, options)

        expect(intent.kind).toBe('apply')
        expect(intent.ops.isIdentified).toBeUndefined()
    })

    it.each([
        ['the target', 'anonymous', 'anon-1', { illegalDistinctId: 'anonymous', otherDistinctId: 'anon-1' }],
        ['the source', 'user-1', 'null', { illegalDistinctId: 'null', otherDistinctId: 'user-1' }],
        [
            'a NUL-bearing source',
            'user-1',
            'anon\u0000one',
            { illegalDistinctId: 'anon\u0000one', otherDistinctId: 'user-1' },
        ],
        [
            'an over-length source',
            'user-1',
            'x'.repeat(150) + '\u{1F600}'.repeat(300),
            { illegalDistinctId: 'x'.repeat(150) + '\u{1F600}'.repeat(300), otherDistinctId: 'user-1' },
        ],
    ])('an unmergeable id as %s applies with a warning and no identify', (_label, target, source, illegalMerge) => {
        const intent = personIntent(event('$identify', { $anon_distinct_id: source }, target), timestamp, options)

        expect(intent).toMatchObject({ kind: 'apply', illegalMerge })
        expect(intent.ops.isIdentified).toBeUndefined()
    })

    it.each([
        ['enabled', { lastSeenEnabled: true }, {}, Date.parse('2026-11-01T10:00:00Z')],
        ['disabled', { lastSeenEnabled: false }, {}, undefined],
        ['opted out by the event', { lastSeenEnabled: true }, { $update_person_last_seen_at: false }, undefined],
    ])('last-seen %s', (_label, lastSeen, properties, expected) => {
        const intent = personIntent(event('$pageview', properties), timestamp, { ...options, ...lastSeen })

        expect(intent.ops.lastSeenAtMs).toEqual(expected)
    })

    it('leaves only the unsets and last-seen once identity delivered a merge', () => {
        const ops = {
            ...extractEventOps(event('$identify', { $set: { a: 1 }, $set_once: { b: 2 }, $unset: ['c'] })),
            isIdentified: true,
            lastSeenAtMs: 1,
        }

        expect(opsAfterMerge(ops)).toMatchObject({
            set: {},
            setOnce: {},
            unset: ['c'],
            isIdentified: undefined,
            lastSeenAtMs: 1,
        })
    })

    it.each([
        ['a plain event', {}, {}, true],
        ['a denied event', { name: '$exception' }, {}, true],
        ['a $set', { $set: { a: 1 } }, {}, false],
        ['an unset', { $unset: ['a'] }, {}, false],
        ['an identify', {}, { isIdentified: true }, false],
        ['a last-seen', {}, { lastSeenAtMs: 1 }, false],
    ])('%s is empty=%s', (_label, properties, extra, empty) => {
        const { name, ...rest } = properties as { name?: string }
        const ops = { ...extractEventOps(event(name ?? '$pageview', rest)), ...extra }

        expect(isEmptyOps(ops)).toBe(empty)
    })
})
