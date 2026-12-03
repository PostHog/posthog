import { ApiConfig } from 'lib/api'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'

import { eventsValuesRetrieve, propertyDefinitionsList } from '~/generated/core/api'
import { PropertyDefinitionsListType } from '~/generated/core/api.schemas'
import { performQuery } from '~/queries/query'
import { type HogQLQuery, NodeKind } from '~/queries/schema/schema-general'
import { getCoreFilterDefinition } from '~/taxonomy/helpers'

import { cohortsList } from 'products/cohorts/frontend/generated/api'

import type { TaxonomyItem, TaxonomyKind, TaxonomyValueType, TaxonomyValuesLoader } from '../pickers/taxonomy'
import type { TaxonomyPickerVariant } from '../pickers/TaxonomyPicker'

/** Sampling keeps the query cheap on a busy project: it reads a capped number of rows, never the whole window. */

type Source = 'event' | 'person'

const SAMPLE = {
    event: { column: 'properties', window: '1 DAY', rows: 20_000 },
    // Person properties ride on events, so a shorter window already holds plenty of people.
    person: { column: 'person.properties', window: '1 HOUR', rows: 5_000 },
} as const

/** Keys to keep from the sample. More than a person scrolls through, few enough to type in one request. */
const SAMPLED_KEYS = 300
const TYPED_KEYS = 100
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

async function sampleKeys(source: Source, signal: AbortSignal): Promise<{ key: string; share: number }[]> {
    const { column, window, rows } = SAMPLE[source]
    const sample = `SELECT ${column} AS p FROM events WHERE timestamp >= now() - INTERVAL ${window} LIMIT ${rows}`
    const node: HogQLQuery = {
        kind: NodeKind.HogQLQuery,
        query: `SELECT k, count() AS n, (SELECT count() FROM (${sample})) AS total
FROM (${sample})
ARRAY JOIN JSONExtractKeys(p) AS k
GROUP BY k
ORDER BY n DESC
LIMIT ${SAMPLED_KEYS}`,
    }
    const response = await performQuery(node, { signal, queryTelemetry: 'metadata' })
    return (response.results ?? []).flatMap(([key, count, total]: [string, number, number]) =>
        total > 0 ? [{ key, share: count / total }] : []
    )
}

async function definitions(
    source: Source,
    params: { search?: string; properties?: string[]; limit: number; ordering?: string },
    signal: AbortSignal
): Promise<TaxonomyItem[]> {
    const { properties, ...rest } = params
    const response = await propertyDefinitionsList(
        String(ApiConfig.getCurrentProjectId()),
        {
            ...rest,
            type: DEFINITION_TYPES[source],
            exclude_hidden: true,
            properties: properties?.join(','),
        },
        { signal }
    )
    return response.results.map(({ name, property_type }) => ({
        key: name,
        label: labelOf(name, source),
        type: typeOf(property_type),
    }))
}

async function suggest(source: Source, signal: AbortSignal): Promise<TaxonomyItem[]> {
    // The sample can fail or time out on its own; the definitions still make a useful list without shares.
    const [sampled, defined] = await Promise.all([
        sampleKeys(source, signal).catch((error) => {
            if (signal.aborted) {
                throw error
            }
            return []
        }),
        definitions(source, { limit: DEFINED, ordering: '-query_usage' }, signal),
    ])
    const typed = new Map(defined.map((item) => [item.key, item.type]))
    const untyped = sampled.slice(0, TYPED_KEYS).filter(({ key }) => !typed.has(key))
    if (untyped.length > 0) {
        const more = await definitions(
            source,
            { properties: untyped.map(({ key }) => key), limit: untyped.length },
            signal
        ).catch(() => [])
        more.forEach((item) => typed.set(item.key, item.type))
    }
    const seen = new Set(sampled.map(({ key }) => key))
    return [
        ...sampled.map(({ key, share }) => ({ key, label: labelOf(key, source), type: typed.get(key), share })),
        ...defined.filter((item) => !seen.has(item.key)),
    ]
}

function propertyKind(source: Source): TaxonomyKind {
    return {
        id: source,
        label: source === 'event' ? 'Event properties' : 'Person properties',
        shortLabel: source === 'event' ? 'Event' : 'Person',
        icon: source,
        shareOf: 'recent events',
        load: (search, signal) =>
            search ? definitions(source, { search, limit: SEARCHED }, signal) : suggest(source, signal),
    }
}

const COHORTS = 100

async function cohorts(search: string, signal: AbortSignal): Promise<TaxonomyItem[]> {
    const response = await cohortsList(
        String(ApiConfig.getCurrentProjectId()),
        { search: search || undefined, limit: search ? SEARCHED : COHORTS },
        { signal }
    )
    return response.results.map(({ id, name, count }) => ({
        key: String(id),
        label: name || `Cohort ${id}`,
        count: count ?? undefined,
    }))
}

const COHORT_KIND: TaxonomyKind = {
    id: 'cohort',
    label: 'Cohorts',
    shortLabel: 'Cohorts',
    icon: 'cohort',
    countUnit: { one: 'person', other: 'people' },
    load: cohorts,
}

export const PROPERTY_KINDS: TaxonomyKind[] = [propertyKind('event'), propertyKind('person'), COHORT_KIND]

export const loadPropertyValues: TaxonomyValuesLoader = async ({ kind, item }, signal) => {
    if (kind !== 'event') {
        return []
    }
    const response = await eventsValuesRetrieve(String(ApiConfig.getCurrentProjectId()), { key: item.key }, { signal })
    return response.results.map(({ name, count }) => ({ value: String(name), count }))
}

const VARIANT_STORAGE_KEY = 'dashboards-v2-picker-variant'
const VARIANTS: TaxonomyPickerVariant[] = ['sections', 'compact', 'split']

/** Set `dashboards-v2-picker-variant` in local storage to `compact` or `split` to compare looks. */
export function pickerVariant(): TaxonomyPickerVariant {
    try {
        const stored = localStorage.getItem(VARIANT_STORAGE_KEY) as TaxonomyPickerVariant | null
        return stored && VARIANTS.includes(stored) ? stored : 'sections'
    } catch {
        return 'sections'
    }
}
