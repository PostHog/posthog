import { hiddenEventNames } from 'lib/components/TaxonomicFilter/utils/hiddenEvents'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { saveActionFromEvent } from '~/models/saveAsActionDialog'
import { EventType, TeamType } from '~/types'

/** Why an action cannot be created from this event, if it cannot. */
export function createActionDisabledReason(
    event: EventType,
    flagEvaluationsMode: TeamType['flag_evaluations_mode'] | undefined
): string | undefined {
    return hiddenEventNames(flagEvaluationsMode).includes(event.event)
        ? 'PostHog still collects this event, but its data is moving, so a new action on it would stop working.'
        : undefined
}

export function createActionFromEvent(event: EventType): void {
    saveActionFromEvent(event, teamLogic.findMounted()?.values.currentTeam?.data_attributes || [])
}

export function copyEventLink(event: Pick<EventType, 'uuid' | 'timestamp' | 'event'>): void {
    void copyToClipboard(
        urls.absolute(urls.currentProject(urls.event(String(event.uuid), event.timestamp, event.event))),
        'link to event'
    )
}

/** The error tracking issue of an exception event. */
export function errorTrackingIssueUrlForEvent(event: EventType): string | null {
    if (event.event !== '$exception' || !('$exception_issue_id' in event.properties)) {
        return null
    }
    return urls.errorTrackingIssue(event.properties.$exception_issue_id, {
        fingerprint: event.properties.$exception_fingerprint,
        timestamp: event.timestamp,
    })
}

/** The LLM trace an AI event belongs to. */
export function llmTraceUrlForEvent(event: EventType): string | null {
    if (!('$ai_trace_id' in event.properties)) {
        return null
    }
    return urls.aiObservabilityTrace(
        event.properties.$ai_trace_id,
        event.event === '$ai_trace' ? { event: event.id, exception_ts: event.timestamp } : { event: event.id }
    )
}
