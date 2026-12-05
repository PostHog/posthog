import { Empty, EmptyDescription, EmptyHeader, EmptyTitle } from '@posthog/quill'

import type { SpaceId } from '../spaceTypes'

export interface SpaceScoutsTabProps {
    spaceId: SpaceId
}

export function SpaceScoutsTab({ spaceId }: SpaceScoutsTabProps): JSX.Element {
    return (
        <Empty className="py-10" data-attr="inbox-space-scouts-placeholder" data-space-id={spaceId}>
            <EmptyHeader>
                <EmptyTitle>Scouts</EmptyTitle>
                <EmptyDescription>Scouts running in this space will appear here.</EmptyDescription>
            </EmptyHeader>
        </Empty>
    )
}
