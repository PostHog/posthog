import { QueryFeature } from '~/queries/nodes/DataTable/queryFeatures'
import { DataTableNode, EventsQuery, NodeKind } from '~/queries/schema/schema-general'

import { ColumnFeature, DataTableColumnMenuAction, buildDataTableColumnMenu } from './buildDataTableColumnMenu'

const ALL_COLUMN_FEATURES = [
    ColumnFeature.canSort,
    ColumnFeature.canEdit,
    ColumnFeature.canAddColumns,
    ColumnFeature.canRemove,
    ColumnFeature.canPin,
]

function eventsTable(overrides: Partial<EventsQuery> = {}, pinnedColumns?: string[]): DataTableNode {
    return {
        kind: NodeKind.DataTableNode,
        pinnedColumns,
        source: {
            kind: NodeKind.EventsQuery,
            select: ['event', 'person', 'properties.$browser', 'timestamp'],
            ...overrides,
        },
    }
}

function runAction(query: DataTableNode, key: string, dataAttr: string): DataTableNode {
    let nextQuery: DataTableNode | undefined
    const setQuery = (updated: DataTableNode): void => {
        nextQuery = updated
    }
    const columns = (query.source as EventsQuery).select
    const menu = buildDataTableColumnMenu({
        key,
        index: columns.indexOf(key),
        query,
        setQuery,
        sourceFeatures: new Set([QueryFeature.selectAndOrderByColumns]),
        columnFeatures: ALL_COLUMN_FEATURES,
        columnsInQuery: columns,
        columnsInLemonTable: columns,
        sortable: true,
        setSorting: () => {},
        orderByForKey: (columnKey) => columnKey,
    })
    const action = menu.groups
        .flat()
        .find((item): item is DataTableColumnMenuAction => item.kind === 'action' && item.dataAttr === dataAttr)
    action!.onClick()
    return nextQuery!
}

describe('buildDataTableColumnMenu', () => {
    test.each([
        {
            name: 'drops the sort when the removed column is the sort column',
            query: eventsTable({ orderBy: ['properties.$browser'] }),
            expectedOrderBy: undefined,
        },
        {
            name: 'keeps the sort of another column',
            query: eventsTable({ orderBy: ['timestamp DESC'] }),
            expectedOrderBy: ['timestamp DESC'],
        },
    ])('remove column $name', ({ query, expectedOrderBy }) => {
        const next = runAction(query, 'properties.$browser', 'datatable-remove-column')

        expect((next.source as EventsQuery).select).toEqual(['event', 'person', 'timestamp'])
        expect((next.source as EventsQuery).orderBy).toEqual(expectedOrderBy)
    })

    test('remove column unpins the removed column', () => {
        const next = runAction(
            eventsTable({}, ['properties.$browser', 'event']),
            'properties.$browser',
            'datatable-remove-column'
        )

        expect(next.pinnedColumns).toEqual(['event'])
    })

    test.each([
        { pinnedColumns: undefined, expected: ['event'] },
        { pinnedColumns: ['event'], expected: [] },
    ])('pin column toggles the column in $pinnedColumns', ({ pinnedColumns, expected }) => {
        const next = runAction(eventsTable({}, pinnedColumns), 'event', 'datatable-pin-column')

        expect(next.pinnedColumns).toEqual(expected)
    })
})
