import { Empty, EmptyDescription, EmptyHeader, EmptyTitle } from '@posthog/quill'

import type { SpaceId } from '../spaceTypes'

export interface SpaceSpecsTabProps {
    spaceId: SpaceId
}

export function SpaceSpecsTab({ spaceId }: SpaceSpecsTabProps): JSX.Element {
    return (
        <Empty className="py-10" data-attr="inbox-space-specs-placeholder" data-space-id={spaceId}>
            <EmptyHeader>
                <EmptyTitle>Specs</EmptyTitle>
                <EmptyDescription>Specs proposed and tracked for this space will appear here.</EmptyDescription>
            </EmptyHeader>
        </Empty>
    )
}
