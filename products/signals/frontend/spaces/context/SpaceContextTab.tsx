import { useActions, useValues } from 'kea'

import { useSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import type { SpaceId } from '../spaceTypes'
import { SpaceContextDocument } from './SpaceContextDocument'
import { SpaceContextLearnedSection } from './SpaceContextLearnedSection'
import { spaceContextLogic } from './spaceContextLogic'
import { SpaceContextScratchpadsSection } from './SpaceContextScratchpadsSection'
import { deriveSpaceContextMemoryFlags } from './spaceContextUtils'

export interface SpaceContextTabProps {
    spaceId: SpaceId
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

    const {
        showLoading: memoryShowLoading,
        initialError: memoryInitialError,
        refreshError: memoryRefreshError,
        loadedCount: loadedMemoryCount,
        learnedLoadMoreError,
        scratchpadsLoadMoreError,
    } = deriveSpaceContextMemoryFlags({
        memoryEntries,
        memoryStateLoading,
        memoryResolving,
        memoryError,
        memoryLoadMoreError,
        memoryLoadMoreErrorSource,
    })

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

            <SpaceContextLearnedSection
                entries={learnedEntries}
                hasMemoryEntries={memoryEntries !== null}
                loadedMemoryCount={loadedMemoryCount}
                totalCount={memoryTotalCount}
                hasMore={hasMoreMemory}
                showLoading={memoryShowLoading}
                initialError={memoryInitialError}
                refreshError={memoryRefreshError}
                memoryError={memoryError}
                memoryStateLoading={memoryStateLoading}
                loadingMore={memoryLoadingMore}
                loadMoreError={learnedLoadMoreError}
                onRetryMemory={() => loadMemory()}
                onLoadMore={() => loadMoreMemory('learned')}
            />

            {!memoryShowLoading && !memoryInitialError && (
                <SpaceContextScratchpadsSection
                    entries={scratchpadEntries}
                    hasMemoryEntries={memoryEntries !== null}
                    loadedMemoryCount={loadedMemoryCount}
                    totalCount={memoryTotalCount}
                    hasMore={hasMoreMemory}
                    open={scratchpadsOpen}
                    loadingMore={memoryLoadingMore}
                    loadMoreError={scratchpadsLoadMoreError}
                    onOpenChange={setScratchpadsOpen}
                    onLoadMore={() => loadMoreMemory('scratchpads')}
                />
            )}
        </div>
    )
}
