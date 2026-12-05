import { useActions, useValues } from 'kea'

import {
    Badge,
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Collapsible,
    CollapsibleContent,
    CollapsibleTrigger,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    Heading,
    Skeleton,
    Text,
} from '@posthog/quill'

import { useSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import type { SpaceId } from '../spaceTypes'
import { SpaceContextDocument } from './SpaceContextDocument'
import { spaceContextLogic } from './spaceContextLogic'
import { SpaceMemoryEntryList } from './SpaceMemoryEntryList'

export interface SpaceContextTabProps {
    spaceId: SpaceId
}

function formatEntryCountBadge(count: number, hasMore: boolean): string {
    return hasMore ? `${count}+` : String(count)
}

export function SpaceContextTab({ spaceId }: SpaceContextTabProps): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    const logic = spaceContextLogic({ spaceId })
    const {
        context,
        contextLoading,
        contextResolving,
        contextErrorKind,
        contextErrorMessage,
        memoryEntries,
        memoryStateLoading,
        memoryResolving,
        memoryError,
        memoryTotalCount,
        hasMoreMemory,
        memoryLoadingMore,
        memoryLoadMoreError,
        memoryLoadMoreErrorSource,
        learnedEntries,
        scratchpadEntries,
        scratchpadsOpen,
    } = useValues(logic)
    const { loadContext, loadMemory, loadMoreMemory, setScratchpadsOpen } = useActions(logic)

    if (!spacesEnabled) {
        return null
    }

    const memoryShowLoading = memoryResolving || (memoryStateLoading && memoryEntries === null)
    const memoryInitialError = memoryError !== null && memoryEntries === null
    const memoryRefreshError = memoryError !== null && memoryEntries !== null
    const loadedMemoryCount = memoryEntries?.length ?? 0
    const learnedLoadMoreError = memoryLoadMoreErrorSource === 'learned' ? memoryLoadMoreError : null
    const scratchpadsLoadMoreError = memoryLoadMoreErrorSource === 'scratchpads' ? memoryLoadMoreError : null

    return (
        <div
            className="@container/space-context flex flex-col gap-6"
            data-quill
            data-attr="inbox-space-context-tab"
            data-space-id={spaceId}
        >
            <SpaceContextDocument
                spaceId={spaceId}
                context={context}
                loading={contextLoading}
                resolving={contextResolving}
                errorKind={contextErrorKind}
                errorMessage={contextErrorMessage}
                onRetry={() => loadContext()}
            />

            <section
                className="flex flex-col gap-2"
                aria-label="Learned by scouts"
                data-attr="inbox-space-context-learned-section"
            >
                <div className="flex flex-wrap items-center gap-2">
                    <Heading size="base" render={<h2 className="m-0" />}>
                        Learned by scouts
                    </Heading>
                    {memoryEntries !== null && (
                        <Badge className="tabular-nums" data-attr="inbox-space-context-learned-count">
                            {formatEntryCountBadge(learnedEntries.length, hasMoreMemory)}
                        </Badge>
                    )}
                </div>

                {memoryRefreshError && (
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
                                onClick={() => loadMemory()}
                                data-attr="inbox-space-context-memory-retry"
                            >
                                Try again
                            </Button>
                        </CalloutActions>
                    </Callout>
                )}

                {memoryShowLoading ? (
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
                ) : memoryInitialError ? (
                    <Empty className="py-8" data-attr="inbox-space-context-memory-error">
                        <EmptyHeader>
                            <EmptyTitle>Scout memory didn’t load</EmptyTitle>
                            <EmptyDescription>{memoryError}</EmptyDescription>
                        </EmptyHeader>
                        <EmptyContent>
                            <Button
                                variant="outline"
                                loading={memoryStateLoading}
                                onClick={() => loadMemory()}
                                data-attr="inbox-space-context-memory-retry"
                            >
                                Try again
                            </Button>
                        </EmptyContent>
                    </Empty>
                ) : learnedEntries.length === 0 ? (
                    <div className="flex flex-col gap-3">
                        <Empty className="py-8" data-attr="inbox-space-context-learned-empty">
                            <EmptyHeader>
                                <EmptyTitle>
                                    {hasMoreMemory ? 'No learned entries on this page' : 'Nothing learned yet'}
                                </EmptyTitle>
                                <EmptyDescription>
                                    {hasMoreMemory
                                        ? `None of the first ${loadedMemoryCount} memory entries are learned notes. Load more to check older entries.`
                                        : 'When scouts in this space save what they learn, read-only entries appear here.'}
                                </EmptyDescription>
                            </EmptyHeader>
                            {hasMoreMemory && (
                                <EmptyContent>
                                    <Button
                                        variant="outline"
                                        loading={memoryLoadingMore}
                                        onClick={() => loadMoreMemory('learned')}
                                        data-attr="inbox-space-context-learned-load-more"
                                    >
                                        Load more
                                    </Button>
                                </EmptyContent>
                            )}
                        </Empty>
                        {learnedLoadMoreError && (
                            <Callout
                                tone="destructive"
                                role="alert"
                                data-attr="inbox-space-context-memory-load-more-error"
                            >
                                <CalloutIcon />
                                <CalloutContent>
                                    <CalloutDescription>{learnedLoadMoreError}</CalloutDescription>
                                </CalloutContent>
                                <CalloutActions>
                                    <Button
                                        variant="outline"
                                        loading={memoryLoadingMore}
                                        onClick={() => loadMoreMemory('learned')}
                                    >
                                        Try again
                                    </Button>
                                </CalloutActions>
                            </Callout>
                        )}
                    </div>
                ) : (
                    <SpaceMemoryEntryList
                        entries={learnedEntries}
                        hasMore={hasMoreMemory}
                        loadedTotalCount={loadedMemoryCount}
                        totalCount={memoryTotalCount}
                        loadingMore={memoryLoadingMore}
                        loadMoreError={learnedLoadMoreError}
                        onLoadMore={() => loadMoreMemory('learned')}
                        listDataAttr="inbox-space-context-learned-list"
                        loadMoreDataAttr="inbox-space-context-learned-load-more"
                    />
                )}
            </section>

            {!memoryShowLoading && !memoryInitialError && (
                <section
                    className="flex flex-col gap-2"
                    aria-label="Scout scratchpads"
                    data-attr="inbox-space-context-scratchpads-section"
                >
                    <Collapsible open={scratchpadsOpen} onOpenChange={setScratchpadsOpen}>
                        <CollapsibleTrigger data-attr="inbox-space-context-scratchpads-toggle">
                            <span>Scout scratchpads</span>
                            {memoryEntries !== null && (
                                <Badge className="tabular-nums" data-attr="inbox-space-context-scratchpads-count">
                                    {formatEntryCountBadge(scratchpadEntries.length, hasMoreMemory)}
                                </Badge>
                            )}
                        </CollapsibleTrigger>
                        <CollapsibleContent className="flex flex-col gap-2 pt-2">
                            {scratchpadEntries.length > 0 && (
                                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                                    Read-only working notes written during scout runs in this space.
                                </Text>
                            )}
                            {scratchpadEntries.length === 0 ? (
                                <div className="flex flex-col gap-3">
                                    <Empty className="py-6" data-attr="inbox-space-context-scratchpads-empty">
                                        <EmptyHeader>
                                            <EmptyTitle>
                                                {hasMoreMemory
                                                    ? 'No scratchpad entries on this page'
                                                    : 'No scout scratchpads yet'}
                                            </EmptyTitle>
                                            <EmptyDescription>
                                                {hasMoreMemory
                                                    ? `None of the first ${loadedMemoryCount} memory entries are scratchpad notes. Load more to check older entries.`
                                                    : 'Working notes written by scouts in this space appear here.'}
                                            </EmptyDescription>
                                        </EmptyHeader>
                                        {hasMoreMemory && (
                                            <EmptyContent>
                                                <Button
                                                    variant="outline"
                                                    loading={memoryLoadingMore}
                                                    onClick={() => loadMoreMemory('scratchpads')}
                                                    data-attr="inbox-space-context-scratchpads-load-more"
                                                >
                                                    Load more
                                                </Button>
                                            </EmptyContent>
                                        )}
                                    </Empty>
                                    {scratchpadsLoadMoreError && (
                                        <Callout
                                            tone="destructive"
                                            role="alert"
                                            data-attr="inbox-space-context-memory-load-more-error"
                                        >
                                            <CalloutIcon />
                                            <CalloutContent>
                                                <CalloutDescription>{scratchpadsLoadMoreError}</CalloutDescription>
                                            </CalloutContent>
                                            <CalloutActions>
                                                <Button
                                                    variant="outline"
                                                    loading={memoryLoadingMore}
                                                    onClick={() => loadMoreMemory('scratchpads')}
                                                >
                                                    Try again
                                                </Button>
                                            </CalloutActions>
                                        </Callout>
                                    )}
                                </div>
                            ) : (
                                <SpaceMemoryEntryList
                                    entries={scratchpadEntries}
                                    hasMore={hasMoreMemory}
                                    loadedTotalCount={loadedMemoryCount}
                                    totalCount={memoryTotalCount}
                                    loadingMore={memoryLoadingMore}
                                    loadMoreError={scratchpadsLoadMoreError}
                                    onLoadMore={() => loadMoreMemory('scratchpads')}
                                    listDataAttr="inbox-space-context-scratchpads-list"
                                    loadMoreDataAttr="inbox-space-context-scratchpads-load-more"
                                />
                            )}
                        </CollapsibleContent>
                    </Collapsible>
                </section>
            )}
        </div>
    )
}
