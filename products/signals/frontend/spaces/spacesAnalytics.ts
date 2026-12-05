import posthog from 'posthog-js'

import { INBOX_CLIENT } from '../inbox/inboxAnalytics'
import type { SpaceId, SpaceSection } from './spaceTypes'

// pinned: analytics event names for Self-driving spaces
export const SPACES_EVENTS = {
    LIST_VIEWED: 'Inbox spaces list viewed',
    SPACE_VIEWED: 'Inbox space viewed',
    TAB_CHANGED: 'Inbox space tab changed',
    CREATE_OPENED: 'Inbox space create opened',
    CREATED: 'Inbox space created',
    RENAMED: 'Inbox space renamed',
    SETUP_STARTED: 'Inbox space setup started',
    SETUP_COMPLETED: 'Inbox space setup completed',
    SETUP_FAILED: 'Inbox space setup failed',
    LIBRARY_OPENED: 'Inbox space collection opened in library',
} as const

export function captureSpacesListViewed(spaceCount: number): void {
    posthog.capture(SPACES_EVENTS.LIST_VIEWED, {
        inbox_client: INBOX_CLIENT,
        space_count: spaceCount,
    })
}

export function captureSpaceViewed(spaceId: SpaceId, section: SpaceSection): void {
    posthog.capture(SPACES_EVENTS.SPACE_VIEWED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        section,
    })
}

export function captureSpaceTabChanged(spaceId: SpaceId, fromSection: SpaceSection, toSection: SpaceSection): void {
    posthog.capture(SPACES_EVENTS.TAB_CHANGED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        from_section: fromSection,
        to_section: toSection,
    })
}

export function captureSpaceCreateOpened(source: 'header' | 'empty_state'): void {
    posthog.capture(SPACES_EVENTS.CREATE_OPENED, {
        inbox_client: INBOX_CLIENT,
        source,
    })
}

export function captureSpaceCreated(spaceId: SpaceId, mode: 'new' | 'existing', hasDescription: boolean): void {
    posthog.capture(SPACES_EVENTS.CREATED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        mode,
        has_description: hasDescription,
    })
}

export function captureSpaceRenamed(spaceId: SpaceId): void {
    posthog.capture(SPACES_EVENTS.RENAMED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
    })
}

export function captureSpaceSetupStarted(): void {
    posthog.capture(SPACES_EVENTS.SETUP_STARTED, {
        inbox_client: INBOX_CLIENT,
    })
}

export function captureSpaceSetupCompleted(spaceId: SpaceId | null): void {
    posthog.capture(SPACES_EVENTS.SETUP_COMPLETED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
    })
}

export function captureSpaceSetupFailed(code: string | null): void {
    posthog.capture(SPACES_EVENTS.SETUP_FAILED, {
        inbox_client: INBOX_CLIENT,
        error_code: code,
    })
}

export function captureSpaceLibraryOpened(spaceId: SpaceId): void {
    posthog.capture(SPACES_EVENTS.LIBRARY_OPENED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
    })
}
