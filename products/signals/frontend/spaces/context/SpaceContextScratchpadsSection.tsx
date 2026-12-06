import { Badge, Collapsible, CollapsibleContent, CollapsibleTrigger, Text } from '@posthog/quill'

import type { SpaceMemoryEntryApi } from 'products/signals/frontend/generated/api.schemas'

import { SpaceContextMemoryEmpty } from './SpaceContextMemoryEmpty'
import { SpaceMemoryEntryList } from './SpaceMemoryEntryList'

export interface SpaceContextScratchpadsSectionProps {
    entries: SpaceMemoryEntryApi[]
    hasMemoryEntries: boolean
    loadedMemoryCount: number
    totalCount: number
    hasMore: boolean
    open: boolean
    loadingMore: boolean
    loadMoreError: string | null
    onOpenChange: (open: boolean) => void
    onLoadMore: () => void
}

export function SpaceContextScratchpadsSection({
    entries,
    hasMemoryEntries,
    loadedMemoryCount,
    totalCount,
    hasMore,
    open,
    loadingMore,
    loadMoreError,
    onOpenChange,
    onLoadMore,
}: SpaceContextScratchpadsSectionProps): JSX.Element {
    const countBadge = hasMore ? `${entries.length}+` : String(entries.length)
    const emptyTitle = hasMore ? 'No scratchpad entries on this page' : 'No scout scratchpads yet'
    const emptyDescription = hasMore
        ? `None of the first ${loadedMemoryCount} memory entries are scratchpad notes. Load more to check older entries.`
        : 'Working notes written by scouts in this space appear here.'

    return (
        <section
            className="flex flex-col gap-2"
            aria-label="Scout scratchpads"
            data-attr="inbox-space-context-scratchpads-section"
        >
            <Collapsible open={open} onOpenChange={onOpenChange}>
                <CollapsibleTrigger data-attr="inbox-space-context-scratchpads-toggle">
                    <span>Scout scratchpads</span>
                    {hasMemoryEntries && (
                        <Badge className="tabular-nums" data-attr="inbox-space-context-scratchpads-count">
                            {countBadge}
                        </Badge>
                    )}
                </CollapsibleTrigger>
                <CollapsibleContent className="flex flex-col gap-2 pt-2">
                    {entries.length > 0 && (
                        <Text size="xs" variant="muted" render={<p className="m-0" />}>
                            Read-only working notes written during scout runs in this space.
                        </Text>
                    )}
                    {entries.length === 0 ? (
                        <SpaceContextMemoryEmpty
                            className="py-6"
                            emptyDataAttr="inbox-space-context-scratchpads-empty"
                            title={emptyTitle}
                            description={emptyDescription}
                            hasMore={hasMore}
                            loadingMore={loadingMore}
                            loadMoreError={loadMoreError}
                            loadMoreDataAttr="inbox-space-context-scratchpads-load-more"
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
                            listDataAttr="inbox-space-context-scratchpads-list"
                            loadMoreDataAttr="inbox-space-context-scratchpads-load-more"
                        />
                    )}
                </CollapsibleContent>
            </Collapsible>
        </section>
    )
}
