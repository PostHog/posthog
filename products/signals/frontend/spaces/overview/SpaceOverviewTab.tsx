import { Empty, EmptyDescription, EmptyHeader, EmptyTitle } from '@posthog/quill'

import type { SpaceId } from '../spaceTypes'

export interface SpaceOverviewTabProps {
    spaceId: SpaceId
}

export function SpaceOverviewTab({ spaceId }: SpaceOverviewTabProps): JSX.Element {
    return (
        <Empty className="py-10" data-attr="inbox-space-overview-placeholder" data-space-id={spaceId}>
            <EmptyHeader>
                <EmptyTitle>Overview</EmptyTitle>
                <EmptyDescription>
                    Goals, items needing your input, and recent reports will appear here.
                </EmptyDescription>
            </EmptyHeader>
        </Empty>
    )
}
