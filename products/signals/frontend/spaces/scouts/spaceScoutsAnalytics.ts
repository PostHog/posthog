import posthog from 'posthog-js'

import { INBOX_CLIENT } from '../../inbox/inboxAnalytics'
import type { SpaceId } from '../spaceTypes'

// pinned: analytics event names for Self-driving spaces scouts tab
export const SPACE_SCOUTS_EVENTS = {
    ADD_DIALOG_OPENED: 'Inbox space scouts add dialog opened',
    SCOUTS_ADDED: 'Inbox space scouts added',
    SCOUT_DETACHED: 'Inbox space scout detached',
    SOURCES_LINK_CLICKED: 'Inbox space scouts sources link clicked',
} as const

export function captureSpaceScoutsAddDialogOpened(spaceId: SpaceId): void {
    posthog.capture(SPACE_SCOUTS_EVENTS.ADD_DIALOG_OPENED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
    })
}

export function captureSpaceScoutsAdded(spaceId: SpaceId, addedCount: number, movedCount: number): void {
    posthog.capture(SPACE_SCOUTS_EVENTS.SCOUTS_ADDED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        added_count: addedCount,
        moved_count: movedCount,
    })
}

export function captureSpaceScoutDetached(spaceId: SpaceId, skillName: string): void {
    posthog.capture(SPACE_SCOUTS_EVENTS.SCOUT_DETACHED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        skill_name: skillName,
    })
}

export function captureSpaceScoutsSourcesLinkClicked(spaceId: SpaceId): void {
    posthog.capture(SPACE_SCOUTS_EVENTS.SOURCES_LINK_CLICKED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
    })
}
