import posthog, { type BeforeSendFn } from 'posthog-js'

import { TaxonomicFilterGroupType } from './types'

// pinned: analytics event name and properties, read by the picker speed dashboard. Renaming breaks it.
export const TAXONOMY_LIST_LOADED_EVENT = 'taxonomy list loaded'

export type TaxonomyPickerName = 'taxonomic_filter' | 'dashboards_v2'
export type TaxonomyLoadKind = 'event' | 'person' | 'cohort'
/** `open` is the list shown before anything is typed, `search` answers typed text, `coverage` is the dashboards v2 sample of recent events. */
export type TaxonomyLoadPhase = 'open' | 'search' | 'coverage'
/** `stale` shows a cached list at once and refreshes it. `shared` waits on a request another picker already sent. */
export type TaxonomyLoadCache = 'hit' | 'stale' | 'shared' | 'miss'

export type TaxonomyLoad = {
    picker: TaxonomyPickerName
    kind: TaxonomyLoadKind
    phase: TaxonomyLoadPhase
    cache: TaxonomyLoadCache
    durationMs: number
    resultCount: number
}

const KIND_OF_GROUP: Partial<Record<TaxonomicFilterGroupType, TaxonomyLoadKind>> = {
    [TaxonomicFilterGroupType.EventProperties]: 'event',
    [TaxonomicFilterGroupType.PersonProperties]: 'person',
    [TaxonomicFilterGroupType.Cohorts]: 'cohort',
}

export function taxonomyLoadKind(groupType: TaxonomicFilterGroupType | string): TaxonomyLoadKind | undefined {
    return KIND_OF_GROUP[groupType as TaxonomicFilterGroupType]
}

// A coarse size instead of the exact count, so the event does not carry a project's real totals.
function sizeBucket(count: number): '0' | '1-9' | '10-99' | '100+' {
    return count === 0 ? '0' : count < 10 ? '1-9' : count < 100 ? '10-99' : '100+'
}

export function captureTaxonomyLoad({ picker, kind, phase, cache, durationMs, resultCount }: TaxonomyLoad): void {
    posthog.capture(TAXONOMY_LIST_LOADED_EVENT, {
        picker,
        kind,
        phase,
        cache,
        time_to_see_data_ms: Math.round(durationMs),
        result_size: sizeBucket(resultCount),
    })
}

// A legacy dashboard keeps its filter values, such as a person's email, in the URL's query string. The SDK adds
// several URLs to each event (the current page, the session's entry page, the referrer). The timing dashboard only
// needs the page, so this event drops the query string and fragment from every one of them.
const URL_PROPERTY = /(url|referrer)$/i

export const stripTaxonomyLoadUrls: BeforeSendFn = (event) => {
    if (event?.event !== TAXONOMY_LIST_LOADED_EVENT || !event.properties) {
        return event
    }
    const properties = Object.fromEntries(
        Object.entries(event.properties).map(([key, value]) => [
            key,
            URL_PROPERTY.test(key) && typeof value === 'string' ? value.split(/[?#]/)[0] : value,
        ])
    )
    return { ...event, properties }
}
