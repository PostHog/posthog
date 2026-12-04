import { DateTime } from 'luxon'

import { isDistinctIdUnmergeable } from '~/common/persons/person-utils'
import { PluginEvent } from '~/plugin-scaffold'

import { EventOps, extractEventOps } from './person-update'

export interface PersonIntentOptions {
    updateAllProperties: boolean
    lastSeenEnabled: boolean
}

export interface IllegalMerge {
    illegalDistinctId: string
    otherDistinctId: string
}

/**
 * What one event asks of its person, decided from the event alone.
 *
 * - `apply`: write the event's ops to the person of its distinct id, creating the person when there is none.
 * - `merge`: merge the source's person into the target's, then write the ops.
 */
export type PersonIntent =
    | { kind: 'apply'; ops: EventOps; illegalMerge?: IllegalMerge }
    | {
          kind: 'merge'
          ops: EventOps
          targetDistinctId: string
          sourceDistinctId: string
          /** $merge_dangerously merges already-identified sources; $identify and $create_alias do not. */
          allowIdentifiedSources: boolean
      }

function mergeSource(event: PluginEvent): string | null {
    const properties = event.properties ?? {}
    if (['$create_alias', '$merge_dangerously'].includes(event.event) && properties['alias']) {
        return String(properties['alias'])
    }
    if (event.event === '$identify' && '$anon_distinct_id' in properties) {
        return String(properties['$anon_distinct_id'])
    }
    return null
}

/**
 * The event's intent. A merge between two legal, different distinct ids marks the person identified
 * whatever the merge then decides; an illegal pair only warns, and the event applies as a plain one.
 */
export function personIntent(event: PluginEvent, timestamp: DateTime, options: PersonIntentOptions): PersonIntent {
    const ops = extractEventOps(event, options.updateAllProperties)
    if (options.lastSeenEnabled && event.properties?.['$update_person_last_seen_at'] !== false) {
        ops.lastSeenAtMs = timestamp.startOf('hour').toMillis()
    }

    const targetDistinctId = String(event.distinct_id)
    const sourceDistinctId = mergeSource(event)
    if (sourceDistinctId === null || sourceDistinctId === targetDistinctId) {
        return { kind: 'apply', ops }
    }
    if (isDistinctIdUnmergeable(targetDistinctId)) {
        return {
            kind: 'apply',
            ops,
            illegalMerge: { illegalDistinctId: targetDistinctId, otherDistinctId: sourceDistinctId },
        }
    }
    if (isDistinctIdUnmergeable(sourceDistinctId)) {
        return {
            kind: 'apply',
            ops,
            illegalMerge: { illegalDistinctId: sourceDistinctId, otherDistinctId: targetDistinctId },
        }
    }
    ops.isIdentified = true
    return {
        kind: 'merge',
        ops,
        targetDistinctId,
        sourceDistinctId,
        allowIdentifiedSources: event.event === '$merge_dangerously',
    }
}

/**
 * The ops still owed after identity settled a merge: identity writes the event's $set, $set_once and
 * the identified flip to the survivor on every settled path, so only the unsets and last-seen remain.
 */
export function opsAfterMerge(ops: EventOps): EventOps {
    return { ...ops, set: {}, setOnce: {}, isIdentified: undefined }
}

export function isEmptyOps(ops: EventOps): boolean {
    return (
        Object.keys(ops.set).length === 0 &&
        Object.keys(ops.setOnce).length === 0 &&
        ops.unset.length === 0 &&
        ops.isIdentified !== true &&
        ops.lastSeenAtMs === undefined
    )
}
