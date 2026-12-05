import {
    Badge,
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    Heading,
    Skeleton,
} from '@posthog/quill'

import type { SpaceMemoryEntryApi } from 'products/signals/frontend/generated/api.schemas'

import { SpaceContextMemoryEmpty } from './SpaceContextMemoryEmpty'
import { SpaceMemoryEntryList } from './SpaceMemoryEntryList'

export interface SpaceContextLearnedSectionProps {
    entries: SpaceMemoryEntryApi[]
    hasMemoryEntries: boolean
    loadedMemoryCount: number
    totalCount: number
    hasMore: boolean
    showLoading: boolean
    initialError: boolean
    refreshError: boolean
    memoryError: string | null
    memoryStateLoading: boolean
    loadingMore: boolean
    loadMoreError: string | null
    onRetryMemory: () => void
    onLoadMore: () => void
}

export function SpaceContextLearnedSection({
    entries,
    hasMemoryEntries,
    loadedMemoryCount,
    totalCount,
    hasMore,
    showLoading,
    initialError,
    refreshError,
    memoryError,
    memoryStateLoading,
    loadingMore,
    loadMoreError,
    onRetryMemory,
    onLoadMore,
}: SpaceContextLearnedSectionProps): JSX.Element {
    const countBadge = hasMore ? `${entries.length}+` : String(entries.length)
    const emptyTitle = hasMore ? 'No learned entries on this page' : 'Nothing learned yet'
    const emptyDescription = hasMore
        ? `None of the first ${loadedMemoryCount} memory entries are learned notes. Load more to check older entries.`
        : 'When scouts in this space save what they learn, read-only entries appear here.'

    return (
        <section
            className="flex flex-col gap-2"
            aria-label="Learned by scouts"
            data-attr="inbox-space-context-learned-section"
        >
            <div className="flex flex-wrap items-center gap-2">
                <Heading size="base" render={<h2 className="m-0" />}>
                    Learned by scouts
                </Heading>
                {hasMemoryEntries && (
                    <Badge className="tabular-nums" data-attr="inbox-space-context-learned-count">
                        {countBadge}
                    </Badge>
                )}
            </div>

            {refreshError && (
                <Callout tone="destructive" role="alert" data-attr="inbox-space-context-memory-refresh-error">
                    <CalloutIcon />
                    <CalloutContent>
                        <CalloutDescription>{memoryError}</CalloutDescription>
                    </CalloutContent>
                    <CalloutActions>
                        <Button
                            variant="outline"
                            size="sm"
                            loading={memoryStateLoading}
                            onClick={onRetryMemory}
                            data-attr="inbox-space-context-memory-retry"
                        >
                            Try again
                        </Button>
                    </CalloutActions>
                </Callout>
            )}

            {showLoading ? (
                <div
                    className="flex flex-col gap-2"
                    aria-busy="true"
                    aria-label="Loading scout memory"
                    data-attr="inbox-space-context-memory-loading"
                >
                    {[0, 1, 2].map((row) => (
                        <Skeleton key={row} className="h-20 w-full rounded-md" />
                    ))}
                </div>
            ) : initialError ? (
                <Empty className="py-8" data-attr="inbox-space-context-memory-error">
                    <EmptyHeader>
                        <EmptyTitle>Scout memory didn’t load</EmptyTitle>
                        <EmptyDescription>{memoryError}</EmptyDescription>
                    </EmptyHeader>
                    <EmptyContent>
                        <Button
                            variant="outline"
                            loading={memoryStateLoading}
                            onClick={onRetryMemory}
                            data-attr="inbox-space-context-memory-retry"
                        >
                            Try again
                        </Button>
                    </EmptyContent>
                </Empty>
            ) : entries.length === 0 ? (
                <SpaceContextMemoryEmpty
                    className="py-8"
                    emptyDataAttr="inbox-space-context-learned-empty"
                    title={emptyTitle}
                    description={emptyDescription}
                    hasMore={hasMore}
                    loadingMore={loadingMore}
                    loadMoreError={loadMoreError}
                    loadMoreDataAttr="inbox-space-context-learned-load-more"
                    onLoadMore={onLoadMore}
                />
            ) : (
                <SpaceMemoryEntryList
                    entries={entries}
                    hasMore={hasMore}
                    loadedTotalCount={loadedMemoryCount}
                    totalCount={totalCount}
                    loadingMore={loadingMore}
                    loadMoreError={loadMoreError}
                    onLoadMore={onLoadMore}
                    listDataAttr="inbox-space-context-learned-list"
                    loadMoreDataAttr="inbox-space-context-learned-load-more"
                />
            )}
        </section>
    )
}
