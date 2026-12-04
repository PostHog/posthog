import { IconEllipsis, IconGraph, IconLlmAnalytics, IconPlus, IconWarning } from '@posthog/icons'
import { Button, DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@posthog/quill'

import { RecordingPlayerType, useRecordingButton } from 'lib/components/ViewRecordingButton/ViewRecordingButton'
import { IconLink, IconPlayCircle } from 'lib/lemon-ui/icons'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { QuillArchiveSurveyMenuItem } from 'scenes/surveys/components/QuillArchiveSurveyMenuItem'

import { EventRowActionKey, useEventRowActions } from '~/queries/nodes/DataTable/EventRowActions'
import { EventType } from '~/types'

const MENU_ICONS: Record<EventRowActionKey, JSX.Element> = {
    'create-action': <IconPlus />,
    'copy-link': <IconLink />,
    'visit-issue': <IconWarning />,
    'view-llm-trace': <IconLlmAnalytics />,
    'try-in-insights': <IconGraph />,
}

export function QuillEventRowActions({
    event,
    hideRecordingButton,
}: {
    event: EventType
    hideRecordingButton?: boolean
}): JSX.Element {
    return (
        <div className="flex items-center justify-end gap-1">
            {!hideRecordingButton && <QuillEventRecordingButton event={event} />}
            <QuillEventRowActionsMenu event={event} />
        </div>
    )
}

function QuillEventRecordingButton({ event }: { event: EventType }): JSX.Element {
    const { onClick, disabledReason, warningReason } = useRecordingButton({
        sessionId: event.properties.$session_id,
        recordingStatus: event.properties.$recording_status,
        timestamp: event.timestamp,
        hasRecording: event.properties.$has_recording as boolean | undefined,
        openPlayerIn: RecordingPlayerType.NewTab,
    })

    return (
        <Button
            size="icon-sm"
            onClick={onClick}
            disabledReason={disabledReason}
            aria-label="View recording"
            tooltip={warningReason ? `View recording. ${warningReason}` : 'View recording'}
            data-attr="events-table-inline-recording-button"
        >
            {warningReason ? <IconWarning /> : <IconPlayCircle />}
        </Button>
    )
}

function QuillEventRowActionsMenu({ event }: { event: EventType }): JSX.Element {
    return (
        <DropdownMenu>
            <DropdownMenuTrigger
                render={
                    <Button size="icon-sm" aria-label="More actions" tooltip="More actions" data-attr="more-button" />
                }
            >
                <IconEllipsis />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
                <QuillEventRowActionsMenuItems event={event} />
            </DropdownMenuContent>
        </DropdownMenu>
    )
}

/** Builds the action list only while the menu is open, not for every row on every render. */
function QuillEventRowActionsMenuItems({ event }: { event: EventType }): JSX.Element {
    const actions = useEventRowActions(event)

    return (
        <>
            {actions.map((action) =>
                action.type === 'archive-survey-response' ? (
                    <QuillArchiveSurveyMenuItem
                        key={action.key}
                        surveyId={action.surveyId}
                        responseUuid={action.responseUuid}
                    />
                ) : (
                    <DropdownMenuItem
                        key={action.key}
                        onClick={action.onClick}
                        {...(action.to ? { render: menuItemLink(action.to, action.targetBlank) } : {})}
                        disabledReason={action.disabledReason}
                        data-attr={action.dataAttr}
                    >
                        {MENU_ICONS[action.key]}
                        {action.label}
                    </DropdownMenuItem>
                )
            )}
        </>
    )
}

/**
 * A real link, so cmd-click, middle-click and "Open in new tab" work as in the Lemon menu.
 * It keeps the row `Button` that `DropdownMenuItem` renders by default, which a bare `render` would replace.
 */
function menuItemLink(to: string, targetBlank: boolean | undefined): JSX.Element {
    return (
        <Button
            size="row"
            left
            nativeButton={false}
            render={<LinkPrimitive to={to} target={targetBlank ? '_blank' : undefined} />}
        />
    )
}
