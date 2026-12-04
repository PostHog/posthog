import { useActions, useValues } from 'kea'
import { Suspense, useMemo } from 'react'

import { QuillTableSkeleton } from 'lib/components/QuillTableSkeleton/QuillTableSkeleton'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { ChunkLoadErrorBoundary } from 'scenes/ChunkLoadErrorBoundary'

import { ErrorBoundary } from '~/layout/ErrorBoundary'
import { QueryFeature } from '~/queries/nodes/DataTable/queryFeatures'
import { Query } from '~/queries/Query/Query'
import { isDataTableNode } from '~/queries/schema/node-guards'
import { DataTableNode, EventsQuery, Node } from '~/queries/schema/schema-general'
import { QueryContext } from '~/queries/types'
import { isEventsQuery } from '~/queries/utils'

import { widerActivityRange } from './defaults'
import { eventsSceneLogic } from './eventsSceneLogic'
import { EventsWidenRangeDetail } from './EventsWidenRangeDetail'
import { SAMPLE_EVENTS_SOURCE } from './sampleEventRows'

// Lazy, so the flag-off scene does not load the quill table and TanStack.
const QuillEventsTable = lazyWithRetry(() =>
    import('./QuillEventsTable').then(({ QuillEventsTable }) => ({ default: QuillEventsTable }))
)

export function EventsSceneTable(): JSX.Element {
    const { query } = useValues(eventsSceneLogic())
    const { setQuery } = useActions(eventsSceneLogic())
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const eventsTableQuery = asEventsTableQuery(query)
    const widened = useMemo(() => (eventsTableQuery ? widenedEventsQuery(eventsTableQuery) : null), [eventsTableQuery])

    // Stable across renders, so the quill table keeps its columns and memoized rows while it loads.
    const queryContext = useMemo<QueryContext<DataTableNode>>(
        () => ({
            showOpenEditorButton: true,
            extraDataTableQueryFeatures: [QueryFeature.highlightExceptionEventRows],
            dataTableMaxPaginationLimit: 200,
            // A live-data explorer over captured events, so it keeps the hidden ones selectable.
            includeHiddenEvents: true,
            dataTableSampleRows: SAMPLE_EVENTS_SOURCE,
            // The scene defaults to the last hour, so an empty list is often a narrow window,
            // not missing data. Offer the next wider range in one click.
            emptyStateDetail: widened ? (
                <EventsWidenRangeDetail
                    label={widened.label}
                    onWiden={() => setQuery(widened.query)}
                    quill={todayRailNav}
                />
            ) : undefined,
        }),
        [widened, setQuery, todayRailNav]
    )

    if (todayRailNav && eventsTableQuery) {
        // The same boundaries `Query` puts around its table, so a failure replaces the table, not the scene.
        return (
            <ErrorBoundary>
                <ChunkLoadErrorBoundary>
                    <Suspense fallback={<QuillTableSkeleton label="Loading events" />}>
                        <QuillEventsTable
                            attachTo={eventsSceneLogic()}
                            uniqueKey="events-scene"
                            query={eventsTableQuery}
                            setQuery={setQuery}
                            context={queryContext}
                        />
                    </Suspense>
                </ChunkLoadErrorBoundary>
            </ErrorBoundary>
        )
    }
    return (
        <Query
            attachTo={eventsSceneLogic()}
            uniqueKey="events-scene"
            query={query}
            setQuery={setQuery}
            context={queryContext}
        />
    )
}

function asEventsTableQuery(query: Node): (DataTableNode & { source: EventsQuery }) | null {
    return isDataTableNode(query) && isEventsQuery(query.source)
        ? (query as DataTableNode & { source: EventsQuery })
        : null
}

function widenedEventsQuery(
    query: DataTableNode & { source: EventsQuery }
): { query: DataTableNode; label: string } | null {
    const range = widerActivityRange(query.source.after, query.source.before)
    return range ? { query: { ...query, source: { ...query.source, after: range.after } }, label: range.label } : null
}
