import { TaxonomicFilterGroupType, TaxonomicFilterValue } from 'lib/components/TaxonomicFilter/types'
import { Sorting } from 'lib/lemon-ui/LemonTable'

import { QueryFeature } from '~/queries/nodes/DataTable/queryFeatures'
import { DATETIME_KEYS } from '~/queries/nodes/DataTable/renderColumn'
import {
    extractExpressionComment,
    getDataNodeDefaultColumns,
    removeAsAlias,
    removeExpressionComment,
} from '~/queries/nodes/DataTable/utils'
import { isActorsQuery } from '~/queries/schema/node-guards'
import { ActorsQuery, DataTableNode, EventsQuery, MarketingAnalyticsTableQuery } from '~/queries/schema/schema-general'
import {
    isEventsQuery,
    isGroupsQuery,
    isHogQLAggregation,
    isMarketingAnalyticsTableQuery,
    isSessionsQuery,
    taxonomicEventFilterToHogQL,
    taxonomicGroupFilterToHogQL,
    taxonomicPersonFilterToHogQL,
    taxonomicSessionFilterToHogQL,
} from '~/queries/utils'

export enum ColumnFeature {
    canSort = 'canSort',
    canEdit = 'canEdit',
    canAddColumns = 'canAddColumns',
    canRemove = 'canRemove',
    canPin = 'canPin',
}

export interface DataTableColumnMenuAction {
    kind: 'action'
    label: string
    dataAttr: string
    onClick: () => void
    danger?: boolean
}

/** An entry that opens the taxonomic picker and applies the picked property or expression to the columns. */
export interface DataTableColumnMenuPicker {
    kind: 'picker'
    label: string
    /** The value the picker opens on: the column's own key to edit it, empty to add a column. */
    value: string
    dataAttr?: string
    selectingKeyOnly?: boolean
    onChange: (value: TaxonomicFilterValue, groupType: TaxonomicFilterGroupType) => void
}

export type DataTableColumnMenuItem = DataTableColumnMenuAction | DataTableColumnMenuPicker

export interface DataTableColumnMenu {
    title: string
    /** The column's expression, when its title is a comment that hides it. */
    expression?: string
    /** Each group renders after a divider, in order. */
    groups: DataTableColumnMenuItem[][]
}

export interface BuildDataTableColumnMenuOptions {
    key: string
    index: number
    query: DataTableNode
    setQuery: (query: DataTableNode) => void
    sourceFeatures: Set<QueryFeature>
    columnFeatures: ColumnFeature[]
    columnsInQuery: string[]
    columnsInLemonTable: string[]
    sortable: boolean
    setSorting: (sorting: Sorting | null) => void
    orderByForKey: (key: string) => string
}

function hogQLForPickedValue(
    source: DataTableNode['source'],
    groupType: TaxonomicFilterGroupType,
    value: TaxonomicFilterValue,
    includeGroups: boolean
): string | null | undefined {
    return isActorsQuery(source)
        ? taxonomicPersonFilterToHogQL(groupType, value)
        : includeGroups && isGroupsQuery(source)
          ? taxonomicGroupFilterToHogQL(groupType, value)
          : isSessionsQuery(source)
            ? taxonomicSessionFilterToHogQL(groupType, value)
            : taxonomicEventFilterToHogQL(groupType, value)
}

/** The actions of a column's header menu, shared by the Lemon and quill tables so both apply the same changes. */
export function buildDataTableColumnMenu({
    key,
    index,
    query,
    setQuery,
    sourceFeatures,
    columnFeatures,
    columnsInQuery,
    columnsInLemonTable,
    sortable,
    setSorting,
    orderByForKey,
}: BuildDataTableColumnMenuOptions): DataTableColumnMenu {
    const groups: DataTableColumnMenuItem[][] = []
    const canChangeSelect = sourceFeatures.has(QueryFeature.selectAndOrderByColumns)

    const addColumnAt = (insertAt: number) => (value: TaxonomicFilterValue, groupType: TaxonomicFilterGroupType) => {
        const hogQl = hogQLForPickedValue(query.source, groupType, value, true)
        if (setQuery && hogQl && canChangeSelect) {
            const isAggregation = isHogQLAggregation(hogQl)
            const source = query.source as EventsQuery
            const columns = columnsInLemonTable ?? getDataNodeDefaultColumns(source)
            setQuery({
                ...query,
                source: {
                    ...source,
                    select: [...columns.slice(0, insertAt), hogQl, ...columns.slice(insertAt)].filter((c) =>
                        isAggregation ? c !== '*' && c !== 'person.$delete' : true
                    ),
                } as EventsQuery | ActorsQuery,
            })
        }
    }

    if (
        (isEventsQuery(query.source) || isActorsQuery(query.source)) &&
        DATETIME_KEYS.includes(removeExpressionComment(key))
    ) {
        groups.push([
            {
                kind: 'action',
                label: query.showAbsoluteTime ? 'Show relative time' : 'Show absolute time',
                dataAttr: 'datatable-toggle-absolute-time',
                onClick: () => setQuery?.({ ...query, showAbsoluteTime: !query.showAbsoluteTime }),
            },
        ])
    }

    if (columnFeatures.includes(ColumnFeature.canEdit)) {
        groups.push([
            {
                kind: 'picker',
                label: 'Edit column',
                value: key,
                selectingKeyOnly: true,
                onChange: (value, groupType) => {
                    const hogQl = hogQLForPickedValue(query.source, groupType, value, false)
                    if (setQuery && hogQl && canChangeSelect) {
                        // Typecasting to a query type with select and order_by fields.
                        // The actual query may or may not be an events query.
                        const source = query.source as EventsQuery
                        const columns = columnsInLemonTable ?? getDataNodeDefaultColumns(source)
                        const isAggregation = isHogQLAggregation(hogQl)
                        const orderKey = orderByForKey(key)
                        const isOrderBy = source.orderBy?.[0] === orderKey
                        const isDescOrderBy =
                            source.orderBy?.[0] === `${orderKey} DESC` || source.orderBy?.[0] === `${orderKey}\n DESC`
                        setQuery({
                            ...query,
                            source: {
                                ...source,
                                select: columns
                                    .map((s, i) => (i === index ? hogQl : s))
                                    .filter((c) => (isAggregation ? c !== '*' && c !== 'person.$delete' : true)),
                                orderBy:
                                    isOrderBy || isDescOrderBy
                                        ? [isDescOrderBy ? `${removeAsAlias(hogQl)}\n DESC` : removeAsAlias(hogQl)]
                                        : source.orderBy,
                            },
                        })
                    }
                },
            },
        ])
    }

    if (sortable) {
        groups.push([
            {
                kind: 'action',
                label: 'Sort ascending',
                dataAttr: 'datatable-sort-asc',
                onClick: () => setSorting({ columnKey: key, order: 1 }),
            },
            {
                kind: 'action',
                label: 'Sort descending',
                dataAttr: 'datatable-sort-desc',
                onClick: () => setSorting({ columnKey: key, order: -1 }),
            },
            {
                kind: 'action',
                label: 'Reset sorting',
                dataAttr: 'datatable-reset-sort',
                onClick: () => setSorting(null),
            },
        ])
    }

    if (columnFeatures.includes(ColumnFeature.canAddColumns)) {
        groups.push([
            {
                kind: 'picker',
                label: 'Add column left',
                value: '',
                dataAttr: 'datatable-add-column-left',
                onChange: addColumnAt(index),
            },
            {
                kind: 'picker',
                label: 'Add column right',
                value: '',
                dataAttr: 'datatable-add-column-right',
                onChange: addColumnAt(index + 1),
            },
        ])
    }

    if (columnsInQuery.filter((c) => c !== '*').length > 1 && columnFeatures.includes(ColumnFeature.canRemove)) {
        groups.push([
            {
                kind: 'action',
                label: 'Remove column',
                dataAttr: 'datatable-remove-column',
                danger: true,
                onClick: () => {
                    const cleanColumnKey = removeExpressionComment(key)
                    const newSource: EventsQuery = {
                        ...(query.source as EventsQuery),
                        select: (query.source as EventsQuery).select.filter((_, i) => i !== index),
                        // remove the current column from orderBy if it's there
                        orderBy: (query.source as EventsQuery | MarketingAnalyticsTableQuery).orderBy?.find(
                            (orderKey) => {
                                if (typeof orderKey === 'object' && isMarketingAnalyticsTableQuery(query.source)) {
                                    return orderKey[0] === cleanColumnKey
                                } else if (typeof orderKey === 'string') {
                                    return (
                                        removeExpressionComment(orderKey) === cleanColumnKey ||
                                        removeExpressionComment(orderKey) === `-${cleanColumnKey}`
                                    )
                                }
                            }
                        )
                            ? undefined
                            : (query.source as EventsQuery).orderBy,
                    }
                    const newPinnedColumns = query.pinnedColumns?.filter((column) => column !== key)
                    setQuery?.({ ...query, source: newSource, pinnedColumns: newPinnedColumns })
                },
            },
        ])
    }

    if (columnFeatures.includes(ColumnFeature.canPin)) {
        groups.push([
            {
                kind: 'action',
                label: query.pinnedColumns?.includes(key) ? 'Unpin' : 'Pin column',
                dataAttr: 'datatable-pin-column',
                onClick: () => {
                    const newPinnedColumns = new Set(query.pinnedColumns ?? [])
                    if (newPinnedColumns.has(key)) {
                        newPinnedColumns.delete(key)
                    } else {
                        newPinnedColumns.add(key)
                    }
                    setQuery?.({ ...query, pinnedColumns: Array.from(newPinnedColumns) })
                },
            },
        ])
    }

    const title = extractExpressionComment(key)
    const expression = removeExpressionComment(key)
    return { title, expression: title !== expression ? expression : undefined, groups }
}
