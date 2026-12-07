import { useValues } from 'kea'

import { LemonTag } from '@posthog/lemon-ui'
import { Badge, Skeleton } from '@posthog/quill'

import { LemonSkeleton } from 'lib/lemon-ui/LemonSkeleton'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { insightLogic } from 'scenes/insights/insightLogic'

import { Query } from '~/queries/Query/Query'
import { QuerySchema } from '~/queries/schema/schema-general'
import { isSavedInsightNode } from '~/queries/utils'

import { getFilteredNotebookQuery, notebookFilteredBlockKey, NotebookFilters } from './notebookFilters'
import { NotebookFiltersAppliedTag } from './NotebookFiltersAppliedTag'

export function NotebookFilteredQuery({
    shortId,
    nodeId,
    filters,
    unfiltered,
    query,
}: {
    shortId: string
    nodeId: string
    filters: NotebookFilters
    unfiltered: JSX.Element
    query: QuerySchema
}): JSX.Element {
    const savedId = isSavedInsightNode(query) ? query.shortId : null
    const { insight, insightLoading } = useValues(
        insightLogic({ dashboardItemId: savedId ?? 'new', retainResponseOnUnmount: !!savedId })
    )
    const quillSurface = useQuillSurface()
    if (savedId && !insight.query && insightLoading) {
        return quillSurface ? (
            <Skeleton className="h-full w-full" data-quill />
        ) : (
            <LemonSkeleton className="h-full w-full" />
        )
    }
    const filtered = getFilteredNotebookQuery(savedId ? insight.query : query, filters)
    if (!filtered) {
        return (
            <div className="flex h-full flex-col">
                {quillSurface ? (
                    <Badge className="self-start" data-quill>
                        Notebook filters don’t apply to this query
                    </Badge>
                ) : (
                    <LemonTag className="self-start">Notebook filters don’t apply to this query</LemonTag>
                )}
                {unfiltered}
            </div>
        )
    }
    const key = notebookFilteredBlockKey(shortId, nodeId, filters)
    const embeddedQuery = { ...filtered, full: false, embedded: true }
    return (
        <>
            <NotebookFiltersAppliedTag />
            <Query
                key={key}
                uniqueKey={key}
                query={embeddedQuery}
                context={{
                    insightProps: {
                        dashboardItemId: `new-AdHoc.${key}`,
                        query: embeddedQuery,
                        retainResponseOnUnmount: true,
                    },
                }}
                embedded
                readOnly
            />
        </>
    )
}
