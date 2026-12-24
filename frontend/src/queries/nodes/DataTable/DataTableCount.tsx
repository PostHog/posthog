import { useValues } from 'kea'

import { pluralize } from 'lib/utils/strings'

import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { isActorsQuery } from '~/queries/schema/node-guards'
import { isEventsQuery, isGroupsQuery, isSessionsQuery } from '~/queries/utils'

export function DataTableCount({ nouns }: { nouns?: [string, string] }): JSX.Element | null {
    const { totalCount, totalCountLoading, filteredCount, filteredCountLoading, hasActiveFilters, query } =
        useValues(dataNodeLogic)

    const loading = totalCountLoading || filteredCountLoading

    if (loading) {
        return <span className="text-muted-alt text-xs">Loading count...</span>
    }

    // The persons total is an estimate, see PERSONS_COUNT_QUERY in dataNodeLogic. An estimate of zero can come from a
    // person who was deleted and recreated, so it does not prove the project is empty and is not shown.
    if (totalCount === null || (isActorsQuery(query) && totalCount <= 0)) {
        return null
    }

    if (hasActiveFilters && filteredCount === null) {
        return null
    }

    const entityType = nouns ? { singular: nouns[0], plural: nouns[1] } : getEntityType(query)
    const approximately = isActorsQuery(query) ? 'about ' : ''

    const text = hasActiveFilters
        ? `${pluralize(filteredCount ?? 0, entityType.singular, entityType.plural)} matched out of ${approximately}${totalCount.toLocaleString()}`
        : `Total count: ${approximately}${pluralize(totalCount, entityType.singular, entityType.plural)}`

    return <span className="text-small">{text}</span>
}

function getEntityType(query: any): { singular: string; plural: string } {
    if (isActorsQuery(query)) {
        return { singular: 'person', plural: 'persons' }
    }
    if (isEventsQuery(query)) {
        return { singular: 'event', plural: 'events' }
    }
    if (isGroupsQuery(query)) {
        return { singular: 'group', plural: 'groups' }
    }
    if (isSessionsQuery(query)) {
        return { singular: 'session', plural: 'sessions' }
    }
    return { singular: 'row', plural: 'rows' }
}
