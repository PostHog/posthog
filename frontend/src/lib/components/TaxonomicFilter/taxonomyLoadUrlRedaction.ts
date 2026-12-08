import type { BeforeSendFn } from 'posthog-js'

// pinned: analytics event name and properties, read by the picker speed dashboard. Renaming breaks it.
export const TAXONOMY_LIST_LOADED_EVENT = 'taxonomy list loaded'

// A page's URL or path can hold a person's email: a legacy dashboard keeps filter values in the query string, and a
// person's page has the distinct ID in its path. The timing event carries the scene name instead, so it drops every
// URL, path and host the SDK adds, the session's entry page included.
const PAGE_PROPERTY = /(url|referrer|pathname|host|referring_domain)$/i

export const stripTaxonomyLoadUrls: BeforeSendFn = (event) => {
    if (event?.event !== TAXONOMY_LIST_LOADED_EVENT || !event.properties) {
        return event
    }
    const properties = Object.fromEntries(Object.entries(event.properties).filter(([key]) => !PAGE_PROPERTY.test(key)))
    return { ...event, properties }
}
