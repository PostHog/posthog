import posthog from 'posthog-js'

import type { PeopleOrderApi } from '../../generated/api.schemas'

/**
 * Usage tracking for the people list. Clicks have no event here: autocapture records them, and the elements carry
 * `data-attr` values that name them.
 */

// pinned: event names and property keys and values. Dashboards, insights and usage analysis read them, so a rename
// breaks them.
const EVENTS = {
    listLoaded: 'llma people list loaded',
    readFailed: 'llma people read failed',
} as const

export interface PeopleListLoaded {
    count: number
    order: PeopleOrderApi
    includeAnonymous: boolean
    loadMs: number
}

export interface PeopleReadFailed {
    read: 'list' | 'first_seen' | 'new_count'
}

export const peopleTracking = {
    /**
     * Sent each time a page answers: when the list opens, when its filters, order or date range change, when it steps
     * to another page, and when it reloads. `count` counts the people of every page, `order` is the order the server
     * applied, and `load_ms` is the wait for this page.
     */
    listLoaded: ({ count, order, includeAnonymous, loadMs }: PeopleListLoaded): void => {
        posthog.capture(EVENTS.listLoaded, { count, order, include_anonymous: includeAnonymous, load_ms: loadMs })
    },
    /** Sent each time a read fails: a page of the list, the first seen of its people, or the count of new people. */
    readFailed: ({ read }: PeopleReadFailed): void => {
        posthog.capture(EVENTS.readFailed, { read })
    },
}
