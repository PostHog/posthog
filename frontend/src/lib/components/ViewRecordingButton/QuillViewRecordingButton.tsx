import { IconWarning } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { Dayjs } from 'lib/dayjs'
import { IconPlayCircle } from 'lib/lemon-ui/icons'

import { RecordingPlayerType, useRecordingButton } from './ViewRecordingButton'

/** The icon-only quill button that opens the recording of an event, for a dense table row. */
export function QuillViewRecordingButton({
    sessionId,
    recordingStatus,
    timestamp,
    hasRecording,
    openPlayerIn = RecordingPlayerType.NewTab,
    'data-attr': dataAttr,
}: {
    sessionId: string | undefined
    recordingStatus?: string
    timestamp?: string | Dayjs
    hasRecording?: boolean
    openPlayerIn?: RecordingPlayerType
    'data-attr'?: string
}): JSX.Element {
    const { onClick, disabledReason, warningReason } = useRecordingButton({
        sessionId,
        recordingStatus,
        timestamp,
        openPlayerIn,
        hasRecording,
    })

    return (
        <Button
            variant="outline"
            size="icon-sm"
            aria-label="View recording"
            tooltip={warningReason ? `View recording. ${warningReason}` : 'View recording'}
            disabledReason={disabledReason ?? undefined}
            onClick={onClick}
            data-attr={dataAttr}
            data-ph-capture-attribute-view-recording-checked-existence={false}
        >
            {warningReason ? <IconWarning /> : <IconPlayCircle />}
        </Button>
    )
}
