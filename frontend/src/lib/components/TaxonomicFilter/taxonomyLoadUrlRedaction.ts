import type { BeforeSendFn } from 'posthog-js'

// pinned: analytics event name and properties, read by the picker speed dashboard. Renaming breaks it.
export const TAXONOMY_LIST_LOADED_EVENT = 'taxonomy list loaded'

// Everything else is dropped, so a field the SDK or other code adds later, such as a landing page's ad click ID or a
// billing amount, never reaches this event.
const KEPT_PROPERTIES = new Set([
    'picker',
    'kind',
    'phase',
    'cache',
    'time_to_see_data_ms',
    'result_size',
    'scene',
    'token',
    '$insert_id',
    '$time',
    '$lib',
    '$lib_version',
    '$groups',
    '$browser',
    '$os',
    '$device_type',
])

const KEPT_GROUPS = new Set(['organization', 'project'])

export const limitTaxonomyLoadProperties: BeforeSendFn = (event) => {
    if (event?.event !== TAXONOMY_LIST_LOADED_EVENT || !event.properties) {
        return event
    }
    const properties = Object.fromEntries(Object.entries(event.properties).filter(([key]) => KEPT_PROPERTIES.has(key)))
    // The `instance` group is keyed by the site URL, which can be a self-hosted install's private address.
    const groups = properties.$groups
    if (groups && typeof groups === 'object') {
        properties.$groups = Object.fromEntries(Object.entries(groups).filter(([type]) => KEPT_GROUPS.has(type)))
    }
    // Only the event itself goes out, so the SDK's `$set` and `$set_once` profile updates stay off it.
    // Ingestion stores the request IP as `$ip` only when the event sends none, so a loopback placeholder keeps the
    // real IP off the event. Capture uses the same placeholder for internal events.
    // The user, session, window and device IDs are dropped, and the event's own ID stands in for the distinct ID with
    // person processing off, so a timing sample cannot be linked to a person or a session.
    return {
        event: event.event,
        uuid: event.uuid,
        timestamp: event.timestamp,
        properties: {
            ...properties,
            distinct_id: event.uuid,
            $process_person_profile: false,
            $ip: '127.0.0.1',
            $geoip_disable: true,
        },
    }
}
