import { Empty, EmptyDescription, EmptyHeader, EmptyTitle } from '@posthog/quill'

import type { SpaceId } from '../spaceTypes'

export interface SpaceReportsTabProps {
    spaceId: SpaceId
}

export function SpaceReportsTab({ spaceId }: SpaceReportsTabProps): JSX.Element {
    return (
        <Empty className="py-10" data-attr="inbox-space-reports-placeholder" data-space-id={spaceId}>
            <EmptyHeader>
                <EmptyTitle>Reports</EmptyTitle>
                <EmptyDescription>Reports filed in this space will appear here.</EmptyDescription>
            </EmptyHeader>
        </Empty>
    )
}
