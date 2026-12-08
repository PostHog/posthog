import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { QuillTableSkeleton } from 'lib/components/QuillTableSkeleton/QuillTableSkeleton'
import { dayjs } from 'lib/dayjs'
import { InsightEmptyState, InsightErrorState } from 'scenes/insights/EmptyStates'

import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { buildSampleTable } from '~/queries/nodes/DataTable/buildSampleTable'
import { dataTableLogic } from '~/queries/nodes/DataTable/dataTableLogic'
import { DataTableNode } from '~/queries/schema/schema-general'
import { QueryContext } from '~/queries/types'
import { InsightLogicProps } from '~/types'

export interface QuillEventsTableEmptyProps {
    loading: boolean
    query: DataTableNode
    context: QueryContext<DataTableNode>
    insightProps: InsightLogicProps<DataTableNode>
}

export function QuillEventsTableEmpty({
    loading,
    query,
    context,
    insightProps,
}: QuillEventsTableEmptyProps): JSX.Element {
    const { response, responseError, responseErrorObject, queryId, queryCancelled } = useValues(dataNodeLogic)
    const { loadData } = useActions(dataNodeLogic)
    const { columnsInResponse, columnsInQuery } = useValues(dataTableLogic)
    const allColumns = columnsInResponse ?? columnsInQuery
    const sampleTable = useMemo(
        () =>
            context.dataTableSampleRows
                ? buildSampleTable(context.dataTableSampleRows, allColumns, query, context, dayjs())
                : undefined,
        [context, allColumns, query]
    )

    if (loading) {
        return <QuillTableSkeleton label="Loading events" />
    }
    if (responseError) {
        return (
            <InsightErrorState
                query={query}
                queryId={responseErrorObject?.queryId ?? queryId}
                titleStatus={responseErrorObject?.status}
                retryAfterTimestamp={responseErrorObject?.retryAfterTimestamp}
                excludeDetail={queryCancelled}
                onRetry={() => loadData('force_blocking')}
                title={errorTitle(queryCancelled, response, responseError)}
            />
        )
    }
    return (
        <InsightEmptyState
            heading={context.emptyStateHeading}
            detail={context.emptyStateDetail}
            icon={context.emptyStateIcon}
            sampleDataVariant="table"
            sampleTable={sampleTable}
            insightProps={insightProps}
        />
    )
}

function errorTitle(queryCancelled: boolean, response: unknown, responseError: string): string {
    if (queryCancelled) {
        return 'The query was cancelled'
    }
    return response && typeof response === 'object' && 'error' in response ? (response.error as string) : responseError
}
