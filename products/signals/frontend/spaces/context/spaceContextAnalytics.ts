import posthog from 'posthog-js'

import { INBOX_CLIENT } from '../../inbox/inboxAnalytics'
import type { SpaceId } from '../spaceTypes'

// pinned: analytics event names for Self-driving spaces context tab
export const SPACE_CONTEXT_EVENTS = {
    EDIT_OPENED: 'Inbox space context edit opened',
    SCRATCHPADS_TOGGLED: 'Inbox space context scratchpads toggled',
    MEMORY_MORE_LOADED: 'Inbox space context memory more loaded',
} as const

export function captureSpaceContextEditOpened(spaceId: SpaceId, notebookShortId: string): void {
    posthog.capture(SPACE_CONTEXT_EVENTS.EDIT_OPENED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        notebook_short_id: notebookShortId,
    })
}

export function captureSpaceContextScratchpadsToggled(spaceId: SpaceId, open: boolean): void {
    posthog.capture(SPACE_CONTEXT_EVENTS.SCRATCHPADS_TOGGLED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        open,
    })
}

export function captureSpaceContextMemoryMoreLoaded(spaceId: SpaceId, loadedCount: number, totalCount: number): void {
    posthog.capture(SPACE_CONTEXT_EVENTS.MEMORY_MORE_LOADED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        loaded_count: loadedCount,
        total_count: totalCount,
    })
}
