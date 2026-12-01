import { useActions, useValues } from 'kea'

import {
    Button,
    DataTable,
    DataTableProps,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    Skeleton,
    Text,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
    cn,
} from '@posthog/quill'

import { humanFriendlyLargeNumber, humanFriendlyNumber } from 'lib/utils/numbers'

import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { DataTableNode, ErrorTrackingIssue } from '~/queries/schema/schema-general'

import { IssueListIssue } from 'products/error_tracking/frontend/components/IssueListIssue'
import { bulkSelectLogic } from 'products/error_tracking/frontend/logics/bulkSelectLogic'
import { issuesDataNodeLogic } from 'products/error_tracking/frontend/logics/issuesDataNodeLogic'

import { IssueListVolume } from './IssueListVolume'

const COUNT_COLUMNS = [
    ['occurrences', 'Occurrences'],
    ['sessions', 'Sessions'],
    ['users', 'Users'],
] as const
const MISSING_SESSION_IDS = 'No $session_id was set for any event in this issue'

const COLUMNS: DataTableProps<ErrorTrackingIssue, unknown>['columns'] = [
    {
        id: 'error',
        header: 'Issue',
        meta: { expand: true },
        cell: ({ row }) => <IssueListIssue record={row.original} quill />,
    },
    {
        id: 'volume',
        header: 'Volume',
        meta: { align: 'center' },
        cell: ({ row }) => (
            <div className="w-20 @2xl/main-content:w-48">
                <IssueListVolume record={row.original} />
            </div>
        ),
    },
    ...COUNT_COLUMNS.map(([id, header]): DataTableProps<ErrorTrackingIssue, unknown>['columns'][number] => ({
        id,
        header,
        meta: { align: 'center' },
        cell: ({ row }) => {
            const count = row.original.aggregations?.[id] ?? 0
            return id === 'sessions' && count === 0 ? (
                <Tooltip>
                    <TooltipTrigger delay={0} render={<span aria-label={MISSING_SESSION_IDS} />}>
                        -
                    </TooltipTrigger>
                    <TooltipContent>{MISSING_SESSION_IDS}</TooltipContent>
                </Tooltip>
            ) : (
                <Text size="sm" weight="medium" className="tabular-nums" render={<span />} translate="no">
                    {humanFriendlyLargeNumber(count)}
                </Text>
            )
        },
    })),
]

export function QuillIssuesTable({
    dataNodeKey,
    query,
    emptyStateHeading,
    emptyStateDetail,
}: {
    dataNodeKey: string
    query: DataTableNode['source']
    emptyStateHeading: string
    emptyStateDetail: string
}): JSX.Element {
    const nodeLogic = dataNodeLogic({ key: dataNodeKey, query, refresh: 'blocking' })
    const { responseLoading, responseError, queryCancelled, canLoadNextData, nextDataLoading } = useValues(nodeLogic)
    const { loadNextData } = useActions(nodeLogic)
    const { results } = useValues(issuesDataNodeLogic)
    const { reloadData } = useActions(issuesDataNodeLogic)
    const { selectedIssueIds } = useValues(bulkSelectLogic)
    const { setSelectedIssueIds } = useActions(bulkSelectLogic)

    if (responseLoading && results.length === 0) {
        return (
            <div data-quill aria-busy className="flex flex-col gap-2">
                <Skeleton className="h-24 w-full" />
                <Skeleton className="h-24 w-full" />
                <Skeleton className="h-24 w-full" />
            </div>
        )
    }

    if (responseError || (queryCancelled && results.length === 0)) {
        return (
            <div data-quill>
                <Empty role="alert">
                    <EmptyHeader>
                        <EmptyTitle>{queryCancelled ? 'The query was cancelled' : 'Could not load issues'}</EmptyTitle>
                        {responseError && !queryCancelled && <EmptyDescription>{responseError}</EmptyDescription>}
                    </EmptyHeader>
                    <EmptyContent>
                        <Button variant="outline" onClick={reloadData}>
                            Retry
                        </Button>
                    </EmptyContent>
                </Empty>
            </div>
        )
    }

    return (
        <div data-quill className="flex min-w-0 flex-col gap-2" aria-busy={responseLoading}>
            <DataTable
                columns={COLUMNS}
                data={results}
                size="sm"
                fullWidth
                stickyHeader="page"
                selectable
                getRowId={(issue) => issue.id}
                rowSelectionLabel={(issue) => `Select ${issue.name || 'issue'}`}
                rowSelection={Object.fromEntries(selectedIssueIds.map((id) => [id, true]))}
                onRowSelectionChange={(selection) =>
                    setSelectedIssueIds(Object.keys(selection).filter((id) => selection[id]))
                }
                className={cn(
                    '[&_td[data-expand]]:max-w-0 @max-2xl/main-content:[&_:is(th,td)]:px-2 @max-2xl/main-content:[--quill-table-sticky-top:0px]',
                    responseLoading && !nextDataLoading && 'opacity-60'
                )}
                empty={
                    <Empty>
                        <EmptyHeader>
                            <EmptyTitle>{emptyStateHeading}</EmptyTitle>
                            <EmptyDescription>{emptyStateDetail}</EmptyDescription>
                        </EmptyHeader>
                    </Empty>
                }
            />
            {results.length > 0 && (
                <div className="flex flex-wrap items-center justify-between gap-2">
                    <Text size="xs" variant="muted" render={<span />}>
                        {results.length === 1
                            ? 'Showing 1 issue'
                            : `Showing ${humanFriendlyNumber(results.length)} issues`}
                    </Text>
                    {(canLoadNextData || nextDataLoading) && (
                        <Button
                            variant="outline"
                            loading={nextDataLoading}
                            disabled={responseLoading}
                            onClick={loadNextData}
                        >
                            Load more
                        </Button>
                    )}
                </div>
            )}
        </div>
    )
}
