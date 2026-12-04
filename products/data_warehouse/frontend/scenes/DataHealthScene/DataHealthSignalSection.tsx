import { useActions } from 'kea'
import posthog from 'posthog-js'
import { useState } from 'react'

import { Button, DataTable, type DataTableProps, Skeleton, Text } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { WarehouseResourceError } from '../WarehouseConsole/WarehouseResourceError'
import { WarehouseSection } from '../WarehouseConsole/WarehouseSection'
import { WarehouseStatusBadge } from '../WarehouseConsole/WarehouseStatusBadge'
import { WarehouseTime } from '../WarehouseConsole/WarehouseTime'
import { dataHealthSceneLogic } from './dataHealthSceneLogic'
import { SIGNAL_COPY } from './dataHealthSignalCopy'
import type { DataHealthRow, DataHealthSignal, DataHealthSignalKey } from './dataHealthSignals'

// pinned: the data-attr values and analytics event names in this file feed autocapture and dashboards, so renaming them breaks both.

const VISIBLE_ROWS = 5

type Columns = DataTableProps<DataHealthRow, unknown>['columns']

function columnsFor(signal: DataHealthSignalKey): Columns {
    const columns: Columns = [
        {
            accessorKey: 'name',
            header: 'Name',
            enableSorting: false,
            cell: ({ row }) =>
                row.original.url ? (
                    <LinkPrimitive
                        to={row.original.url}
                        className="block max-w-48 truncate"
                        title={row.original.name}
                        data-attr="data-health-issue-link"
                        onClick={() => {
                            posthog.capture('data health issue clicked', { signal })
                        }}
                    >
                        {row.original.name}
                    </LinkPrimitive>
                ) : (
                    <span className="block max-w-48 truncate" title={row.original.name}>
                        {row.original.name}
                    </span>
                ),
        },
    ]
    // A materialized view has no type beyond being a view, so its table leaves the column out.
    if (signal !== 'views') {
        columns.push({
            accessorKey: 'kind',
            header: 'Type',
            enableSorting: false,
            cell: ({ row }) => (
                <span className="block max-w-32 truncate text-muted-foreground" title={row.original.kind ?? undefined}>
                    {row.original.kind ?? '-'}
                </span>
            ),
        })
    }
    columns.push(
        {
            accessorKey: 'status',
            header: 'Status',
            enableSorting: false,
            cell: ({ row }) => <WarehouseStatusBadge status={row.original.status} />,
        },
        {
            accessorKey: 'error',
            header: 'Error',
            enableSorting: false,
            meta: { expand: true },
            // w-0 keeps the error text out of the column's minimum width, so the table fits a narrow scene
            // and the text truncates instead. min-w-full then stretches it across the cell.
            cell: ({ row }) => (
                <span
                    className="block w-0 min-w-full truncate text-xs text-muted-foreground"
                    title={row.original.error ?? undefined}
                >
                    {row.original.error || '-'}
                </span>
            ),
        },
        {
            accessorKey: 'at',
            header: SIGNAL_COPY[signal].timeLabel,
            enableSorting: false,
            meta: { align: 'right' },
            cell: ({ row }) => (row.original.at ? <WarehouseTime iso={row.original.at} /> : '-'),
        }
    )
    return columns
}

// Built once at module level so TanStack keeps the cell identities across reloads.
const COLUMNS: Record<DataHealthSignalKey, Columns> = {
    syncs: columnsFor('syncs'),
    views: columnsFor('views'),
    endpoints: columnsFor('endpoints'),
    destinations: columnsFor('destinations'),
}

/** The failing items of one signal, or why they could not be loaded. */
export function DataHealthSignalSection({ signal }: { signal: DataHealthSignal }): JSX.Element {
    const { retry } = useActions(dataHealthSceneLogic)
    const [expanded, setExpanded] = useState(false)
    const copy = SIGNAL_COPY[signal.key]
    const rows = signal.error ? null : signal.rows

    let content: JSX.Element
    if (signal.error === 'forbidden') {
        content = (
            <Text size="xs" variant="muted" render={<p className="m-0" />}>
                {`You don't have access to ${copy.label.toLowerCase()}. Ask a project admin for access.`}
            </Text>
        )
    } else if (signal.error) {
        content = (
            <WarehouseResourceError
                title={`Couldn't load ${copy.label.toLowerCase()}`}
                onRetry={() => retry(signal.key)}
                data-attr="data-health-retry"
            />
        )
    } else if (rows === null) {
        content = <Skeleton className="h-24 w-full" />
    } else {
        const hidden = rows.length - VISIBLE_ROWS
        content = (
            <>
                <DataTable
                    columns={COLUMNS[signal.key]}
                    data={expanded ? rows : rows.slice(0, VISIBLE_ROWS)}
                    size="sm"
                    fullWidth
                    getRowId={(row) => row.key}
                />
                {hidden > 0 && (
                    <div className="px-3 pt-2">
                        <Button
                            variant="link"
                            size="sm"
                            onClick={() => setExpanded(!expanded)}
                            data-attr="data-health-show-more"
                        >
                            {expanded ? 'Show fewer' : `Show ${hidden} more`}
                        </Button>
                    </div>
                )}
            </>
        )
    }

    return (
        <WarehouseSection
            title={copy.label}
            description={copy.description}
            flush={!!rows?.length}
            data-attr={`data-health-section-${signal.key}`}
        >
            {content}
        </WarehouseSection>
    )
}
