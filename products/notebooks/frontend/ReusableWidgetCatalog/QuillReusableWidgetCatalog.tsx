import { useActions, useValues } from 'kea'

import { IconSearch } from '@posthog/icons'
import {
    Badge,
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    Card,
    DataTable,
    Empty,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    Text,
    cn,
    type DataTableProps,
} from '@posthog/quill'

import { QuillTablePagination } from 'lib/components/QuillTablePagination/QuillTablePagination'
import { QuillTableSkeleton } from 'lib/components/QuillTableSkeleton/QuillTableSkeleton'
import { TZLabel } from 'lib/components/TZLabel'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { AnalyticsSearchInput } from 'scenes/analytics/AnalyticsSearchInput'
import { urls } from 'scenes/urls'

import type { ReusableWidgetSummaryApi } from 'products/notebooks/frontend/generated/api.schemas'

import { reusableWidgetCatalogLogic } from './reusableWidgetCatalogLogic'

const COLUMNS: DataTableProps<ReusableWidgetSummaryApi, unknown>['columns'] = [
    {
        id: 'name',
        header: 'Widget',
        enableSorting: false,
        meta: { expand: true },
        cell: ({ row }) => {
            const widget = row.original
            return (
                <div className="flex min-w-0 flex-col items-start gap-1 py-1">
                    <Button
                        variant="link-foreground"
                        size="sm"
                        nativeButton={false}
                        render={<LinkPrimitive to={urls.reusableWidget(widget.id)} />}
                        className="font-semibold"
                    >
                        {widget.name}
                    </Button>
                    {widget.description ? (
                        <Text size="xs" variant="muted" className="line-clamp-2">
                            {widget.description}
                        </Text>
                    ) : null}
                    {widget.tags.length ? (
                        <div className="flex flex-wrap gap-1">
                            {widget.tags.map((tag) => (
                                <Badge key={tag}>{tag}</Badge>
                            ))}
                        </div>
                    ) : null}
                </div>
            )
        },
    },
    { id: 'version_count', accessorKey: 'version_count', header: 'Versions', enableSorting: false },
    { id: 'instance_count', accessorKey: 'instance_count', header: 'Uses', enableSorting: false },
    {
        id: 'updated_at',
        header: 'Updated',
        enableSorting: false,
        cell: ({ row }) => (
            <Text size="xs" variant="muted" className="whitespace-nowrap" render={<span />}>
                <TZLabel time={row.original.updated_at} />
            </Text>
        ),
    },
]

export function QuillReusableWidgetCatalog(): JSX.Element {
    const { pagination, reusableWidgets, reusableWidgetsError, reusableWidgetsResponseLoading, search } =
        useValues(reusableWidgetCatalogLogic)
    const { loadReusableWidgets, setSearch, setPage } = useActions(reusableWidgetCatalogLogic)

    const total = pagination.entryCount ?? 0
    const pageSize = pagination.pageSize ?? reusableWidgets.length

    const renderBody = (): JSX.Element | null => {
        if (reusableWidgetsError) {
            return null
        }
        if (reusableWidgetsResponseLoading && reusableWidgets.length === 0) {
            return <QuillTableSkeleton label="Loading reusable widgets" />
        }
        if (reusableWidgets.length === 0) {
            return (
                <Empty>
                    <EmptyHeader>
                        {search ? (
                            <EmptyMedia variant="icon">
                                <IconSearch />
                            </EmptyMedia>
                        ) : null}
                        <EmptyTitle>
                            {search ? `No reusable widgets match "${search}"` : 'No reusable widgets yet'}
                        </EmptyTitle>
                        <EmptyDescription>
                            {search ? 'Try a different search.' : 'Convert a generated notebook widget to add it here.'}
                        </EmptyDescription>
                    </EmptyHeader>
                </Empty>
            )
        }
        return (
            <Card size="sm" flush className="pt-0">
                <div
                    className={cn('transition-opacity', reusableWidgetsResponseLoading && 'opacity-60')}
                    aria-busy={reusableWidgetsResponseLoading}
                >
                    <DataTable
                        columns={COLUMNS}
                        data={reusableWidgets}
                        fullWidth
                        size="sm"
                        getRowId={(widget) => widget.id}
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
            <AnalyticsSearchInput
                value={search}
                onChange={setSearch}
                label="Search reusable widgets"
                placeholder="Search reusable widgets"
                dataAttr="reusable-widget-search"
                className="w-72 max-w-full"
            />
            {reusableWidgetsError ? (
                <Callout tone="destructive">
                    <CalloutContent>
                        <CalloutDescription>We couldn't load reusable widgets.</CalloutDescription>
                    </CalloutContent>
                    <CalloutActions>
                        <Button variant="outline" onClick={loadReusableWidgets}>
                            Retry
                        </Button>
                    </CalloutActions>
                </Callout>
            ) : null}
            {renderBody()}
        </div>
    )
}
