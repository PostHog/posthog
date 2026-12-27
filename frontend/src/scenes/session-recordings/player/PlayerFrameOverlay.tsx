import './PlayerFrameOverlay.scss'

import { useActions, useValues } from 'kea'
import { MouseEvent } from 'react'

import { IconEmoji, IconPlay, IconRewindPlay, IconWarning } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { openInAppSupport } from 'lib/components/Support/openInAppSupport'
import { IconSkipBackward } from 'lib/lemon-ui/icons'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { cn } from 'lib/utils/css-classes'
import { humanizeBytes } from 'lib/utils/numbers'
import { sessionRecordingPlayerLogic } from 'scenes/session-recordings/player/sessionRecordingPlayerLogic'
import { playerUsesWatchLayout } from 'scenes/session-recordings/playlist/replayLayout'
import { urls } from 'scenes/urls'

import { getCurrentExporterData } from '~/exporter/exporterViewLogic'
import { SessionPlayerState } from '~/types'

import { CommentOnRecordingButton } from './commenting/CommentOnRecordingButton'
import { ClipRecording } from './controller/ClipRecording'
import { Screenshot } from './controller/PlayerController'
import { playerSettingsLogic } from './playerSettingsLogic'
import { SessionRecordingPlayerMode } from './sessionRecordingPlayerLogic'
import { PlayerOverlayErrorAction, QuillPlayerOverlayError } from './watch/QuillPlayerOverlayError'

const SeekIndicator = (): JSX.Element | null => {
    const { seekIndicator } = useValues(sessionRecordingPlayerLogic)

    if (!seekIndicator) {
        return null
    }

    const isForward = seekIndicator.direction === 'forward'

    return (
        <div
            className={cn(
                'SeekIndicator absolute inset-0 z-20 flex items-center pointer-events-none',
                isForward ? 'justify-end pr-[15%]' : 'justify-start pl-[15%]'
            )}
            key={`seek-indicator-${isForward ? 'forward' : 'backward'}-${Date.now()}`}
        >
            <div className="SeekIndicator__bubble flex flex-col items-center justify-center rounded-full bg-black/60 w-20 h-20">
                <IconSkipBackward
                    className={cn('SeekIndicator__icon text-white text-4xl', {
                        'SeekIndicator__icon--forward': isForward,
                    })}
                />
                <span className="text-white text-sm font-semibold">{seekIndicator.seconds}s</span>
            </div>
        </div>
    )
}

const PlayerFrameOverlayActions = (): JSX.Element | null => {
    const { setQuickEmojiIsOpen } = useActions(sessionRecordingPlayerLogic)
    const { quickEmojiIsOpen } = useValues(sessionRecordingPlayerLogic)

    return (
        <div className="flex gap-1 mt-4">
            <CommentOnRecordingButton className="text-2xl text-white" data-attr="replay-overlay-comment" />
            <LemonButton
                data-attr="replay-overlay-emoji"
                size="xsmall"
                icon={<IconEmoji className="text-2xl text-white" />}
                onClick={(e) => {
                    e.stopPropagation()
                    setQuickEmojiIsOpen(!quickEmojiIsOpen)
                }}
            />
            <Screenshot className="text-2xl text-white" data-attr="replay-overlay-screenshot" />
            <ClipRecording className="text-2xl text-white" data-attr="replay-overlay-clip" />
        </div>
    )
}

// Failures that a fresh load attempt can fix (a snapshot API or blob fetch that failed in transit),
// as opposed to a recording whose data is genuinely unplayable.
const RECOVERABLE_SNAPSHOT_ERRORS = [
    'loadSnapshotsForSourceFailure',
    'loadSnapshotSourcesFailure',
    'snapshotSourceLoadExhausted',
    'snapshotRateLimited',
]

// The frame failure reports show an online browser and a frame that never started to load, and a retry
// from this card almost always fixes it. So the message leads with the retry, and it mentions extensions
// only after a retry from this card also failed.
function playerFrameFailureMessage(restarts: number): string {
    if (!navigator.onLine) {
        return "Your browser is offline, so the player couldn't load. Reconnect to the internet and retry."
    }
    if (restarts === 0) {
        return "The player didn't start in your browser. Retry usually fixes this."
    }
    return "The player still didn't start. A browser extension or security setting may be blocking it. Turn off extensions for PostHog, or try another browser."
}

const PlayerFrameOverlayContent = (): JSX.Element | null => {
    const {
        currentPlayerState,
        endReached,
        logicProps,
        playerError,
        playerFrameDocumentFailed,
        playerFrameLoadRestarts,
        isWaitingForIngestion,
        sessionPlayerMetaData,
        matchingEventSkipTarget,
    } = useValues(sessionRecordingPlayerLogic)
    const { setPlay, retryLoadingSnapshots, restartPlayerFrameLoad } = useActions(sessionRecordingPlayerLogic)
    const { replayLayout } = useValues(playerSettingsLogic)
    const quill = playerUsesWatchLayout(replayLayout, logicProps)

    const handlePlay = (e: MouseEvent): void => {
        e.stopPropagation()
        setPlay()
    }

    let content = null
    const pausedState =
        currentPlayerState === SessionPlayerState.PAUSE || currentPlayerState === SessionPlayerState.READY
    const isInExportContext = !!getCurrentExporterData()
    const playerMode = logicProps.mode ?? SessionRecordingPlayerMode.Standard
    const showActionsOnOverlay = playerMode === SessionRecordingPlayerMode.Standard && pausedState

    if (currentPlayerState === SessionPlayerState.ERROR) {
        // A player frame that never loaded leaves nothing to draw into, so its message outranks any snapshot error.
        const isTooLarge = !playerFrameDocumentFailed && playerError === 'recordingTooLarge'
        const isMissingFullSnapshot = !playerFrameDocumentFailed && playerError === 'noPlayableFullSnapshot'
        const isUnauthorized = !playerFrameDocumentFailed && playerError === 'snapshotUnauthorized'
        const isRecoverable =
            !playerFrameDocumentFailed && !!playerError && RECOVERABLE_SNAPSHOT_ERRORS.includes(playerError)
        const totalSize = sessionPlayerMetaData?.total_size

        const title = playerFrameDocumentFailed
            ? "We couldn't load the replay player"
            : isRecoverable
              ? "We couldn't load this recording"
              : "We're unable to play this recording"
        const message = playerFrameDocumentFailed
            ? playerFrameFailureMessage(playerFrameLoadRestarts)
            : isTooLarge
              ? `It contains ${totalSize ? `${humanizeBytes(totalSize)} of` : 'too much'} snapshot data in very large chunks, more than the player can render. This usually comes from pages with rapidly changing content. You can exclude those elements from capture to keep future recordings playable.`
              : isMissingFullSnapshot
                ? 'This part of the recording is missing the snapshot data needed to render it. The data never reached PostHog, usually because the browser was closed or went offline before the recording finished uploading.'
                : isUnauthorized
                  ? 'Your session has expired. Sign in again to keep watching this recording.'
                  : playerError === 'snapshotRateLimited'
                    ? "You've loaded a lot of recording data in a short time. Wait a few minutes, then retry."
                    : isRecoverable
                      ? "We couldn't fetch the recording data. This is usually a temporary network problem. Retry, and if it keeps failing contact support."
                      : 'An error occurred that is preventing this recording from being played. You can refresh the page to reload the recording.'

        const actions: PlayerOverlayErrorAction[] = []
        if (isTooLarge) {
            actions.push({
                label: 'Learn how to exclude elements',
                primary: true,
                to: 'https://posthog.com/docs/session-replay/privacy',
                targetBlank: true,
            })
        } else {
            if (isUnauthorized) {
                actions.push({
                    label: 'Sign in',
                    primary: true,
                    to: urls.login(),
                    'data-attr': 'replay-overlay-sign-in',
                })
            }
            if (isRecoverable) {
                actions.push({
                    label: 'Retry',
                    primary: true,
                    onClick: (e) => {
                        e.stopPropagation()
                        retryLoadingSnapshots()
                    },
                    'data-attr': 'replay-overlay-retry',
                })
            }
            if (playerFrameDocumentFailed) {
                actions.push({
                    label: 'Retry',
                    primary: true,
                    onClick: (e) => {
                        e.stopPropagation()
                        restartPlayerFrameLoad()
                    },
                    'data-attr': 'replay-overlay-retry-player-frame',
                })
            }
            if (!playerFrameDocumentFailed && !isMissingFullSnapshot && !isUnauthorized && !isRecoverable) {
                actions.push({
                    label: 'Reload',
                    primary: true,
                    onClick: () => window.location.reload(),
                    'data-attr': 'replay-overlay-reload',
                })
            }
            actions.push({
                label: 'Contact support',
                onClick: () => openInAppSupport('recording-not-found'),
                'data-attr': 'replay-overlay-contact-support',
            })
        }

        content = quill ? (
            <QuillPlayerOverlayError title={title} message={message} actions={actions} />
        ) : (
            <div className="flex flex-col justify-center items-center p-6 bg-surface-primary rounded m-6 gap-2 max-w-120 shadow-sm">
                <IconWarning className="text-danger text-5xl" />
                <div className="font-bold text-text-3000 text-lg">{title}</div>
                <div className="text-secondary text-sm text-center">{message}</div>
                {actions.map(({ label, primary, ...action }) => (
                    <LemonButton
                        key={action['data-attr'] ?? label}
                        {...action}
                        type={primary ? 'primary' : 'secondary'}
                        fullWidth
                        center
                    >
                        {label}
                    </LemonButton>
                ))}
            </div>
        )
    }
    if (currentPlayerState === SessionPlayerState.BUFFER) {
        content = isWaitingForIngestion ? (
            <div className="SessionRecordingPlayer--buffering flex flex-col items-center gap-1 text-center text-white">
                <div className="text-3xl italic font-medium">Still processing…</div>
                <div className="text-sm max-w-100">
                    This recording is finishing ingestion. It's usually ready to play within a few minutes.
                </div>
            </div>
        ) : (
            <div className="SessionRecordingPlayer--buffering text-3xl italic font-medium text-white">Buffering…</div>
        )
    }
    if (pausedState) {
        const playButton = endReached ? (
            quill ? (
                <Button
                    size="icon-lg"
                    className="size-20 text-white hover:text-white"
                    aria-label="Rewind recording"
                    data-attr="replay-overlay-rewind"
                    onClick={handlePlay}
                >
                    <IconRewindPlay className="size-16" />
                </Button>
            ) : (
                <LemonButton
                    icon={<IconRewindPlay className="text-6xl text-white" />}
                    aria-label="Rewind recording"
                    data-attr="replay-overlay-rewind"
                    onClick={handlePlay}
                />
            )
        ) : quill ? (
            <Button
                size="icon-lg"
                className="size-20 text-white hover:text-white"
                aria-label="Resume recording"
                data-attr="replay-overlay-resume"
                onClick={handlePlay}
            >
                <IconPlay className="size-16" />
            </Button>
        ) : (
            <LemonButton
                icon={<IconPlay className="text-6xl text-white" />}
                aria-label="Resume recording"
                data-attr="replay-overlay-resume"
                onClick={handlePlay}
            />
        )
        content = endReached ? (
            playButton
        ) : (
            <div className="flex flex-col items-center justify-center">
                {playButton}
                {showActionsOnOverlay && <PlayerFrameOverlayActions />}
            </div>
        )
    }
    if (currentPlayerState === SessionPlayerState.SKIP) {
        content = <div className="text-3xl italic font-medium text-white">Skipping inactivity</div>
    }
    if (currentPlayerState === SessionPlayerState.SKIP_TO_MATCHING_EVENT) {
        content = (
            <div className="text-3xl italic font-medium text-white">
                {matchingEventSkipTarget === 'experiment-exposure'
                    ? 'Skipping to experiment exposure'
                    : 'Skipping to filtered event'}
            </div>
        )
    }
    return content ? (
        <div
            className={cn(
                'PlayerFrameOverlay__content absolute inset-0 z-1 flex items-center justify-center bg-black/15 transition-opacity duration-100',
                pausedState && !isInExportContext ? 'opacity-0 hover:opacity-100' : 'opacity-80 hover:opacity-100'
            )}
            aria-busy={currentPlayerState === SessionPlayerState.BUFFER}
        >
            {content}
        </div>
    ) : null
}

export function PlayerFrameOverlay(): JSX.Element {
    const { togglePlayPause } = useActions(sessionRecordingPlayerLogic)

    return (
        <div className="PlayerFrameOverlay absolute inset-0 z-10" onClick={togglePlayPause}>
            <PlayerFrameOverlayContent />
            <SeekIndicator />
        </div>
    )
}
