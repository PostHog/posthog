import { RowData } from '@tanstack/react-table'

import { Skeleton, Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@posthog/quill'

type SkeletonShape = 'text' | 'icon-text' | 'avatar-text' | 'tags' | 'icon'

declare module '@tanstack/react-table' {
    // oxlint-disable-next-line no-unused-vars -- generics are fixed by TanStack's declaration
    interface ColumnMeta<TData extends RowData, TValue> {
        /** What `QuillDataTableSkeleton` draws in this column's cells while the table loads. Defaults to text. */
        skeleton?: SkeletonShape
    }
}

type SkeletonColumn = { id?: string; header?: unknown; meta?: { expand?: boolean; skeleton?: SkeletonShape } }

function SkeletonCellContent({
    shape,
    row,
    expand,
}: {
    shape: SkeletonShape
    row: number
    expand: boolean
}): JSX.Element {
    const textWidth = row % 2 === 0 ? 'w-40' : 'w-28'
    if (shape === 'icon-text') {
        return (
            <div className="flex h-6 min-w-48 items-center gap-2">
                <Skeleton className="size-4 shrink-0" />
                <Skeleton className={`h-3 ${textWidth}`} />
            </div>
        )
    }
    if (shape === 'avatar-text') {
        return (
            <div className="flex w-36 items-center gap-2">
                <Skeleton className="size-5 shrink-0 rounded-full" />
                <Skeleton className="h-3 w-20" />
            </div>
        )
    }
    if (shape === 'tags') {
        return (
            <div className="flex w-36 gap-1">
                <Skeleton className="h-5 w-14" />
                <Skeleton className="h-5 w-12" />
            </div>
        )
    }
    if (shape === 'icon') {
        return (
            <div className="w-8">
                <Skeleton className="ml-auto size-4" />
            </div>
        )
    }
    if (expand) {
        return (
            <div className="flex h-6 min-w-48 items-center">
                <Skeleton className={`h-3 ${textWidth}`} />
            </div>
        )
    }
    return (
        <div className="w-24">
            <Skeleton className="h-3 w-20" />
        </div>
    )
}

/**
 * A quill table's real header over placeholder rows, for its first load. Pass the table's own `columns`;
 * each one's `meta.skeleton` picks the placeholder shape, and `meta.expand` marks the column that takes the slack.
 */
export function QuillDataTableSkeleton({ columns, label }: { columns: SkeletonColumn[]; label: string }): JSX.Element {
    return (
        <div aria-busy aria-label={label}>
            <Table fullWidth size="sm" className="**:data-expand:min-w-64 **:data-expand:max-w-0">
                <TableHeader>
                    <TableRow>
                        {columns.map((column, index) => (
                            <TableHead key={column.id ?? index} expand={column.meta?.expand}>
                                {typeof column.header === 'string' && column.header}
                            </TableHead>
                        ))}
                    </TableRow>
                </TableHeader>
                <TableBody aria-hidden>
                    {Array.from({ length: 6 }, (_, row) => (
                        <TableRow key={row}>
                            {columns.map((column, index) => (
                                <TableCell key={column.id ?? index} expand={column.meta?.expand}>
                                    <SkeletonCellContent
                                        shape={column.meta?.skeleton ?? 'text'}
                                        row={row}
                                        expand={!!column.meta?.expand}
                                    />
                                </TableCell>
                            ))}
                        </TableRow>
                    ))}
                </TableBody>
            </Table>
        </div>
    )
}
