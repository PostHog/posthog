import { DateTime } from 'luxon'

import { PluginEvent, Properties } from '~/plugin-scaffold'
import { InternalPerson } from '~/types'

import {
    EventOps,
    PERSON_PROPERTY_MAX_NESTING,
    dropOverNestedPersonProperties,
    extractEventOps,
    foldOps,
    projectEventOps,
} from './person-update'

const pluginEvent = (event: string, properties: Properties): PluginEvent => ({ event, properties }) as PluginEvent

const personWith = (properties: Properties, overrides: Partial<InternalPerson> = {}): InternalPerson =>
    ({ properties, is_identified: false, last_seen_at: null, ...overrides }) as InternalPerson

describe('person-update', () => {
    describe('dropOverNestedPersonProperties', () => {
        const nested = (levels: number): unknown => {
            let value: unknown = 'leaf'
            for (let i = 0; i < levels; i++) {
                value = i % 2 === 0 ? [value] : { k: value }
            }
            return value
        }

        it.each([
            ['keeps a value at the leader limit', PERSON_PROPERTY_MAX_NESTING, []],
            ['drops a value one level past the leader limit', PERSON_PROPERTY_MAX_NESTING + 1, ['deep']],
        ])('%s, in $set and $set_once', (_label, levels, dropped) => {
            const event = pluginEvent('pageview', {
                $set: { plan: 'pro', deep: nested(levels) },
                $set_once: { first: 'a', deep: nested(levels) },
            })

            const result = dropOverNestedPersonProperties(event)

            expect(result.droppedKeys).toEqual([...dropped, ...dropped])
            expect(Object.keys(result.event.properties!.$set)).toEqual(dropped.length ? ['plan'] : ['plan', 'deep'])
            expect(Object.keys(result.event.properties!.$set_once)).toEqual(
                dropped.length ? ['first'] : ['first', 'deep']
            )
            expect(event.properties!.$set.deep).toBeDefined()
        })

        it.each(['$set', '$set_once'])('drops an over-nested value from an array-shaped %s', (field) => {
            const event = pluginEvent('pageview', { [field]: ['plain', nested(PERSON_PROPERTY_MAX_NESTING + 1)] })

            const result = dropOverNestedPersonProperties(event)

            expect(result.droppedKeys).toEqual(['1'])
            const ops = extractEventOps(result.event)
            expect({ ...ops.set, ...ops.setOnce }).toEqual({ '0': 'plain' })
        })
    })

    describe('extractEventOps', () => {
        it('drops a $set_once for a key the same event sets', () => {
            const ops = extractEventOps(
                pluginEvent('pageview', { $set: { a: 'set' }, $set_once: { a: 'once', b: 'once' } })
            )

            expect(ops).toMatchObject({ set: { a: 'set' }, setOnce: { b: 'once' } })
        })

        it.each([
            ['an array', ['a', 'b']],
            ['an object', { a: '', b: '' }],
            ['an array with a key that is not a string', ['a', 7, 'b']],
        ])('reads $unset from %s', (_label, $unset) => {
            expect(extractEventOps(pluginEvent('pageview', { $unset })).unset).toEqual(['a', 'b'])
        })

        it.each([
            ['$identify', false, true],
            ['$create_alias', false, true],
            ['$merge_dangerously', false, true],
            ['$set', false, true],
            ['pageview', false, false],
            ['pageview', true, true],
        ])('%s with update-all %p asks the leader to force the write: %p', (event, updateAllProperties, forced) => {
            const ops = extractEventOps(pluginEvent(event, { $set: { $browser: 'Chrome' } }), updateAllProperties)

            expect(ops.shouldForceUpdate).toBe(forced)
        })

        it.each(['$exception', '$$heatmap'])('%s carries no property ops, even with update-all', (event) => {
            expect(extractEventOps(pluginEvent(event, { $set: { a: '1' }, $unset: ['b'] }), true)).toEqual({
                set: {},
                setOnce: {},
                unset: [],
                denied: true,
                shouldForceUpdate: false,
                eventName: event,
            })
        })
    })

    describe('projectEventOps', () => {
        const eventOps = (overrides: Partial<EventOps>): EventOps => ({
            set: {},
            setOnce: {},
            unset: [],
            denied: false,
            shouldForceUpdate: false,
            eventName: 'pageview',
            ...overrides,
        })

        it.each([
            ['sets new and changed keys', { set: { a: 'new', b: 'added' } }, { a: 'old' }, { a: 'new', b: 'added' }],
            [
                'fills a set_once only where the key is absent',
                { setOnce: { a: 'x', b: 'y' } },
                { a: 1 },
                { a: 1, b: 'y' },
            ],
            ['keeps a null under a set_once', { setOnce: { a: 'x' } }, { a: null }, { a: null }],
            ['drops a key it unsets', { unset: ['a', 'missing'] }, { a: 1, b: 2 }, { b: 2 }],
            ['drops a present key the same event also sets', { set: { a: 'x' }, unset: ['a'] }, { a: 1 }, {}],
            [
                'keeps the value of an absent key the same event also unsets',
                { set: { a: 'x' }, unset: ['a'] },
                {},
                { a: 'x' },
            ],
            [
                'applies a key the leader filters on its own',
                { set: { $browser: 'Firefox' } },
                { $browser: 'Chrome' },
                { $browser: 'Firefox' },
            ],
            ['ignores the properties of a denied event', { denied: true, set: { a: 'x' } }, { a: 1 }, { a: 1 }],
        ] as [string, Partial<EventOps>, Properties, Properties][])('%s', (_label, ops, properties, expected) => {
            expect(projectEventOps(eventOps(ops), personWith(properties)).properties).toEqual(expected)
        })

        it('leaves the person it was given unchanged', () => {
            const person = personWith({ a: 'old' })

            projectEventOps(eventOps({ set: { a: 'new' }, isIdentified: true, lastSeenAtMs: 3_600_000 }), person)

            expect(person).toEqual(personWith({ a: 'old' }))
        })

        it.each([
            ['identifies an unidentified person', true, false, true],
            ['never reverts identification', undefined, true, true],
            ['leaves an unidentified person alone', undefined, false, false],
        ])('%s', (_label, isIdentified, before, after) => {
            const person = personWith({}, { is_identified: before })

            expect(projectEventOps(eventOps({ isIdentified }), person).is_identified).toBe(after)
        })

        it.each([
            ['records the first last_seen_at', null, 3_600_000, 3_600_000],
            ['advances last_seen_at', 3_600_000, 7_200_000, 7_200_000],
            ['never moves last_seen_at back', 7_200_000, 3_600_000, 7_200_000],
        ])('%s', (_label, before, lastSeenAtMs, after) => {
            const person = personWith({}, { last_seen_at: before === null ? null : DateTime.fromMillis(before) })

            expect(projectEventOps(eventOps({ lastSeenAtMs }), person).last_seen_at?.toMillis()).toBe(after)
        })

        it('a denied event still advances identity and last_seen_at', () => {
            const projected = projectEventOps(
                eventOps({ denied: true, isIdentified: true, lastSeenAtMs: 3_600_000 }),
                personWith({})
            )

            expect(projected.is_identified).toBe(true)
            expect(projected.last_seen_at?.toMillis()).toBe(3_600_000)
        })
    })

    describe('fold equivalence', () => {
        // Deterministic PRNG (mulberry32): the sweep must reproduce
        // identically on every run.
        const mulberry32 = (seed: number) => (): number => {
            seed = (seed + 0x6d2b79f5) | 0
            let t = Math.imul(seed ^ (seed >>> 15), 1 | seed)
            t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
            return ((t ^ (t >>> 14)) >>> 0) / 4294967296
        }

        const KEYS = ['k1', 'k2', 'k3']

        const randomProps = (rand: () => number): Record<string, string> =>
            Object.fromEntries(KEYS.filter(() => rand() < 0.4).map((k) => [k, `v${Math.floor(rand() * 4)}`]))

        const randomOps = (rand: () => number): EventOps => {
            const set = randomProps(rand)
            const setOnce = Object.fromEntries(Object.entries(randomProps(rand)).filter(([k]) => !(k in set)))
            return {
                set,
                // extractEventOps guarantees an event's set_once keys are
                // not among its set keys; the generator upholds the same
                // invariant so the sweep covers reachable shapes only.
                setOnce,
                unset: KEYS.filter(() => rand() < 0.25),
                denied: false,
                shouldForceUpdate: false,
                isIdentified: rand() < 0.2 ? true : undefined,
                lastSeenAtMs: rand() < 0.3 ? 3_600_000 * (1 + Math.floor(rand() * 3)) : undefined,
                eventName: '$set',
            }
        }

        // This is the algebra the personhog store stakes its correctness
        // on: folding a person's ops across a batch and applying the
        // fold once must land on the same state as applying each event
        // sequentially against evolving state, for every interleaving of
        // set, set_once, and unset over shared keys.
        it('folding into segments then projecting each matches projecting every op sequentially', () => {
            const rand = mulberry32(20260807)
            let segmentedRounds = 0
            for (let round = 0; round < 500; round++) {
                const baseProps = randomProps(rand)
                const opsList = Array.from({ length: 2 + Math.floor(rand() * 4) }, () => randomOps(rand))

                let sequential = personWith({ ...baseProps })
                let seqIdentified = false
                let seqLastSeen: number | null = null
                for (const o of opsList) {
                    sequential = projectEventOps(o, sequential)
                    seqIdentified = seqIdentified || o.isIdentified === true
                    if (o.lastSeenAtMs !== undefined) {
                        seqLastSeen = Math.max(seqLastSeen ?? 0, o.lastSeenAtMs)
                    }
                }

                // Exactly the store's lane discipline: fold onto the last
                // segment, cut a new one when the composition is not
                // representable, write segments in order.
                const segments: EventOps[] = [opsList[0]]
                for (const o of opsList.slice(1)) {
                    const folded = foldOps(segments[segments.length - 1], o)
                    if (folded === null) {
                        segments.push(o)
                    } else {
                        segments[segments.length - 1] = folded
                    }
                }
                if (segments.length > 1) {
                    segmentedRounds++
                }

                let candidate = personWith({ ...baseProps })
                let candIdentified = false
                let candLastSeen: number | null = null
                for (const seg of segments) {
                    candidate = projectEventOps(seg, candidate)
                    candIdentified = candIdentified || seg.isIdentified === true
                    if (seg.lastSeenAtMs !== undefined) {
                        candLastSeen = Math.max(candLastSeen ?? 0, seg.lastSeenAtMs)
                    }
                }

                const context = { round, baseProps, opsList }
                expect({ ...context, out: candidate.properties }).toEqual({
                    ...context,
                    out: sequential.properties,
                })
                expect(candIdentified).toBe(seqIdentified)
                expect(candLastSeen).toBe(seqLastSeen)
            }
            // The sweep must actually exercise the segmentation path, or
            // the null branch is dead weight it never validates.
            expect(segmentedRounds).toBeGreaterThan(0)
        })
    })

    describe('foldOps', () => {
        const eventOps = (properties: Record<string, unknown>, event = '$set') =>
            extractEventOps({ event, properties } as any)

        const fold = (existing: EventOps, incoming: EventOps): EventOps => {
            const folded = foldOps(existing, incoming)
            expect(folded).not.toBeNull()
            return folded!
        }

        it('preserves sequential semantics per key across folded events', () => {
            // set shadows a pending set_once; among set_onces the first
            // wins; an unset clears both lanes; a set_once after an unset
            // becomes an unconditional set.
            let acc = eventOps({ $set_once: { plan: 'first', keep: 'kept' } })
            acc = fold(acc, eventOps({ $set: { plan: 'shadowing' }, $set_once: { keep: 'second-loses' } }))
            acc = fold(acc, eventOps({ $unset: ['gone', 'revived'] }))
            acc = fold(acc, eventOps({ $set_once: { revived: 'promoted' } }))

            expect(acc.set).toEqual({ plan: 'shadowing', revived: 'promoted' })
            expect(acc.setOnce).toEqual({ keep: 'kept' })
            expect(acc.unset).toEqual(['gone'])
        })

        it('a later set supersedes a pending unset for its key', () => {
            const acc = fold(eventOps({ $unset: ['a'] }), eventOps({ $set: { a: 'back' } }))
            expect(acc.set).toEqual({ a: 'back' })
            expect(acc.unset).toEqual([])
        })

        it('a same-event value and unset pair rides the fold whole', () => {
            // The pair's outcome is snapshot-dependent (present resolves
            // to gone, absent to the value), so both lanes must survive
            // for refinement to decide — dropping either loses one branch.
            const acc = fold(eventOps({ $set: { other: 'x' } }), eventOps({ $set_once: { k: 'v' }, $unset: ['k'] }))
            expect(acc.setOnce).toEqual({ k: 'v' })
            expect(acc.unset).toEqual(['k'])
        })

        it('a pair over pending value state resolves to a plain unset', () => {
            // Pending state guarantees the key present at refinement, so
            // the pair's present branch (gone) is the only reachable one.
            const acc = fold(eventOps({ $set: { k: 'pending' } }), eventOps({ $set_once: { k: 'v' }, $unset: ['k'] }))
            expect(acc.set).toEqual({})
            expect(acc.setOnce).toEqual({})
            expect(acc.unset).toEqual(['k'])
        })

        it.each([
            ['a set_once', { $set_once: { k: 'later' } }],
            ['another pair', { $set_once: { k: 'later' }, $unset: ['k'] }],
        ])('%s over a pending pair cuts a segment', (_label, later) => {
            // "Present resolves one way, absent another with a different
            // value" has no lane representation; the caller must write the
            // accumulated ops and fold onward from the incoming event.
            const pair = eventOps({ $set_once: { k: 'v' }, $unset: ['k'] })
            expect(foldOps(pair, eventOps(later))).toBeNull()
        })

        it('identity ORs and last-seen max-merges, mirroring the leader', () => {
            const first = eventOps({})
            first.isIdentified = true
            first.lastSeenAtMs = 7_200_000
            const second = eventOps({})
            second.lastSeenAtMs = 3_600_000

            const acc = fold(first, second)
            expect(acc.isIdentified).toBe(true)
            expect(acc.lastSeenAtMs).toEqual(7_200_000)
        })

        it('denied events contribute nothing in either direction', () => {
            const denied = eventOps({ $set: { a: '1' } }, '$exception')
            const real = eventOps({ $set: { b: '2' } })
            expect(foldOps(real, denied)).toEqual(real)
            expect(foldOps(denied, real)).toEqual(real)
        })

        describe('exhaustive single-key transition table', () => {
            const K = 'k'
            type Shape = Record<string, unknown> | null
            // Every reachable accumulated state, named by the ops that
            // produce it, and every per-key shape one event can carry.
            const STATES: [string, Shape][] = [
                ['empty', null],
                ['pending set', { $set: { [K]: 'p-set' } }],
                ['pending set_once', { $set_once: { [K]: 'p-once' } }],
                ['pending unset', { $unset: [K] }],
                ['pending set pair', { $set: { [K]: 'p-pair' }, $unset: [K] }],
                ['pending set_once pair', { $set_once: { [K]: 'p-pair' }, $unset: [K] }],
            ]
            const INCOMING: [string, Record<string, unknown>][] = [
                ['set', { $set: { [K]: 'i-set' } }],
                ['set_once', { $set_once: { [K]: 'i-once' } }],
                ['unset', { $unset: [K] }],
                ['set pair', { $set: { [K]: 'i-pair' }, $unset: [K] }],
                ['set_once pair', { $set_once: { [K]: 'i-pair' }, $unset: [K] }],
            ]
            // The pair state is the one place composition can lose
            // information, and only under an incoming op that is itself
            // snapshot-dependent for the key.
            const SEGMENTS = new Set(
                ['pending set pair', 'pending set_once pair'].flatMap((s) =>
                    ['set_once', 'set pair', 'set_once pair'].map((i) => `${s}|${i}`)
                )
            )
            const CASES = STATES.flatMap(([stateLabel, stateProps]) =>
                INCOMING.flatMap(([inLabel, inProps]) =>
                    [
                        ['absent', {}],
                        ['present', { [K]: 'existing' }],
                    ].map(([snapLabel, snapshot]) => [stateLabel, inLabel, snapLabel, stateProps, inProps, snapshot])
                )
            ) as [string, string, string, Shape, Record<string, unknown>, Properties][]

            const applySequentially = (events: Record<string, unknown>[], snapshot: Properties): Properties => {
                let personState = personWith({ ...snapshot })
                for (const properties of events) {
                    personState = projectEventOps(eventOps(properties), personState)
                }
                return personState.properties
            }

            it.each(CASES)(
                '%s then %s over %s key: fold matches sequential application',
                (stateLabel, inLabel, _snapLabel, stateProps, inProps, snapshot) => {
                    const events = stateProps === null ? [inProps] : [stateProps, inProps]
                    const sequential = applySequentially(events, snapshot)

                    const accumulated = eventOps(stateProps ?? {})
                    const folded = foldOps(accumulated, eventOps(inProps))

                    if (folded === null) {
                        expect(SEGMENTS.has(`${stateLabel}|${inLabel}`)).toBe(true)
                        // A cut segment writes each side as its own leader
                        // call, which is the sequential application above
                        // by construction — nothing further to assert.
                        return
                    }
                    expect(SEGMENTS.has(`${stateLabel}|${inLabel}`)).toBe(false)
                    let personState = personWith({ ...snapshot })
                    personState = projectEventOps(folded, personState)
                    expect(personState.properties).toEqual(sequential)
                }
            )
        })

        it('a denied event still contributes its identity and last-seen scalars', () => {
            // The denylist gates property writes only; the
            // leader advances the scalars regardless of event kind.
            const denied = eventOps({ $set: { a: '1' } }, '$exception')
            denied.lastSeenAtMs = 7_200_000
            denied.isIdentified = true
            const real = eventOps({ $set: { b: '2' } })

            const acc = fold(real, denied)
            expect(acc.set).toEqual(real.set)
            expect(acc.isIdentified).toBe(true)
            expect(acc.lastSeenAtMs).toBe(7_200_000)
        })
    })
})
