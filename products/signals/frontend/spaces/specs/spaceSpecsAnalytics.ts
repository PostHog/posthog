import posthog from 'posthog-js'

import type { SignalSpaceSpecStateEnumApi } from 'products/signals/frontend/generated/api.schemas'

import { INBOX_CLIENT } from '../../inbox/inboxAnalytics'
import type { SpaceId } from '../spaceTypes'
import type { SpaceSpecViewFilter } from './specUtils'

// pinned: analytics event names for Self-driving space specs
export const SPACE_SPECS_EVENTS = {
    LIST_VIEWED: 'Inbox space specs viewed',
    FILTER_CHANGED: 'Inbox space specs filter changed',
    SPEC_OPENED: 'Inbox space spec opened',
    CREATE_OPENED: 'Inbox space spec create opened',
    CREATED: 'Inbox space spec created',
    STATE_CHANGED: 'Inbox space spec state changed',
    PROMPT_COPIED: 'Inbox space spec prompt copied',
    NOTEBOOK_OPENED: 'Inbox space spec notebook opened',
} as const

export function captureSpaceSpecsViewed(spaceId: SpaceId, specCount: number): void {
    posthog.capture(SPACE_SPECS_EVENTS.LIST_VIEWED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        spec_count: specCount,
    })
}

export function captureSpaceSpecsFilterChanged(
    spaceId: SpaceId,
    filter: SpaceSpecViewFilter,
    showDismissed: boolean
): void {
    posthog.capture(SPACE_SPECS_EVENTS.FILTER_CHANGED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        filter,
        show_dismissed: showDismissed,
    })
}

export function captureSpaceSpecOpened(
    spaceId: SpaceId,
    specId: string,
    state: SignalSpaceSpecStateEnumApi | null,
    source: 'row' | 'url' | 'nav' | 'created'
): void {
    posthog.capture(SPACE_SPECS_EVENTS.SPEC_OPENED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        spec_id: specId,
        state,
        source,
    })
}

export function captureSpaceSpecCreateOpened(spaceId: SpaceId, source: 'toolbar' | 'empty_state'): void {
    posthog.capture(SPACE_SPECS_EVENTS.CREATE_OPENED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        source,
    })
}

export function captureSpaceSpecCreated(spaceId: SpaceId, specId: string, hasBody: boolean): void {
    posthog.capture(SPACE_SPECS_EVENTS.CREATED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        spec_id: specId,
        has_body: hasBody,
    })
}

export function captureSpaceSpecStateChanged(
    spaceId: SpaceId,
    specId: string,
    fromState: SignalSpaceSpecStateEnumApi | null,
    toState: SignalSpaceSpecStateEnumApi,
    source: 'row' | 'drawer'
): void {
    posthog.capture(SPACE_SPECS_EVENTS.STATE_CHANGED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        spec_id: specId,
        from_state: fromState,
        to_state: toState,
        source,
    })
}

export function captureSpaceSpecPromptCopied(spaceId: SpaceId, specId: string, source: 'row' | 'drawer'): void {
    posthog.capture(SPACE_SPECS_EVENTS.PROMPT_COPIED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        spec_id: specId,
        source,
    })
}

export function captureSpaceSpecNotebookOpened(spaceId: SpaceId, specId: string): void {
    posthog.capture(SPACE_SPECS_EVENTS.NOTEBOOK_OPENED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        spec_id: specId,
    })
}
