import { useActions, useValues } from 'kea'
import { useEffect, useRef, useState } from 'react'

import { IconCamera, IconPause, IconPlay, IconRewindPlay } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { useKeyboardHotkeys } from 'lib/hooks/useKeyboardHotkeys'
import { useResizeBreakpoints } from 'lib/hooks/useResizeObserver'
import { IconFullScreen, IconGhost, IconSanta, IconSkipEnd, IconSkipStart } from 'lib/lemon-ui/icons'
import { KeyboardShortcut } from 'lib/lemon-ui/KeyboardShortcut/KeyboardShortcut'
import { Tooltip } from 'lib/lemon-ui/Tooltip'
import { cn } from 'lib/utils/css-classes'
import { isChristmas, isHalloween } from 'lib/utils/holidays'
import {
    CommentOnRecordingButton,
    EmojiCommentOnRecordingButton,
} from 'scenes/session-recordings/player/commenting/CommentOnRecordingButton'
import { playerSettingsLogic } from 'scenes/session-recordings/player/playerSettingsLogic'
import {
    ModesWithInteractions,
    SessionRecordingPlayerMode,
    sessionRecordingPlayerLogic,
} from 'scenes/session-recordings/player/sessionRecordingPlayerLogic'
import { QuillPlayerBarButton } from 'scenes/session-recordings/player/watch/QuillPlayerBarButton'
import {
    QuillPlayerBarControls,
    QuillPlayerBarMute,
} from 'scenes/session-recordings/player/watch/QuillPlayerBarControls'
import { playerUsesWatchLayout } from 'scenes/session-recordings/playlist/replayLayout'

import { SessionPlayerState } from '~/types'

import { ClipRecording } from './ClipRecording'
import { SeekSkip, Timestamp } from './PlayerControllerTime'
import { Seekbar } from './Seekbar'

function PlayPauseButton({ quill }: { quill: boolean }): JSX.Element {
    const { playingState, endReached } = useValues(sessionRecordingPlayerLogic)
    const { togglePlayPause } = useActions(sessionRecordingPlayerLogic)

    const showPause = playingState === SessionPlayerState.PLAY

    const iconClassName = quill ? 'size-6' : 'text-3xl'
    const label = showPause ? 'Pause' : endReached ? 'Restart' : 'Play'
    const dataAttr = showPause ? 'recording-pause' : endReached ? 'recording-rewind' : 'recording-play'

    const getPlayIcon = (): JSX.Element => {
        // If between October 28th and October 31st
        if (isHalloween()) {
            return <IconGhost className={iconClassName} />
        }

        // If between December 1st and December 28th
        if (isChristmas()) {
            return <IconSanta className={iconClassName} />
        }

        return <IconPlay className={iconClassName} />
    }

    const icon = showPause ? (
        <IconPause className={iconClassName} />
    ) : endReached ? (
        <IconRewindPlay className={iconClassName} />
    ) : (
        getPlayIcon()
    )

    if (quill) {
        return (
            <QuillPlayerBarButton
                size="icon"
                onClick={togglePlayPause}
                aria-label={label}
                tooltip={
                    <span className="flex items-center gap-1">
                        {label} <KeyboardShortcut space />
                    </span>
                }
                data-attr={dataAttr}
            >
                {icon}
            </QuillPlayerBarButton>
        )
    }

    return (
        <LemonButton
            size="large"
            noPadding={true}
            onClick={togglePlayPause}
            tooltip={
                <div className="flex gap-1">
                    <span>{label}</span>
                    <KeyboardShortcut space />
                </div>
            }
            data-attr={dataAttr}
        >
            {icon}
        </LemonButton>
    )
}

function FullScreen({ quill }: { quill: boolean }): JSX.Element {
    const { isFullScreen } = useValues(sessionRecordingPlayerLogic)
    const { setIsFullScreen } = useActions(sessionRecordingPlayerLogic)
    const label = isFullScreen ? 'Exit full screen' : 'Go full screen'
    const dataAttr = isFullScreen ? 'exit-full-screen' : 'full-screen'

    if (quill) {
        return (
            <QuillPlayerBarButton
                onClick={() => setIsFullScreen(!isFullScreen)}
                aria-label={label}
                tooltip={
                    <span className="flex items-center gap-1">
                        {label} <KeyboardShortcut f />
                    </span>
                }
                data-attr={dataAttr}
            >
                <IconFullScreen className="size-4.5" />
            </QuillPlayerBarButton>
        )
    }

    return (
        <LemonButton
            size="xsmall"
            onClick={() => setIsFullScreen(!isFullScreen)}
            tooltip={
                <>
                    <span>{!isFullScreen ? 'Go' : 'Exit'}</span> full screen <KeyboardShortcut f />
                </>
            }
            icon={<IconFullScreen className="text-xl" />}
            data-attr={dataAttr}
        />
    )
}

function SkipToStart({ quill }: { quill: boolean }): JSX.Element {
    const { seekToStart } = useActions(sessionRecordingPlayerLogic)

    if (quill) {
        return (
            <QuillPlayerBarButton
                onClick={seekToStart}
                aria-label="Go to start"
                tooltip="Go to start"
                data-attr="recording-skip-to-start"
            >
                <IconSkipStart className="size-4.5" />
            </QuillPlayerBarButton>
        )
    }

    return (
        <LemonButton
            size="small"
            noPadding={true}
            onClick={seekToStart}
            tooltip="Go to start"
            data-attr="recording-skip-to-start"
        >
            <IconSkipStart className="text-2xl" />
        </LemonButton>
    )
}

function SkipToNext({ quill }: { quill: boolean }): JSX.Element | null {
    const timeoutRef = useRef<NodeJS.Timeout>()
    const { endReached, playNextAnimationInterrupted, playNextRecording } = useValues(sessionRecordingPlayerLogic)
    const { reportNextRecordingTriggered, setPlayNextAnimationInterrupted } = useActions(sessionRecordingPlayerLogic)
    const [animate, setAnimate] = useState(false)

    useKeyboardHotkeys(
        {
            n: {
                action: () => {
                    if (playNextRecording) {
                        reportNextRecordingTriggered(false)
                        playNextRecording(false)
                    }
                },
            },
        },
        [playNextRecording]
    )

    const goToRecording = (automatic: boolean): void => {
        if (!playNextRecording) {
            return
        }
        reportNextRecordingTriggered(automatic)
        playNextRecording(automatic)
    }

    useEffect(() => {
        clearTimeout(timeoutRef.current)

        if (endReached && playNextRecording) {
            setAnimate(true)
            setPlayNextAnimationInterrupted(false)
            timeoutRef.current = setTimeout(() => {
                goToRecording(true)
            }, 3000)
        }

        return () => clearTimeout(timeoutRef.current)
    }, [endReached, !!playNextRecording]) // eslint-disable-line react-hooks/exhaustive-deps

    useEffect(() => {
        if (playNextAnimationInterrupted) {
            clearTimeout(timeoutRef.current)
            setAnimate(false)
        }
    }, [playNextAnimationInterrupted])

    if (!playNextRecording) {
        return null
    }

    if (quill) {
        return (
            <QuillPlayerBarButton
                onClick={() => goToRecording(false)}
                aria-label="Play the next recording"
                tooltip={
                    <span className="flex items-center gap-1">
                        Play the next recording <KeyboardShortcut n />
                    </span>
                }
                data-attr="recording-skip-to-next"
                className={cn('SkipToNextButton', animate && 'SkipToNextButton--animating')}
            >
                <IconSkipEnd className="size-4.5" />
            </QuillPlayerBarButton>
        )
    }

    return (
        <Tooltip
            delayMs={100}
            title={
                <>
                    Play the next recording <KeyboardShortcut n />
                </>
            }
        >
            <LemonButton
                size="small"
                noPadding={true}
                onClick={() => goToRecording(false)}
                data-attr="recording-skip-to-next"
                className={cn('SkipToNextButton', animate && 'SkipToNextButton--animating')}
            >
                <IconSkipEnd className="text-2xl" />
            </LemonButton>
        </Tooltip>
    )
}

export function Screenshot({
    className,
    'data-attr': dataAttr,
    quill = false,
}: {
    className?: string
    'data-attr'?: string
    quill?: boolean
}): JSX.Element {
    const { takeScreenshot } = useActions(sessionRecordingPlayerLogic)

    if (quill) {
        return (
            <QuillPlayerBarButton
                onClick={(e) => {
                    e.stopPropagation()
                    takeScreenshot()
                }}
                aria-label="Take a screenshot"
                tooltip={
                    <span className="flex items-center gap-1">
                        Take a screenshot of this point in the recording <KeyboardShortcut s />
                    </span>
                }
                data-attr={dataAttr ?? 'replay-screenshot-png'}
            >
                <IconCamera className={cn('size-4.5', className)} />
            </QuillPlayerBarButton>
        )
    }

    return (
        <LemonButton
            size="xsmall"
            onClick={(e) => {
                e.stopPropagation()
                takeScreenshot()
            }}
            tooltip={
                <>
                    Take a screenshot of this point in the recording <KeyboardShortcut s />
                </>
            }
            icon={<IconCamera className={cn('text-xl', className)} />}
            data-attr={dataAttr ?? 'replay-screenshot-png'}
            tooltipPlacement="top"
        />
    )
}

export function PlayerController(): JSX.Element {
    const { logicProps, hoverModeIsEnabled, showPlayerChrome } = useValues(sessionRecordingPlayerLogic)
    const { replayLayout } = useValues(playerSettingsLogic)
    const watchLayout = playerUsesWatchLayout(replayLayout, logicProps)

    const playerMode = logicProps.mode ?? SessionRecordingPlayerMode.Standard

    const { ref, size } = useResizeBreakpoints({
        0: 'small',
        600: 'normal',
    })

    return (
        <div
            className={cn(
                'flex flex-col select-none',
                hoverModeIsEnabled ? 'absolute bottom-0 left-0 right-0 transition-all duration-25 ease-in-out' : '',
                hoverModeIsEnabled && showPlayerChrome
                    ? 'opacity-100 bg-surface-primary pointer-events-auto'
                    : hoverModeIsEnabled
                      ? // invisible releases the hidden overlay's raster backing; transition-all
                        // already covers visibility so the fade still plays (see PanelLayout scrims)
                        'opacity-0 pointer-events-none invisible'
                      : 'bg-surface-primary'
            )}
        >
            <Seekbar quill={watchLayout} />
            <div
                className={cn(
                    'w-full px-2 py-1 relative flex items-center justify-between',
                    // The watch layout's extra controls drop to a second row when the player is narrow.
                    watchLayout && 'flex-wrap gap-y-1'
                )}
                ref={ref}
            >
                <div className="flex gap-0.5 items-center justify-center">
                    <SkipToStart quill={watchLayout} />
                    <SeekSkip direction="backward" quill={watchLayout} />
                    <PlayPauseButton quill={watchLayout} />
                    <SeekSkip direction="forward" quill={watchLayout} />
                    <SkipToNext quill={watchLayout} />
                    {watchLayout && <QuillPlayerBarMute />}
                    <Timestamp size={size} quill={watchLayout} />
                </div>
                <div className={cn('flex gap-0.5 justify-end items-center', watchLayout && 'ml-auto')}>
                    {watchLayout && <QuillPlayerBarControls size={size} />}
                    {ModesWithInteractions.includes(playerMode) && (
                        <>
                            <CommentOnRecordingButton />
                            <EmojiCommentOnRecordingButton />
                            <Screenshot quill={watchLayout} />
                            <ClipRecording />
                        </>
                    )}

                    <FullScreen quill={watchLayout} />
                </div>
            </div>
        </div>
    )
}
