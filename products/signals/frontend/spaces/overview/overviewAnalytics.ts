import posthog from 'posthog-js'

import { INBOX_CLIENT } from '../../inbox/inboxAnalytics'
import type { SpaceId } from '../spaceTypes'

// pinned: analytics event names for Self-driving space overview
export const SPACE_OVERVIEW_EVENTS = {
    GOAL_CREATED: 'Inbox space goal created',
    GOAL_UPDATED: 'Inbox space goal updated',
    GOAL_REMOVED: 'Inbox space goal removed',
    GOAL_REORDERED: 'Inbox space goal reordered',
    ITEM_OPENED: 'Inbox space overview item opened',
} as const

export type SpaceOverviewOpenedSection =
    | 'goal_insight'
    | 'needs_you_report'
    | 'needs_you_spec'
    | 'recent_report'
    | 'all_reports'
    | 'all_specs'

export function captureSpaceGoalCreated(spaceId: SpaceId, hasInsight: boolean): void {
    posthog.capture(SPACE_OVERVIEW_EVENTS.GOAL_CREATED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        has_insight: hasInsight,
    })
}

export function captureSpaceGoalUpdated(spaceId: SpaceId, hasInsight: boolean, insightChanged: boolean): void {
    posthog.capture(SPACE_OVERVIEW_EVENTS.GOAL_UPDATED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        has_insight: hasInsight,
        insight_changed: insightChanged,
    })
}

export function captureSpaceGoalRemoved(spaceId: SpaceId): void {
    posthog.capture(SPACE_OVERVIEW_EVENTS.GOAL_REMOVED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
    })
}

export function captureSpaceGoalReordered(spaceId: SpaceId, fromPosition: number, toPosition: number): void {
    posthog.capture(SPACE_OVERVIEW_EVENTS.GOAL_REORDERED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        from_position: fromPosition,
        to_position: toPosition,
    })
}

export function captureSpaceOverviewItemOpened(spaceId: SpaceId, section: SpaceOverviewOpenedSection): void {
    posthog.capture(SPACE_OVERVIEW_EVENTS.ITEM_OPENED, {
        inbox_client: INBOX_CLIENT,
        space_id: spaceId,
        section,
    })
}
