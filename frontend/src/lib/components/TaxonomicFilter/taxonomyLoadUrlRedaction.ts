import type { BeforeSendFn } from 'posthog-js'

// pinned: analytics event name and properties, read by the picker speed dashboard. Renaming breaks it.
export const TAXONOMY_LIST_LOADED_EVENT = 'taxonomy list loaded'

const TIMING_PROPERTIES = new Set([
    'picker',
    'kind',
    'phase',
    'cache',
    'time_to_see_data_ms',
    'result_size',
    'scene',
    'token',
    'distinct_id',
])

// A page's URL or path can hold a person's email: a legacy dashboard keeps filter values in the query string, and a
// person's page has the distinct ID in its path. The timing event carries the scene name instead.
const PAGE_PROPERTY = /(url|referrer|pathname|host|referring_domain)$/i

/** The timing event keeps its own fields and the SDK's `$` metadata, so properties that other code registers for
 * every event, such as billing amounts, stay out of it. */
export const limitTaxonomyLoadProperties: BeforeSendFn = (event) => {
    if (event?.event !== TAXONOMY_LIST_LOADED_EVENT || !event.properties) {
        return event
    }
    const properties = Object.fromEntries(
        Object.entries(event.properties).filter(([key]) =>
            key.startsWith('$') ? !PAGE_PROPERTY.test(key) : TIMING_PROPERTIES.has(key)
        )
    )
    return { ...event, properties }
}
