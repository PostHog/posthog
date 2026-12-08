import { ApiConfig } from 'lib/api'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'

import { eventsValuesRetrieve, propertyDefinitionsList } from '~/generated/core/api'
import { PropertyDefinitionsListType } from '~/generated/core/api.schemas'
import { performQuery } from '~/queries/query'
import { type HogQLQuery, NodeKind } from '~/queries/schema/schema-general'
import { getCoreFilterDefinition } from '~/taxonomy/helpers'

import { cohortsList } from 'products/cohorts/frontend/generated/api'

import type {
    TaxonomyItem,
    TaxonomyKind,
    TaxonomyList,
    TaxonomyPickerVariant,
    TaxonomyValueType,
    TaxonomyValuesLoader,
} from '../pickers/taxonomy'

/** Sampling keeps the query cheap on a busy project: it reads a capped number of rows, never the whole window. */

type Source = 'event' | 'person'

const SAMPLE = {
    event: { column: 'properties', window: '1 DAY', rows: 20_000 },
    // Person properties ride on events, so a shorter window already holds plenty of people.
    person: { column: 'person.properties', window: '1 HOUR', rows: 5_000 },
} as const

/** Keys to keep from the sample. More than a person scrolls through. */
const SAMPLED_KEYS = 300
/** Keys per definitions lookup, few enough to fit in one request's URL. */
const LOOKUP_KEYS = 100
/** The list shows without the sample, so this only stops a stuck sample from showing as loading forever. */
const SAMPLE_DEADLINE_MS = 30_000
const DEFINED = 100
const SEARCHED = 50

const DEFINITION_TYPES: Record<Source, PropertyDefinitionsListType> = {
    event: PropertyDefinitionsListType.Event,
    person: PropertyDefinitionsListType.Person,
}

const VALUE_TYPES = new Set<string>(['String', 'Numeric', 'Boolean', 'DateTime'])

function labelOf(key: string, source: Source): string {
    const group =
        source === 'person' ? TaxonomicFilterGroupType.PersonProperties : TaxonomicFilterGroupType.EventProperties
    return getCoreFilterDefinition(key, group)?.label ?? key
}

function typeOf(propertyType: string | null | undefined): TaxonomyValueType | undefined {
    // Duration reads as a number to whoever filters on it.
    if (propertyType === 'Duration') {
        return 'Numeric'
    }
    return propertyType && VALUE_TYPES.has(propertyType) ? (propertyType as TaxonomyValueType) : undefined
}

async function sampleKeys(source: Source, outer: AbortSignal): Promise<{ key: string; share: number }[]> {
    const controller = new AbortController()
    const abort = (): void => controller.abort(outer.reason)
    outer.addEventListener('abort', abort, { once: true })
    const timer = setTimeout(() => controller.abort(), SAMPLE_DEADLINE_MS)
    try {
        return await runSample(source, controller.signal)
    } finally {
        clearTimeout(timer)
        outer.removeEventListener('abort', abort)
    }
}

async function runSample(source: Source, signal: AbortSignal): Promise<{ key: string; share: number }[]> {
    const { column, window, rows } = SAMPLE[source]
    // One pass over the sample counts the rows and every key together. Counting the rows in a subquery reads the sample twice.
    const node: HogQLQuery = {
        kind: NodeKind.HogQLQuery,
        query: `SELECT k, n, total
FROM (
    SELECT count() AS total, sumMap(keys, arrayMap(x -> 1, keys)) AS seen
    FROM (SELECT JSONExtractKeys(${column}) AS keys FROM events WHERE timestamp >= now() - INTERVAL ${window} LIMIT ${rows})
)
ARRAY JOIN tupleElement(seen, 1) AS k, tupleElement(seen, 2) AS n
ORDER BY n DESC
LIMIT ${SAMPLED_KEYS}`,
    }
    const response = await performQuery(node, { signal, queryTelemetry: 'metadata' })
    return (response.results ?? []).flatMap(([key, count, total]: [string, number, number]) =>
        total > 0 ? [{ key, share: count / total }] : []
    )
}

type Definition = TaxonomyItem & { hidden: boolean }

async function definitions(
    source: Source,
    params: { search?: string; properties?: string[]; limit: number; ordering?: string; withHidden?: boolean },
    signal: AbortSignal
): Promise<{ items: Definition[]; total: number }> {
    const { properties, withHidden, ...rest } = params
    const response = await propertyDefinitionsList(
        String(ApiConfig.getCurrentProjectId()),
        {
            ...rest,
            type: DEFINITION_TYPES[source],
            exclude_hidden: !withHidden,
            properties: properties?.join(','),
        },
        { signal }
    )
    const items = response.results.map(({ name, property_type, hidden }) => ({
        key: name,
        label: labelOf(name, source),
        type: typeOf(property_type),
        hidden: !!hidden,
    }))
    return { items, total: response.count }
}

async function lookUp(source: Source, keys: string[], signal: AbortSignal): Promise<Definition[]> {
    const chunks = Array.from({ length: Math.ceil(keys.length / LOOKUP_KEYS) }, (_, index) =>
        keys.slice(index * LOOKUP_KEYS, (index + 1) * LOOKUP_KEYS)
    )
    const found = await Promise.all(
        chunks.map((chunk) =>
            definitions(source, { properties: chunk, limit: chunk.length, withHidden: true }, signal).then(
                ({ items }) => items,
                () => []
            )
        )
    )
    return found.flat()
}

function asItem({ hidden: _hidden, ...item }: Definition): TaxonomyItem {
    return item
}

async function seen(source: Source, signal: AbortSignal): Promise<TaxonomyItem[]> {
    const sampled = await sampleKeys(source, signal)
    const found = new Map(
        (
            await lookUp(
                source,
                sampled.map(({ key }) => key),
                signal
            )
        ).map((item) => [item.key, item])
    )
    return sampled
        .filter(({ key }) => !found.get(key)?.hidden)
        .map(({ key, share }) => ({ key, label: labelOf(key, source), type: found.get(key)?.type, share }))
}

function propertyKind(source: Source): TaxonomyKind {
    return {
        id: source,
        label: source === 'event' ? 'Event properties' : 'Person properties',
        shortLabel: source === 'event' ? 'Event' : 'Person',
        icon: source,
        shareOf: 'recent events',
        load: async (search, signal): Promise<TaxonomyList> => {
            const { items, total } = await definitions(
                source,
                search ? { search, limit: SEARCHED } : { limit: DEFINED, ordering: '-query_usage' },
                signal
            )
            return { items: items.map(asItem), total }
        },
        loadSeen: (signal) => seen(source, signal),
    }
}

const COHORTS = 100

async function cohorts(search: string, signal: AbortSignal): Promise<TaxonomyList> {
    const response = await cohortsList(
        String(ApiConfig.getCurrentProjectId()),
        { search: search || undefined, limit: search ? SEARCHED : COHORTS, basic: true },
        { signal }
    )
    const items = response.results.map(({ id, name, count }) => ({
        key: String(id),
        label: name || `Cohort ${id}`,
        count: count ?? undefined,
    }))
    return { items, total: response.count }
}

const COHORT_KIND: TaxonomyKind = {
    id: 'cohort',
    label: 'Cohorts',
    shortLabel: 'Cohorts',
    icon: 'cohort',
    countUnit: { one: 'person', other: 'people' },
    load: cohorts,
}

const EVENT_KIND = propertyKind('event')
const PERSON_KIND = propertyKind('person')

export const PROPERTY_KINDS: TaxonomyKind[] = [EVENT_KIND, PERSON_KIND, COHORT_KIND]

export const BREAKDOWN_KINDS: TaxonomyKind[] = [EVENT_KIND, PERSON_KIND]

export const loadPropertyValues: TaxonomyValuesLoader = async ({ kind, item }, signal) => {
    if (kind !== 'event') {
        return []
    }
    const response = await eventsValuesRetrieve(String(ApiConfig.getCurrentProjectId()), { key: item.key }, { signal })
    return response.results.map(({ name, count }) => ({ value: String(name), count }))
}

const VARIANT_STORAGE_KEY = 'dashboards-v2-picker-variant'
const VARIANTS: TaxonomyPickerVariant[] = ['sections', 'compact', 'split']

/**
 * Set `dashboards-v2-picker-variant` in local storage to `sections`, `compact` or `split` to compare looks. Unset, each
 * picker keeps its own: the property picker is `split`, the breakdown picker `sections`.
 */
export function pickerVariant(): TaxonomyPickerVariant | undefined {
    try {
        const stored = localStorage.getItem(VARIANT_STORAGE_KEY) as TaxonomyPickerVariant | null
        return stored && VARIANTS.includes(stored) ? stored : undefined
    } catch {
        return undefined
    }
}
