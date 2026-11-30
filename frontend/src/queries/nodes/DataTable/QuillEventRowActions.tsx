import { useValues } from 'kea'
import { router } from 'kea-router'

import { IconArrowRight, IconEllipsis, IconExternal, IconPlus } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { QuillViewRecordingButton } from 'lib/components/ViewRecordingButton/QuillViewRecordingButton'
import { RecordingPlayerType } from 'lib/components/ViewRecordingButton/ViewRecordingButton'
import { IconLink } from 'lib/lemon-ui/icons'
import { getCurrentTeamId } from 'lib/utils/getAppContext'
import { newInternalTab } from 'lib/utils/newInternalTab'
import { insightUrlForEvent } from 'scenes/insights/utils'
import { QuillArchiveSurveyResponseItem } from 'scenes/surveys/components/QuillArchiveSurveyResponseItem'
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

/** The quill recording button and actions menu at the end of an event row. */
export function QuillEventRowActions({
    event,
    hideRecordingButton,
}: {
    event: EventType
    hideRecordingButton?: boolean
}): JSX.Element {
    const { currentTeam } = useValues(teamLogic)
    const insightUrl = insightUrlForEvent(event)
    const issueUrl = errorTrackingIssueUrlForEvent(event)
    const traceUrl = llmTraceUrlForEvent(event)
    const canArchiveSurveyResponse =
        isSurveyResponseEvent(event.event, event.properties) && !!event.uuid && !!event.properties.$survey_id
    const hasLinks = !!issueUrl || !!traceUrl || !!insightUrl

    return (
        <div className="flex items-center justify-end gap-1">
            {!hideRecordingButton && (
                <QuillViewRecordingButton
                    sessionId={event.properties.$session_id}
                    recordingStatus={event.properties.$recording_status}
                    timestamp={event.timestamp}
                    hasRecording={event.properties.$has_recording as boolean | undefined}
                    openPlayerIn={RecordingPlayerType.NewTab}
                    data-attr="events-table-inline-recording-button"
                />
            )}
            <DropdownMenu>
                <DropdownMenuTrigger
                    render={
                        <Button size="icon-sm" aria-label="More actions" tooltip="More actions" data-attr="more-button">
                            <IconEllipsis />
                        </Button>
                    }
                />
                <DropdownMenuContent align="end">
                    <DropdownMenuGroup>
                        {getCurrentTeamId() ? (
                            <DropdownMenuItem
                                onClick={() => createActionFromEvent(event)}
                                disabledReason={createActionDisabledReason(event, currentTeam?.flag_evaluations_mode)}
                                data-attr="events-table-create-action"
                            >
                                <IconPlus />
                                Create action from event
                            </DropdownMenuItem>
                        ) : null}
                        {canArchiveSurveyResponse ? (
                            <QuillArchiveSurveyResponseItem
                                surveyId={event.properties.$survey_id}
                                responseUuid={event.uuid as string}
                            />
                        ) : null}
                        {event.uuid && event.timestamp ? (
                            <DropdownMenuItem onClick={() => copyEventLink(event)} data-attr="events-table-event-link">
                                <IconLink />
                                Copy link to event
                            </DropdownMenuItem>
                        ) : null}
                    </DropdownMenuGroup>
                    {hasLinks ? <DropdownMenuSeparator /> : null}
                    {hasLinks ? (
                        <DropdownMenuGroup>
                            {issueUrl ? (
                                <DropdownMenuItem
                                    onClick={() => router.actions.push(issueUrl)}
                                    data-attr="events-table-issue-link"
                                >
                                    Visit issue
                                    <IconArrowRight data-icon="inline-end" className="ml-auto" />
                                </DropdownMenuItem>
                            ) : null}
                            {traceUrl ? (
                                <DropdownMenuItem
                                    onClick={() => router.actions.push(traceUrl)}
                                    data-attr="events-table-trace-link"
                                >
                                    View LLM trace
                                    <IconArrowRight data-icon="inline-end" className="ml-auto" />
                                </DropdownMenuItem>
                            ) : null}
                            {insightUrl ? (
                                <DropdownMenuItem
                                    onClick={() => newInternalTab(insightUrl)}
                                    data-attr="events-table-usage"
                                >
                                    Try out in Insights
                                    <IconExternal data-icon="inline-end" className="ml-auto" />
                                </DropdownMenuItem>
                            ) : null}
                        </DropdownMenuGroup>
                    ) : null}
                </DropdownMenuContent>
            </DropdownMenu>
        </div>
    )
}
