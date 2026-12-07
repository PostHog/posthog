import { DateTime } from 'luxon'

import { cloneObject } from '~/common/utils/utils'
import { nestsDeeperThan } from '~/ingestion/common/utils/json-depth'
import { PluginEvent, Properties } from '~/plugin-scaffold'
import { InternalPerson } from '~/types'

/**
 * What one event asks of a person, extracted without consulting person
 * state: the ops as the event stated them. Interpretation of the event
 * (denylist, force semantics) happens here; what the ops mean given
 * current state is the store's concern: it writes them for the leader to
 * resolve authoritatively.
 */
export interface EventOps {
    /** $set values, as stated on the event. */
    set: Properties
    /** $set_once values for keys not shadowed by a $set on the same event. */
    setOnce: Properties
    /** $unset keys. */
    unset: string[]
    /** The event kind never writes person properties ($exception, $$heatmap). */
    denied: boolean
    /** PERSON_EVENTS or updateAllProperties: the leader writes even a change it would filter out on its own. */
    shouldForceUpdate: boolean
    /** The event asserts identity; OR-merged, never reverts. Set by the caller from event-kind context. */
    isIdentified?: boolean
    /** Hour-truncated last-seen candidate, epoch ms; max-merged. Set by the caller from its context. */
    lastSeenAtMs?: number
    /** The event name, for the leader's denylist and metrics attribution. */
    eventName: string
}

// These events are processed in a separate pipeline, so we don't allow person property updates
// because there is no ordering guaranteed across them with other person updates
const NO_PERSON_UPDATE_EVENTS = new Set(['$exception', '$$heatmap'])
const PERSON_EVENTS = new Set(['$identify', '$create_alias', '$merge_dangerously', '$set'])

/**
 * Extracts what an event asks of a person, without consulting person state.
 * A $set shadows a $set_once for the same key within the event (the set
 * would win at application anyway), and an event on the denylist yields
 * empty ops with `denied` set.
 */
export function extractEventOps(event: PluginEvent, updateAllProperties: boolean = false): EventOps {
    if (NO_PERSON_UPDATE_EVENTS.has(event.event)) {
        return {
            set: {},
            setOnce: {},
            unset: [],
            denied: true,
            shouldForceUpdate: false,
            eventName: event.event,
        }
    }

    const set: Properties = { ...(event.properties!['$set'] || {}) }
    const setOnce: Properties = {}
    Object.entries((event.properties!['$set_once'] || {}) as Properties).forEach(([key, value]) => {
        if (!(key in set)) {
            setOnce[key] = value
        }
    })
    const unsetProps = event.properties!['$unset']
    const unset: string[] = (Array.isArray(unsetProps) ? unsetProps : Object.keys(unsetProps || {})).filter(
        (key): key is string => typeof key === 'string'
    )

    return {
        set,
        setOnce,
        unset,
        denied: false,
        shouldForceUpdate: PERSON_EVENTS.has(event.event) || updateAllProperties,
        eventName: event.event,
    }
}

// serde_json in the leader refuses the 128th nested container, and the properties object is the first.
export const PERSON_PROPERTY_MAX_NESTING = 126

export interface NestingLimitedEvent {
    event: PluginEvent
    droppedKeys: string[]
}

/** A leader refusal discards the person's other queued updates along with the over-nested value. */
export function dropOverNestedPersonProperties(event: PluginEvent): NestingLimitedEvent {
    const droppedKeys: string[] = []
    let properties = event.properties
    for (const field of ['$set', '$set_once'] as const) {
        const values: unknown = properties?.[field]
        if (values === null || typeof values !== 'object' || Array.isArray(values)) {
            continue
        }
        const overNested = Object.keys(values).filter((key) =>
            nestsDeeperThan((values as Properties)[key], PERSON_PROPERTY_MAX_NESTING)
        )
        if (overNested.length === 0) {
            continue
        }
        const kept: Properties = { ...values }
        for (const key of overNested) {
            delete kept[key]
        }
        properties = { ...properties, [field]: kept }
        droppedKeys.push(...overNested)
    }
    return { event: properties === event.properties ? event : { ...event, properties }, droppedKeys }
}

/**
 * The person as it reads once the ops apply, as a copy: an unset drops a key
 * the person had, a set_once fills an absent one, identity never reverts and
 * last-seen only advances. The leader applies the same ops authoritatively,
 * and it alone decides whether they are worth a write.
 */
export function projectEventOps(ops: EventOps, person: InternalPerson): InternalPerson {
    const projected = cloneObject(person)
    // The denylist gates property writes only.
    if (!ops.denied) {
        for (const [key, value] of Object.entries(ops.setOnce)) {
            if (person.properties[key] === undefined) {
                projected.properties[key] = value
            }
        }
        Object.assign(projected.properties, ops.set)
        for (const key of ops.unset) {
            if (key in person.properties) {
                delete projected.properties[key]
            }
        }
    }
    if (ops.isIdentified) {
        projected.is_identified = true
    }
    if (ops.lastSeenAtMs !== undefined) {
        const candidate = DateTime.fromMillis(ops.lastSeenAtMs, { zone: 'utc' })
        if (!projected.last_seen_at || candidate > projected.last_seen_at) {
            projected.last_seen_at = candidate
        }
    }
    return projected
}

/**
 * Folds a later event's ops onto accumulated ops for the same person,
 * preserving sequential semantics per key: a set wins over any prior
 * state, the first set_once wins, an unset clears prior lanes, and a
 * value after an unset applies unconditionally (the key is definitely
 * absent). Identity ORs and last-seen max-merges, mirroring the leader's
 * merge rules.
 *
 * One event may pair an unset with a set or set_once of the same key.
 * Refinement resolves that pair against the snapshot (present means
 * gone, absent means the value lands), so the fold keeps both lanes as
 * a unit. A key's accumulated state is therefore a value, an unset, or
 * a snapshot-dependent pair.
 *
 * Returns null when composition would lose information: a later
 * set_once over a key already in the pair state needs "present resolves
 * one way, absent another with a different value", which no lane
 * combination expresses. The caller then cuts a segment, writing the
 * accumulated ops as their own leader call so authoritative refinement
 * happens between the two.
 */
export function foldOps(existing: EventOps, incoming: EventOps): EventOps | null {
    if (incoming.denied || existing.denied) {
        // The denylist gates property writes only — identity and
        // last-seen advance regardless, as on the leader. A denied op contributes its scalars and nothing else.
        const base = incoming.denied ? existing : incoming
        return {
            ...base,
            isIdentified: existing.isIdentified || incoming.isIdentified ? true : undefined,
            lastSeenAtMs: mergeLastSeenMs(existing.lastSeenAtMs, incoming.lastSeenAtMs),
        }
    }

    const states = keyStates(existing)
    for (const [key, op] of keyStates(incoming)) {
        const next = foldKey(states.get(key), op)
        if (next === null) {
            return null
        }
        states.set(key, next)
    }

    const set: Properties = {}
    const setOnce: Properties = {}
    const unset: string[] = []
    for (const [key, state] of states) {
        if (state.kind === 'unset' || state.kind === 'pair') {
            unset.push(key)
        }
        if (state.kind === 'value' || state.kind === 'pair') {
            ;(state.lane === 'set' ? set : setOnce)[key] = state.value
        }
    }

    return {
        set,
        setOnce,
        unset,
        denied: false,
        shouldForceUpdate: existing.shouldForceUpdate || incoming.shouldForceUpdate,
        isIdentified: existing.isIdentified || incoming.isIdentified ? true : undefined,
        lastSeenAtMs: mergeLastSeenMs(existing.lastSeenAtMs, incoming.lastSeenAtMs),
        eventName: incoming.eventName,
    }
}

/**
 * One key's accumulated (or incoming) state: a pending value in one of
 * the two lanes, a pending unset, or the snapshot-dependent pair of
 * both from a single event.
 */
type KeyState =
    | { kind: 'value'; lane: 'set' | 'setOnce'; value: unknown }
    | { kind: 'unset' }
    | { kind: 'pair'; lane: 'set' | 'setOnce'; value: unknown }

/** An EventOps decomposed per key, in set, setOnce, unset order. */
function keyStates(ops: EventOps): Map<string, KeyState> {
    const states = new Map<string, KeyState>()
    const unset = new Set(ops.unset)
    for (const [key, value] of Object.entries(ops.set)) {
        states.set(key, { kind: unset.has(key) ? 'pair' : 'value', lane: 'set', value })
    }
    for (const [key, value] of Object.entries(ops.setOnce)) {
        states.set(key, { kind: unset.has(key) ? 'pair' : 'value', lane: 'setOnce', value })
    }
    for (const key of ops.unset) {
        if (!states.has(key)) {
            states.set(key, { kind: 'unset' })
        }
    }
    return states
}

/**
 * The per-key transition table: what the accumulated state becomes when
 * a later event's op for the same key lands on it. `null` means the
 * composition is not representable and the caller must cut a segment.
 *
 * Two facts drive every row. A plain set or unset is unconditional, so
 * it supersedes whatever is pending. A set_once and a pair are
 * snapshot-dependent — set_once applies only where the key is absent,
 * a pair resolves to gone where present and to its value where absent —
 * so their outcome over pending state follows from what that state
 * guarantees about the key: a pending value guarantees present, a
 * pending unset guarantees absent, and a pending pair guarantees
 * nothing, which is why a snapshot-dependent op over it must segment.
 */
function foldKey(state: KeyState | undefined, op: KeyState): KeyState | null {
    if (op.kind === 'value' && op.lane === 'set') {
        return op
    }
    if (op.kind === 'unset') {
        return op
    }
    // op is a set_once or a pair; both resolve against the pending state.
    switch (state?.kind) {
        case undefined:
            return op
        case 'value':
            // Present is guaranteed: a set_once loses to the first
            // value, a pair resolves to gone.
            return op.kind === 'value' ? state : { kind: 'unset' }
        case 'unset':
            // Absent is guaranteed: either op's value applies
            // unconditionally.
            return { kind: 'value', lane: 'set', value: op.value }
        case 'pair':
            return null
    }
}

function mergeLastSeenMs(a: number | undefined, b: number | undefined): number | undefined {
    if (a === undefined && b === undefined) {
        return undefined
    }
    return Math.max(a ?? -Infinity, b ?? -Infinity)
}
