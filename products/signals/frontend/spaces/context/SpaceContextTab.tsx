import { Empty, EmptyDescription, EmptyHeader, EmptyTitle } from '@posthog/quill'

import type { SpaceId } from '../spaceTypes'

export interface SpaceContextTabProps {
    spaceId: SpaceId
}

export function SpaceContextTab({ spaceId }: SpaceContextTabProps): JSX.Element {
    return (
        <Empty className="py-10" data-attr="inbox-space-context-placeholder" data-space-id={spaceId}>
            <EmptyHeader>
                <EmptyTitle>Context</EmptyTitle>
                <EmptyDescription>The context document and what scouts learned will appear here.</EmptyDescription>
            </EmptyHeader>
        </Empty>
    )
}
