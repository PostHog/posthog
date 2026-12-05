import { Button } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { InboxTabKey } from '../inbox/types'
import { SPACES_LABEL } from './selfDrivingSpaces'
import { SpacesHeaderActions } from './SpacesHeaderActions'
import { inboxSpacesUrl } from './spaceUrls'

export interface SpacesInboxHeaderControlsProps {
    spacesEnabled: boolean
    activeTab: InboxTabKey
    scoutsInAutomate: boolean
    homePaneHidesTabs: boolean
}

export function SpacesInboxHeaderControls({
    spacesEnabled,
    activeTab,
    scoutsInAutomate,
    homePaneHidesTabs,
}: SpacesInboxHeaderControlsProps): JSX.Element | null {
    if (!spacesEnabled) {
        return null
    }
    if (activeTab === 'spaces') {
        return <SpacesHeaderActions />
    }
    if (!scoutsInAutomate && !homePaneHidesTabs) {
        return null
    }
    return (
        <Button
            variant="outline"
            nativeButton={false}
            render={<LinkPrimitive to={inboxSpacesUrl()} />}
            data-attr="inbox-header-spaces-link"
        >
            {SPACES_LABEL}
        </Button>
    )
}
