import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { IconPlay, IconWarning } from '@posthog/icons'
import { Button, type ButtonProps } from '@posthog/quill'

import { sessionRecordingViewedLogic } from 'lib/components/ViewRecordingButton/sessionRecordingViewedLogic'
import { RecordingPlayerType, useRecordingButton } from 'lib/components/ViewRecordingButton/ViewRecordingButton'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import type { SessionPlayerModalRecordingList } from 'scenes/session-recordings/player/modal/sessionPlayerModalLogic'
import { unwatchedIndicatorTooltip } from 'scenes/session-recordings/playlist/unwatchedIndicatorTooltip'

import { MatchedRecording } from '~/types'

interface QuillViewRecordingButtonProps {
    sessionId: string | undefined
    matchingEvents?: MatchedRecording[]
    hasRecording?: boolean
    recordingList?: SessionPlayerModalRecordingList
    checkIfViewed?: boolean
    label?: string
    variant?: ButtonProps['variant']
    fullWidth?: boolean
}

export function QuillViewRecordingButton({
    sessionId,
    matchingEvents,
    hasRecording,
    recordingList,
    checkIfViewed = false,
    label = 'View recording',
    variant = 'outline',
    fullWidth = false,
}: QuillViewRecordingButtonProps): JSX.Element {
    const isValidSessionId = typeof sessionId === 'string' && sessionId !== ''
    const { onClick, disabledReason, warningReason } = useRecordingButton({
        sessionId,
        matchingEvents,
        hasRecording,
        recordingList,
        openPlayerIn: RecordingPlayerType.Modal,
    })
    const viewedLogic = sessionRecordingViewedLogic({ sessionRecordingId: isValidSessionId ? sessionId : '' })
    const { recordingViewed, recordingViewedLoading } = useValues(viewedLogic)
    const { loadRecordingViewed } = useActions(viewedLogic)
    const { featureFlags } = useValues(featureFlagLogic)

    useEffect(() => {
        if (checkIfViewed && isValidSessionId) {
            loadRecordingViewed()
        }
    }, [checkIfViewed, isValidSessionId, loadRecordingViewed])

    const unwatched = checkIfViewed && isValidSessionId && !recordingViewedLoading && !recordingViewed?.viewed
    const unwatchedTooltip = unwatched
        ? unwatchedIndicatorTooltip(
              recordingViewed?.otherViewers || 0,
              !!featureFlags[FEATURE_FLAGS.REPLAY_EXCLUDE_FROM_HIDE_RECORDINGS_MENU]
          )
        : undefined

    return (
        <Button
            variant={variant}
            left={fullWidth}
            className={fullWidth ? 'w-full' : undefined}
            onClick={onClick}
            disabledReason={disabledReason}
            tooltip={warningReason ?? unwatchedTooltip}
            indicator={unwatched ? 'default' : undefined}
            aria-label={unwatched ? `${label}, not watched yet` : undefined}
        >
            <IconPlay />
            {label}
            {warningReason && <IconWarning />}
        </Button>
    )
}
