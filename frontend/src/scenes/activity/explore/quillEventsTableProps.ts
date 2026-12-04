import { DataNodeLogicProps } from '~/queries/nodes/DataNode/dataNodeLogic'
import { DataTableLogicProps } from '~/queries/nodes/DataTable/dataTableLogic'
import { insightVizDataNodeKey } from '~/queries/nodes/InsightViz/insightVizKeys'
import { DataTableNode, EventsQuery } from '~/queries/schema/schema-general'
import { QueryContext } from '~/queries/types'
import { InsightLogicProps } from '~/types'

export interface QuillEventsTableLogicProps {
    insightProps: InsightLogicProps<DataTableNode>
    dataNodeLogicProps: DataNodeLogicProps
    dataTableLogicProps: DataTableLogicProps
}

/**
 * The logic props the query `DataTable` derives for this `uniqueKey`, so saved queries, column changes and exports
 * reach the same logics.
 */
export function quillEventsTableLogicProps(
    uniqueKey: string,
    query: DataTableNode & { source: EventsQuery },
    context: QueryContext<DataTableNode>
): QuillEventsTableLogicProps {
    const dataKey = `DataNode.${uniqueKey}`
    const insightProps: InsightLogicProps<DataTableNode> = context.insightProps || {
        dashboardItemId: `new-AdHoc.${dataKey}`,
        dataNodeCollectionId: dataKey,
    }
    const dataNodeLogicProps: DataNodeLogicProps = {
        query: query.source,
        key: context.dataNodeLogicKey ?? insightVizDataNodeKey(insightProps),
        retainResponseOnUnmount: insightProps.retainResponseOnUnmount,
        dataNodeCollectionId: context.insightProps?.dataNodeCollectionId || dataKey,
        refresh: context.refresh,
        maxPaginationLimit: context.dataTableMaxPaginationLimit,
        maxPaginationRows: context.dataTableMaxPaginationRows,
        limitContext: context.limitContext,
        captureQueryTelemetry: context.dataTableCaptureQueryTelemetry,
    }
    const dataTableLogicProps: DataTableLogicProps = {
        query,
        vizKey: uniqueKey,
        dataKey,
        dataNodeLogicKey: dataNodeLogicProps.key,
        context,
    }
    return { insightProps, dataNodeLogicProps, dataTableLogicProps }
}
