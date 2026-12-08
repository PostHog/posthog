import { useValues } from 'kea'
import React from 'react'

import { IconLlmAnalytics, IconWarning } from '@posthog/icons'

import { hiddenEventNames } from 'lib/components/TaxonomicFilter/utils/hiddenEvents'
import ViewRecordingButton, { RecordingPlayerType } from 'lib/components/ViewRecordingButton/ViewRecordingButton'
import { IconLink } from 'lib/lemon-ui/icons'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { More } from 'lib/lemon-ui/LemonButton/More'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { getCurrentTeamId } from 'lib/utils/getAppContext'
import { insightUrlForEvent } from 'scenes/insights/utils'
import { ArchiveSurveyButton } from 'scenes/surveys/components/ArchiveSurveyButton'
import { isSurveyResponseEvent } from 'scenes/surveys/utils'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { saveActionFromEvent } from '~/models/saveAsActionDialog'
import { EventType } from '~/types'

export type EventRowActionKey = 'create-action' | 'copy-link' | 'visit-issue' | 'view-llm-trace' | 'try-in-insights'

export type EventRowAction =
    | {
          type: 'button'
          key: EventRowActionKey
          label: string
          dataAttr: string
          onClick?: () => void
          to?: string
          targetBlank?: boolean
          disabledReason?: string
      }
    // Its label depends on the survey's archived responses, so each view renders it with its own component.
    | { type: 'archive-survey-response'; key: 'archive-survey-response'; surveyId: string; responseUuid: string }

/** The actions of an event row, in menu order. The Lemon and quill events tables both render this list. */
export function useEventRowActions(event: EventType): EventRowAction[] {
    const { currentTeam } = useValues(teamLogic)
    return [
        createActionAction(event, currentTeam?.flag_evaluations_mode),
        archiveSurveyResponseAction(event),
        copyLinkAction(event),
        visitIssueAction(event),
        llmTraceAction(event),
        tryInInsightsAction(event),
    ].filter((action): action is EventRowAction => action !== null)
}

function createActionAction(
    event: EventType,
    flagEvaluationsMode: Parameters<typeof hiddenEventNames>[0]
): EventRowAction | null {
    if (!getCurrentTeamId()) {
        return null
    }
    return {
        type: 'button',
        key: 'create-action',
        label: 'Create action from event',
        dataAttr: 'events-table-create-action',
        onClick: () => saveActionFromEvent(event, teamLogic.findMounted()?.values.currentTeam?.data_attributes || []),
        disabledReason: hiddenEventNames(flagEvaluationsMode).includes(event.event)
            ? 'PostHog still collects this event, but its data is moving, so a new action on it would stop working.'
            : undefined,
    }
}

function archiveSurveyResponseAction(event: EventType): EventRowAction | null {
    if (!isSurveyResponseEvent(event.event, event.properties) || !event.uuid || !event.properties.$survey_id) {
        return null
    }
    return {
        type: 'archive-survey-response',
        key: 'archive-survey-response',
        surveyId: event.properties.$survey_id,
        responseUuid: event.uuid,
    }
}

function copyLinkAction(event: EventType): EventRowAction | null {
    if (!event.uuid || !event.timestamp) {
        return null
    }
    return {
        type: 'button',
        key: 'copy-link',
        label: 'Copy link to event',
        dataAttr: 'events-table-event-link',
        onClick: () => copyEventLink(event),
    }
}

function visitIssueAction(event: EventType): EventRowAction | null {
    if (event.event !== '$exception' || !('$exception_issue_id' in event.properties)) {
        return null
    }
    return {
        type: 'button',
        key: 'visit-issue',
        label: 'Visit issue',
        dataAttr: 'events-table-issue-link',
        to: urls.errorTrackingIssue(event.properties.$exception_issue_id, {
            fingerprint: event.properties.$exception_fingerprint,
            timestamp: event.timestamp,
        }),
    }
}

function llmTraceAction(event: EventType): EventRowAction | null {
    if (!('$ai_trace_id' in event.properties)) {
        return null
    }
    return {
        type: 'button',
        key: 'view-llm-trace',
        label: 'View LLM trace',
        dataAttr: 'events-table-trace-link',
        to: urls.aiObservabilityTrace(
            event.properties.$ai_trace_id,
            event.event === '$ai_trace' ? { event: event.id, exception_ts: event.timestamp } : { event: event.id }
        ),
    }
}

function tryInInsightsAction(event: EventType): EventRowAction | null {
    const insightUrl = insightUrlForEvent(event)
    if (!insightUrl) {
        return null
    }
    return {
        type: 'button',
        key: 'try-in-insights',
        label: 'Try out in Insights',
        dataAttr: 'events-table-usage',
        to: insightUrl,
        targetBlank: true,
    }
}

function copyEventLink(event: Pick<EventType, 'uuid' | 'timestamp' | 'event'>): void {
    void copyToClipboard(
        urls.absolute(urls.currentProject(urls.event(String(event.uuid), event.timestamp, event.event))),
        'link to event'
    )
}

export function EventRowActions({
    event,
    hideRecordingButton,
}: {
    event: EventType
    hideRecordingButton?: boolean
}): JSX.Element {
    return (
        <div className="flex items-center justify-end gap-1">
            {!hideRecordingButton && (
                <ViewRecordingButton
                    iconOnly
                    sessionId={event.properties.$session_id}
                    recordingStatus={event.properties.$recording_status}
                    timestamp={event.timestamp}
                    hasRecording={event.properties.$has_recording as boolean | undefined}
                    openPlayerIn={RecordingPlayerType.NewTab}
                    size="xsmall"
                    type="secondary"
                    data-attr="events-table-inline-recording-button"
                />
            )}
            <More overlay={<EventRowActionsDropdown event={event} />} />
        </div>
    )
}

const LEMON_SIDE_ICONS: Partial<Record<EventRowActionKey, JSX.Element>> = {
    'copy-link': <IconLink />,
    'visit-issue': <IconWarning />,
    'view-llm-trace': <IconLlmAnalytics />,
}

function EventRowActionsDropdown({ event }: { event: EventType }): JSX.Element {
    const actions = useEventRowActions(event)

    return (
        <>
            {actions.map((action) =>
                action.type === 'archive-survey-response' ? (
                    <ArchiveSurveyButton
                        key={action.key}
                        surveyId={action.surveyId}
                        responseUuid={action.responseUuid}
                    />
                ) : (
                    <LemonButton
                        key={action.key}
                        onClick={action.onClick}
                        to={action.to}
                        targetBlank={action.targetBlank}
                        disabledReason={action.disabledReason}
                        sideIcon={LEMON_SIDE_ICONS[action.key]}
                        fullWidth
                        data-attr={action.dataAttr}
                    >
                        {action.label}
                    </LemonButton>
                )
            )}
        </>
    )
}

export const EventCopyLinkButton = React.forwardRef<
    HTMLButtonElement,
    { event: Pick<EventType, 'uuid' | 'timestamp' | 'event'> }
>(function EventCopyLinkButton({ event }, ref) {
    return (
        <LemonButton
            ref={ref}
            fullWidth
            sideIcon={<IconLink />}
            data-attr="events-table-event-link"
            onClick={() => copyEventLink(event)}
        >
            Copy link to event
        </LemonButton>
    )
})
