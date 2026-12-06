import { useActions, useValues } from 'kea'

import { Button, Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyTitle, Skeleton } from '@posthog/quill'

import { useSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import { spaceLogic } from '../spaceLogic'
import type { SpaceId } from '../spaceTypes'
import { GoalEditorDialog } from './GoalEditorDialog'
import { isForbiddenLoadError } from './overviewHelpers'
import { RemoveGoalDialog } from './RemoveGoalDialog'
import { SpaceOverviewGoalsSection } from './SpaceOverviewGoalsSection'
import { spaceOverviewLogic } from './spaceOverviewLogic'
import { SpaceOverviewNeedsYouSection } from './SpaceOverviewNeedsYouSection'
import { SpaceOverviewRecentReportsSection } from './SpaceOverviewRecentReportsSection'

export interface SpaceOverviewTabProps {
    spaceId: SpaceId
}

function overviewUnavailableCopy(spaceForbidden: boolean): { title: string; description: string } {
    if (spaceForbidden) {
        return {
            title: 'You don’t have access to this space',
            description: 'Ask a project admin if you should be able to view it.',
        }
    }
    return {
        title: 'Overview didn’t load',
        description: 'Check your connection and try again.',
    }
}

export function SpaceOverviewTab({ spaceId }: SpaceOverviewTabProps): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    const currentSpaceLogic = spaceLogic({ spaceId })
    const overviewLogic = spaceOverviewLogic({ spaceId })

    const { space, spaceLoading, spaceResolving, spaceUnavailable } = useValues(currentSpaceLogic)
    const { loadSpace } = useActions(currentSpaceLogic)
    const { spaceLoadError } = useValues(overviewLogic)

    if (!spacesEnabled) {
        return null
    }

    if (spaceUnavailable && !space) {
        const spaceForbidden = isForbiddenLoadError(spaceLoadError)
        const copy = overviewUnavailableCopy(spaceForbidden)
        return (
            <Empty className="py-10" data-attr="inbox-space-overview-error">
                <EmptyHeader>
                    <EmptyTitle>{copy.title}</EmptyTitle>
                    <EmptyDescription>{copy.description}</EmptyDescription>
                </EmptyHeader>
                {!spaceForbidden && (
                    <EmptyContent>
                        <Button
                            variant="outline"
                            loading={spaceLoading}
                            onClick={() => loadSpace()}
                            data-attr="inbox-space-overview-retry"
                        >
                            Try again
                        </Button>
                    </EmptyContent>
                )}
            </Empty>
        )
    }

    if (spaceResolving || (spaceLoading && !space)) {
        return (
            <div
                className="flex flex-col gap-6"
                aria-busy="true"
                aria-label="Loading space overview"
                data-attr="inbox-space-overview-loading"
            >
                <div className="flex flex-col gap-2">
                    <Skeleton className="h-5 w-24 rounded-md" />
                    <Skeleton className="h-24 w-full rounded-md" />
                </div>
                <div className="flex flex-col gap-2">
                    <Skeleton className="h-5 w-28 rounded-md" />
                    <Skeleton className="h-14 w-full rounded-md" />
                    <Skeleton className="h-14 w-full rounded-md" />
                </div>
                <div className="flex flex-col gap-2">
                    <Skeleton className="h-5 w-32 rounded-md" />
                    <Skeleton className="h-14 w-full rounded-md" />
                </div>
            </div>
        )
    }

    if (!space) {
        return null
    }

    return (
        <div
            className="@container/space-overview flex flex-col gap-6"
            data-attr="inbox-space-overview"
            data-space-id={spaceId}
        >
            <SpaceOverviewGoalsSection spaceId={spaceId} spaceLoading={spaceLoading} />
            <SpaceOverviewNeedsYouSection spaceId={spaceId} />
            <SpaceOverviewRecentReportsSection spaceId={spaceId} />
            <GoalEditorDialog spaceId={spaceId} />
            <RemoveGoalDialog spaceId={spaceId} />
        </div>
    )
}
