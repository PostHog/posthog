import { ApiConfig } from 'lib/api'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'

import { propertyDefinitionsList } from '~/generated/core/api'
import { PropertyDefinitionsListType } from '~/generated/core/api.schemas'
import { getCoreFilterDefinition } from '~/taxonomy/helpers'
import { CORE_FILTER_DEFINITIONS_BY_GROUP } from '~/taxonomy/taxonomy'

import { cohortsList } from 'products/cohorts/frontend/generated/api'
import { groupsTypesList } from 'products/groups/frontend/generated/api'
import type { GroupTypeApi } from 'products/groups/frontend/generated/api.schemas'

import type { FeaturedProperty, PropertyFilterSource } from '../property/propertyFilterSpec'

const EVENT_LIMIT = 30
const OTHER_LIMIT = 10
const PLUMBING_HEADROOM = 4

export const SUGGESTED_SECTION = 'Suggested'

export const SUGGESTED_PROPERTIES: FeaturedProperty[] = [
    { key: '$browser', label: 'Browser' },
    { key: '$device_type', label: 'Device type' },
    { key: '$geoip_country_name', label: 'Country' },
    { key: '$channel_type', label: 'Channel type', source: 'session' },
    { key: '$entry_pathname', label: 'Entry page', source: 'session' },
]

type Section = {
    source: Exclude<PropertyFilterSource, 'cohort' | 'session'>
    type: PropertyDefinitionsListType
    taxonomy: TaxonomicFilterGroupType | `${TaxonomicFilterGroupType.GroupsPrefix}_${number}`
    title: string
    groupTypeIndex?: number
}

let groupTypes: Promise<GroupTypeApi[]> | undefined

// Group types rarely change, so one answer serves every search in the page's life. A failure is not kept.
function loadGroupTypes(projectId: string): Promise<GroupTypeApi[]> {
    groupTypes ??= groupsTypesList(projectId).catch(() => {
        groupTypes = undefined
        return []
    })
    return groupTypes
}

function sections(types: GroupTypeApi[]): Section[] {
    return [
        {
            source: 'event',
            type: PropertyDefinitionsListType.Event,
            taxonomy: TaxonomicFilterGroupType.EventProperties,
            title: 'Event properties',
        },
        {
            source: 'person',
            type: PropertyDefinitionsListType.Person,
            taxonomy: TaxonomicFilterGroupType.PersonProperties,
            title: 'Person properties',
        },
        ...types.map(
            ({ group_type, group_type_index, name_singular }): Section => ({
                source: 'group',
                type: PropertyDefinitionsListType.Group,
                taxonomy: `${TaxonomicFilterGroupType.GroupsPrefix}_${group_type_index}`,
                title: sentenceCase(`${name_singular || group_type} properties`),
                groupTypeIndex: group_type_index,
            })
        ),
    ]
}

function sentenceCase(text: string): string {
    return text.charAt(0).toUpperCase() + text.slice(1)
}

function isPlumbing(key: string, taxonomy: Section['taxonomy'] | TaxonomicFilterGroupType): boolean {
    const definition = getCoreFilterDefinition(key, taxonomy as TaxonomicFilterGroupType)
    return !!definition?.system || !!definition?.used_for_debug || key.startsWith('$feature/') || key.startsWith('$ai_')
}

async function searchSection(
    projectId: string,
    section: Section,
    search: string,
    signal: AbortSignal
): Promise<FeaturedProperty[]> {
    const limit = section.source === 'event' ? EVENT_LIMIT : OTHER_LIMIT
    const { results } = await propertyDefinitionsList(
        projectId,
        {
            type: section.type,
            search,
            // Bookkeeping properties are dropped after the fetch, so an empty search asks for more to fill the list.
            limit: search === '' ? limit * PLUMBING_HEADROOM : limit,
            exclude_hidden: true,
            ordering: '-query_usage',
            ...(section.groupTypeIndex !== undefined ? { group_type_index: section.groupTypeIndex } : {}),
        },
        { signal }
    )
    return results
        .filter(({ name }) => search !== '' || !isPlumbing(name, section.taxonomy))
        .slice(0, limit)
        .map(({ name }) => ({
            key: name,
            label: getCoreFilterDefinition(name, section.taxonomy as TaxonomicFilterGroupType)?.label ?? name,
            source: section.source,
            section: section.title,
            ...(section.groupTypeIndex !== undefined ? { groupTypeIndex: section.groupTypeIndex } : {}),
        }))
}

// Session properties are computed from events, so their set is fixed and comes with the app rather than the project.
function searchSessionProperties(search: string): FeaturedProperty[] {
    return Object.entries(CORE_FILTER_DEFINITIONS_BY_GROUP.session_properties)
        .map(
            ([key, { label }]): FeaturedProperty => ({
                key,
                label,
                source: 'session',
                section: 'Session properties',
            })
        )
        .filter(
            (property) =>
                matches(property, search) &&
                (search !== '' || !isPlumbing(property.key, TaxonomicFilterGroupType.SessionProperties))
        )
        .slice(0, OTHER_LIMIT)
}

async function searchCohorts(projectId: string, search: string, signal: AbortSignal): Promise<FeaturedProperty[]> {
    const { results } = await cohortsList(projectId, { search, limit: OTHER_LIMIT, basic: true }, { signal })
    return results.flatMap(({ id, name, deleted }) =>
        deleted
            ? []
            : [{ key: String(id), label: name || `Cohort ${id}`, source: 'cohort' as const, section: 'Cohorts' }]
    )
}

function matches(property: FeaturedProperty, search: string): boolean {
    const term = search.trim().toLowerCase()
    return property.label.toLowerCase().includes(term) || property.key.toLowerCase().includes(term)
}

export async function searchAnalyticsProperties(search: string, signal: AbortSignal): Promise<FeaturedProperty[]> {
    const projectId = String(ApiConfig.getCurrentProjectId())
    const types = await loadGroupTypes(projectId)
    const found = await Promise.all([
        ...sections(types).map((section) => searchSection(projectId, section, search, signal)),
        searchSessionProperties(search),
        searchCohorts(projectId, search, signal),
    ])
    const suggested = SUGGESTED_PROPERTIES.filter((property) => matches(property, search)).map((property) => ({
        ...property,
        section: SUGGESTED_SECTION,
    }))
    const seen = new Set<string>()
    return [...suggested, ...found.flat()].filter(({ key, source = 'event', groupTypeIndex }) => {
        const id = `${source}:${groupTypeIndex ?? ''}:${key}`
        if (seen.has(id)) {
            return false
        }
        seen.add(id)
        return true
    })
}
