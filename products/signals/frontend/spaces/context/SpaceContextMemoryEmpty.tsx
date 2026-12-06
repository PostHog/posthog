import { Button, Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyTitle } from '@posthog/quill'

import { SpaceMemoryLoadMoreErrorCallout } from './SpaceMemoryLoadMoreErrorCallout'

export interface SpaceContextMemoryEmptyProps {
    className: string
    emptyDataAttr: string
    title: string
    description: string
    hasMore: boolean
    loadingMore: boolean
    loadMoreError: string | null
    loadMoreDataAttr: string
    onLoadMore: () => void
}

export function SpaceContextMemoryEmpty({
    className,
    emptyDataAttr,
    title,
    description,
    hasMore,
    loadingMore,
    loadMoreError,
    loadMoreDataAttr,
    onLoadMore,
}: SpaceContextMemoryEmptyProps): JSX.Element {
    return (
        <div className="flex flex-col gap-3">
            <Empty className={className} data-attr={emptyDataAttr}>
                <EmptyHeader>
                    <EmptyTitle>{title}</EmptyTitle>
                    <EmptyDescription>{description}</EmptyDescription>
                </EmptyHeader>
                {hasMore && (
                    <EmptyContent>
                        <Button
                            variant="outline"
                            loading={loadingMore}
                            onClick={onLoadMore}
                            data-attr={loadMoreDataAttr}
                        >
                            Load more
                        </Button>
                    </EmptyContent>
                )}
            </Empty>
            {loadMoreError && (
                <SpaceMemoryLoadMoreErrorCallout error={loadMoreError} loadingMore={loadingMore} onRetry={onLoadMore} />
            )}
        </div>
    )
}
