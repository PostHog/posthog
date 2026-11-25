import posthog from 'posthog-js'

import type { PeopleOrderApi } from '../../generated/api.schemas'

/**
 * Usage tracking for the people list and its person drawer. Clicks have no event here: autocapture records them, and the elements carry
 * `data-attr` values that name them.
 */

// pinned: event names and property keys and values. Dashboards, insights and usage analysis read them, so a rename
// breaks them.
const EVENTS = {
    listLoaded: 'llma people list loaded',
    readFailed: 'llma people read failed',
    personOpened: 'llma person opened',
} as const

export interface PeopleListLoaded {
    count: number
    order: PeopleOrderApi
    includeAnonymous: boolean
    loadMs: number
}

export interface PeopleReadFailed {
    read: 'list' | 'person' | 'recent_traces' | 'recent_sessions' | 'first_seen' | 'new_count'
}

export interface PersonOpened {
    trigger: 'row' | 'url'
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
    /**
     * Sent each time a read fails: a page of the list, the first seen of its people, the count of new people, or the
     * drawer's person, recent traces or recent sessions. First seen is also read for the person open in the drawer when
     * they are off the page. A person the range does not hold, and a read the drawer replaced or closed, send nothing.
     */
    readFailed: ({ read }: PeopleReadFailed): void => {
        posthog.capture(EVENTS.readFailed, { read })
    },
    /**
     * Sent each time a person opens in the drawer. `trigger` is `row` when the person opened them from the list, and
     * `url` when the page opened with them already in the URL, such as from a shared link, or Back returned to them.
     */
    personOpened: ({ trigger }: PersonOpened): void => {
        posthog.capture(EVENTS.personOpened, { trigger })
    },
}
