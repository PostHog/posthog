import { useValues } from 'kea'
import React from 'react'

import { IconLlmAnalytics, IconWarning } from '@posthog/icons'

import ViewRecordingButton, { RecordingPlayerType } from 'lib/components/ViewRecordingButton/ViewRecordingButton'
import { IconLink } from 'lib/lemon-ui/icons'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { More } from 'lib/lemon-ui/LemonButton/More'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { getCurrentTeamId } from 'lib/utils/getAppContext'
import { insightUrlForEvent } from 'scenes/insights/utils'
import { ArchiveSurveyButton } from 'scenes/surveys/components/ArchiveSurveyButton'
import { isSurveyResponseEvent } from 'scenes/surveys/utils'
import { teamLogic } from 'scenes/teamLogic'

import { EventType } from '~/types'

import {
    copyEventLink,
    createActionDisabledReason,
    createActionFromEvent,
    errorTrackingIssueUrlForEvent,
    llmTraceUrlForEvent,
} from './eventRowActionTargets'
import { QuillEventRowActions } from './QuillEventRowActions'

export function EventRowActions({
    event,
    hideRecordingButton,
}: {
    event: EventType
    hideRecordingButton?: boolean
}): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        // The insight link and the survey row come from feature code, which only this file may import.
        return (
            <QuillEventRowActions
                event={event}
                hideRecordingButton={hideRecordingButton}
                insightUrl={insightUrlForEvent(event)}
                surveyArchiveItem={
                    isSurveyResponseEvent(event.event, event.properties) &&
                    event.uuid &&
                    event.properties.$survey_id ? (
                        <ArchiveSurveyButton surveyId={event.properties.$survey_id} responseUuid={event.uuid} />
                    ) : null
                }
            />
        )
    }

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

function EventRowActionsDropdown({ event }: { event: EventType }): JSX.Element {
    const insightUrl = insightUrlForEvent(event)
    const issueUrl = errorTrackingIssueUrlForEvent(event)
    const traceUrl = llmTraceUrlForEvent(event)
    const { currentTeam } = useValues(teamLogic)

    return (
        <>
            {getCurrentTeamId() && (
                <LemonButton
                    onClick={() => createActionFromEvent(event)}
                    disabledReason={createActionDisabledReason(event, currentTeam?.flag_evaluations_mode)}
                    fullWidth
                    data-attr="events-table-create-action"
                >
                    Create action from event
                </LemonButton>
            )}
            {isSurveyResponseEvent(event.event, event.properties) && event.uuid && event.properties.$survey_id ? (
                <ArchiveSurveyButton surveyId={event.properties.$survey_id} responseUuid={event.uuid} />
            ) : null}
            {event.uuid && event.timestamp && <EventCopyLinkButton event={event} />}
            {issueUrl ? (
                <LemonButton fullWidth sideIcon={<IconWarning />} data-attr="events-table-issue-link" to={issueUrl}>
                    Visit issue
                </LemonButton>
            ) : null}
            {traceUrl ? (
                <LemonButton
                    fullWidth
                    sideIcon={<IconLlmAnalytics />}
                    data-attr="events-table-trace-link"
                    to={traceUrl}
                >
                    View LLM trace
                </LemonButton>
            ) : null}
            {insightUrl && (
                <LemonButton to={insightUrl} fullWidth data-attr="events-table-usage" targetBlank>
                    Try out in Insights
                </LemonButton>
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
