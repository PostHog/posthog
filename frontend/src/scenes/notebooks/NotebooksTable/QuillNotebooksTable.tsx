import type { ColumnDef, SortingState } from '@tanstack/react-table'
import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { IconEllipsis, IconSearch, IconTrash } from '@posthog/icons'
import {
    Badge,
    Button,
    Callout,
    CalloutActions,
    CalloutClose,
    CalloutContent,
    CalloutDescription,
    CalloutTitle,
    Card,
    DataTable,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    Text,
    cn,
} from '@posthog/quill'

import { QuillTablePagination } from 'lib/components/QuillTablePagination/QuillTablePagination'
import { QuillTableSkeleton } from 'lib/components/QuillTableSkeleton/QuillTableSkeleton'
import { TZLabel } from 'lib/components/TZLabel'
import { lemonBannerLogic } from 'lib/lemon-ui/LemonBanner/lemonBannerLogic'
import { Sorting } from 'lib/lemon-ui/LemonTable'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { AnalyticsOwner } from 'scenes/analytics/AnalyticsOwner'
import { AnalyticsSearchInput } from 'scenes/analytics/AnalyticsSearchInput'
import { urls } from 'scenes/urls'

import { notebooksModel } from '~/models/notebooksModel'

import { notebookPanelLogic } from '../NotebookPanel/notebookPanelLogic'
import { NotebookListItemType } from '../types'
import { DEFAULT_FILTERS, notebooksTableLogic } from './notebooksTableLogic'
import { QuillNotebooksFilterMenu } from './QuillNotebooksFilterMenu'

const WELCOME_DISMISS_KEY = 'notebooks-preview-banner'

function toSortingState(sorting: Sorting | null): SortingState {
    if (!sorting) {
        return []
    }
    const descending = sorting.columnKey.startsWith('-')
    return [{ id: sorting.columnKey.replace(/^-/, ''), desc: descending ? sorting.order === 1 : sorting.order === -1 }]
}

function sortValue(notebook: NotebookListItemType, columnId: string): string {
    if (columnId === 'title') {
        return notebook.title ?? 'Untitled'
    }
    return String(notebook[columnId as keyof NotebookListItemType] ?? '')
}

/** Sorts the loaded page the way the Lemon table does, so a sort survives a reload. */
function sortNotebooks(notebooks: NotebookListItemType[], sorting: SortingState): NotebookListItemType[] {
    const [sort] = sorting
    if (!sort) {
        return notebooks
    }
    const direction = sort.desc ? -1 : 1
    return [...notebooks].sort((a, b) => direction * sortValue(a, sort.id).localeCompare(sortValue(b, sort.id)))
}

function NotebookRowMenu({ notebook }: { notebook: NotebookListItemType }): JSX.Element | null {
    if (notebook.is_template) {
        return null
    }
    return (
        <DropdownMenu>
            <DropdownMenuTrigger render={<Button size="icon-sm" aria-label="more" tooltip="More" />}>
                <IconEllipsis />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
                <DropdownMenuItem
                    variant="destructive"
                    onClick={() => notebooksModel.actions.deleteNotebook(notebook.short_id, notebook?.title)}
                >
                    <IconTrash />
                    Delete
                </DropdownMenuItem>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}

const COLUMNS: ColumnDef<NotebookListItemType>[] = [
    {
        id: 'title',
        header: 'Title',
        meta: { expand: true },
        cell: ({ row }) => {
            const { title, short_id, is_template } = row.original
            return (
                <div className="flex min-w-0 items-center gap-2">
                    <Button
                        variant="link-foreground"
                        size="sm"
                        nativeButton={false}
                        render={<LinkPrimitive to={urls.notebook(short_id)} />}
                        className="font-semibold"
                        data-attr="notebook-title"
                    >
                        <span className="truncate">{title || 'Untitled'}</span>
                    </Button>
                    {is_template && <Badge variant="info">TEMPLATE</Badge>}
                </div>
            )
        },
    },
    {
        id: 'created_by',
        header: 'Created by',
        enableSorting: false,
        cell: ({ row }) => <AnalyticsOwner owner={row.original.created_by} className="max-w-40" />,
    },
    {
        id: 'created_at',
        header: 'Created',
        sortDescFirst: true,
        cell: ({ row }) => (
            <Text size="xs" variant="muted" className="whitespace-nowrap" render={<span />}>
                <TZLabel time={row.original.created_at} />
            </Text>
        ),
    },
    {
        id: 'last_modified_at',
        header: 'Last modified',
        sortDescFirst: true,
        cell: ({ row }) =>
            row.original.last_modified_at ? (
                <Text size="xs" variant="muted" className="whitespace-nowrap" render={<span />}>
                    <TZLabel time={row.original.last_modified_at} />
                </Text>
            ) : null,
    },
    {
        id: 'actions',
        header: '',
        enableSorting: false,
        meta: { align: 'right' },
        cell: ({ row }) => <NotebookRowMenu notebook={row.original} />,
    },
]

function NotebooksWelcomeCallout(): JSX.Element | null {
    const { notebookTemplates } = useValues(notebooksTableLogic)
    const { selectNotebook } = useActions(notebookPanelLogic)
    const { isDismissed } = useValues(lemonBannerLogic({ dismissKey: WELCOME_DISMISS_KEY }))
    const { dismiss } = useActions(lemonBannerLogic({ dismissKey: WELCOME_DISMISS_KEY }))

    if (isDismissed) {
        return null
    }
    return (
        <Callout tone="info">
            <CalloutContent>
                <CalloutTitle>Welcome to Notebooks</CalloutTitle>
                <CalloutDescription>
                    A great way to bring Insights, Replays, Feature Flags and many more PostHog products together into
                    one place.
                </CalloutDescription>
            </CalloutContent>
            <CalloutActions>
                <Button variant="outline" onClick={() => selectNotebook(notebookTemplates[0].short_id)}>
                    Get started
                </Button>
            </CalloutActions>
            <CalloutClose onClick={dismiss} />
        </Callout>
    )
}

function NotebooksEmptyState({
    search,
    onClearSearch,
    onClearFilters,
}: {
    search: string
    onClearSearch?: () => void
    onClearFilters?: () => void
}): JSX.Element {
    return (
        <Empty data-attr="notebooks-empty-state">
            <EmptyHeader>
                <EmptyMedia variant="icon">
                    <IconSearch />
                </EmptyMedia>
                <EmptyTitle>
                    {search ? `No notebooks match "${search}"` : 'No notebooks match these filters'}
                </EmptyTitle>
                <EmptyDescription>Try a different search, or change the filters.</EmptyDescription>
            </EmptyHeader>
            {(onClearSearch || onClearFilters) && (
                <EmptyContent className="flex-row justify-center">
                    {onClearSearch && (
                        <Button variant="outline" onClick={onClearSearch}>
                            Clear search
                        </Button>
                    )}
                    {onClearFilters && (
                        <Button variant="outline" onClick={onClearFilters}>
                            Clear filters
                        </Button>
                    )}
                </EmptyContent>
            )}
        </Empty>
    )
}

export function QuillNotebooksTable(): JSX.Element {
    const { notebooksAndTemplates, filters, notebooksResponse, notebooksResponseLoading, tableSorting, pagination } =
        useValues(notebooksTableLogic)
    const { setFilters, setPage, tableSortingChanged } = useActions(notebooksTableLogic)

    const sorting = toSortingState(tableSorting)
    const rows = useMemo(
        () => sortNotebooks(notebooksAndTemplates, toSortingState(tableSorting)),
        [notebooksAndTemplates, tableSorting]
    )
    const filtersOn = filters.contains.length > 0 || filters.createdBy !== DEFAULT_FILTERS.createdBy
    const clearFilters = (): void => setFilters({ contains: [], createdBy: null })
    const total = pagination.entryCount ?? 0
    const pageSize = pagination.pageSize ?? rows.length

    const onSortingChange = ([sort]: SortingState): void =>
        tableSortingChanged(sort ? { columnKey: sort.id, order: sort.desc ? -1 : 1 } : null)

    const renderBody = (): JSX.Element => {
        if (notebooksResponse === null && notebooksResponseLoading) {
            return <QuillTableSkeleton label="Loading notebooks" />
        }
        if (!notebooksResponseLoading && rows.length === 0) {
            return (
                <NotebooksEmptyState
                    search={filters.search}
                    onClearSearch={filters.search ? () => setFilters({ search: '' }) : undefined}
                    onClearFilters={filtersOn ? clearFilters : undefined}
                />
            )
        }
        return (
            <Card size="sm" flush className="pt-0">
                <div
                    className={cn('transition-opacity', notebooksResponseLoading && 'opacity-60')}
                    aria-busy={notebooksResponseLoading}
                    data-attr="notebooks-table"
                >
                    <DataTable
                        columns={COLUMNS}
                        data={rows}
                        fullWidth
                        size="sm"
                        getRowId={(notebook) => notebook.short_id}
                        sorting={sorting}
                        onSortingChange={onSortingChange}
                    />
                </div>
                {total > pageSize && pageSize > 0 && (
                    <QuillTablePagination
                        currentPage={pagination.currentPage ?? 1}
                        pageCount={Math.ceil(total / pageSize)}
                        pageSize={pageSize}
                        total={total}
                        onPageChange={setPage}
                    />
                )}
            </Card>
        )
    }

    return (
        <div data-quill className="flex flex-col gap-4">
            <NotebooksWelcomeCallout />
            <div className="flex items-center gap-2">
                <AnalyticsSearchInput
                    value={filters.search}
                    onChange={(search) => setFilters({ search })}
                    label="Search for notebooks"
                    placeholder="Search for notebooks"
                    dataAttr="notebooks-search"
                    className="w-72 max-w-full"
                />
                <QuillNotebooksFilterMenu
                    filters={filters}
                    setFilters={setFilters}
                    active={filtersOn}
                    onClear={clearFilters}
                />
            </div>
            {renderBody()}
        </div>
    )
}
