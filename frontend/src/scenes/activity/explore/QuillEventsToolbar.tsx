import { useValues } from 'kea'

import { DateRange } from '~/queries/nodes/DataNode/DateRange'
import { ElapsedTime } from '~/queries/nodes/DataNode/ElapsedTime'
import { Reload } from '~/queries/nodes/DataNode/Reload'
import { TestAccountFilters } from '~/queries/nodes/DataNode/TestAccountFilters'
import { ColumnConfigurator } from '~/queries/nodes/DataTable/ColumnConfigurator/ColumnConfigurator'
import { DataTableExport } from '~/queries/nodes/DataTable/DataTableExport'
import { dataTableLogic } from '~/queries/nodes/DataTable/dataTableLogic'
import { DataTableOpenEditor } from '~/queries/nodes/DataTable/DataTableOpenEditor'
import { DataTableViewReplays } from '~/queries/nodes/DataTable/DataTableViewReplays'
import { QueryFeature } from '~/queries/nodes/DataTable/queryFeatures'
import { SavedQueries } from '~/queries/nodes/DataTable/SavedQueries'
import { EventName } from '~/queries/nodes/EventsNode/EventName'
import { EventPropertyFilters } from '~/queries/nodes/EventsNode/EventPropertyFilters'
import { DataTableNode, EventsQuery } from '~/queries/schema/schema-general'
import { QueryContext } from '~/queries/types'

export interface QuillEventsToolbarProps {
    query: DataTableNode & { source: EventsQuery }
    setQuery: (query: DataTableNode) => void
    context: QueryContext<DataTableNode>
}

/** The Lemon events table's toolbar controls. Rendered inside a quill surface, so the ones with a quill sibling switch. */
export function QuillEventsToolbar({ query, setQuery, context }: QuillEventsToolbarProps): JSX.Element {
    const { queryWithDefaults, sourceFeatures } = useValues(dataTableLogic)
    const {
        showDateRange,
        showEventFilter,
        showPropertyFilter,
        showTestAccountFilters,
        showSavedQueries,
        showReload,
        showElapsedTime,
        showTimings,
        showColumnConfigurator,
        showPersistentColumnConfigurator,
        showExport,
        showOpenEditorButton,
    } = queryWithDefaults
    const setSource = (source: EventsQuery): void => setQuery({ ...query, source })

    return (
        <div className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center gap-2">
                {showDateRange && sourceFeatures.has(QueryFeature.dateRangePicker) && (
                    <DateRange query={query.source} setQuery={setSource} />
                )}
                {showEventFilter && sourceFeatures.has(QueryFeature.eventNameFilter) && (
                    <EventName
                        query={query.source}
                        setQuery={(source) => setSource(source as EventsQuery)}
                        includeHiddenEvents={context.includeHiddenEvents}
                    />
                )}
                {showPropertyFilter && sourceFeatures.has(QueryFeature.eventPropertyFilters) && (
                    <EventPropertyFilters
                        query={query.source}
                        setQuery={setSource}
                        taxonomicGroupTypes={Array.isArray(showPropertyFilter) ? showPropertyFilter : undefined}
                    />
                )}
                <div className="flex-1" />
                {showTestAccountFilters && sourceFeatures.has(QueryFeature.testAccountFilters) && (
                    <TestAccountFilters query={query.source} setQuery={(source) => setSource(source as EventsQuery)} />
                )}
                {showSavedQueries && sourceFeatures.has(QueryFeature.savedEventsQueries) && (
                    <SavedQueries query={query} setQuery={setQuery} />
                )}
            </div>
            <div className="flex flex-wrap items-center gap-2">
                {showReload && <Reload />}
                {showElapsedTime && <ElapsedTime showTimings={showTimings} />}
                <div className="flex-1" />
                {(showColumnConfigurator || showPersistentColumnConfigurator) &&
                    sourceFeatures.has(QueryFeature.columnConfigurator) && (
                        <ColumnConfigurator query={queryWithDefaults} setQuery={setQuery} />
                    )}
                <DataTableViewReplays />
                {showExport && (
                    <DataTableExport
                        query={query}
                        setQuery={setQuery}
                        fileNameForExport={context.fileNameForExport}
                        excludedColumns={context.dataTableExportExcludedColumns}
                        downloadQuery={context.dataTableExportQuery}
                        iconOnly={context.dataTableExportIconOnly}
                    />
                )}
                {showExport && showOpenEditorButton && <DataTableOpenEditor query={query} setQuery={setQuery} />}
            </div>
        </div>
    )
}
