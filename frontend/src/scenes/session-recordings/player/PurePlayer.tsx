import './SessionRecordingPlayer.scss'

import clsx from 'clsx'
import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import * as construction2Png from '@posthog/brand/hoggies/png/construction-2'
import * as stopPng from '@posthog/brand/hoggies/png/stop'
import { LemonBanner, LemonButton } from '@posthog/lemon-ui'
import { Button, Callout, CalloutContent, CalloutDescription, CalloutIcon } from '@posthog/quill'

import { pngHoggie } from 'lib/brand/hoggies'
import { FloatingContainerContext } from 'lib/hooks/useFloatingContainerContext'
import useIsHovering from 'lib/hooks/useIsHovering'
import { HotkeysInterface, useKeyboardHotkeys } from 'lib/hooks/useKeyboardHotkeys'
import { usePageVisibilityCb } from 'lib/hooks/usePageVisibility'
import { useResizeBreakpoints } from 'lib/hooks/useResizeObserver'
import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'
import { humanFriendlyDuration } from 'lib/utils/durations'
import { useNotebookDrag } from 'scenes/notebooks/AddToNotebook/DraggableToNotebook'
import { PlayerFrameCommentOverlay } from 'scenes/session-recordings/player/commenting/PlayerFrameCommentOverlay'
import { RecordingDeleted } from 'scenes/session-recordings/player/RecordingDeleted'
import { RecordingNotFound } from 'scenes/session-recordings/player/RecordingNotFound'
import { playerUsesWatchLayout } from 'scenes/session-recordings/playlist/replayLayout'
import { urls } from 'scenes/urls'

import { ClipOverlay } from './controller/ClipRecording'
import { PlayerController } from './controller/PlayerController'
import { PlayerMetaBar } from './player-meta/PlayerMetaBar'
import { PlayerFrame } from './PlayerFrame'
import { PlayerFrameMetaOverlay } from './PlayerFrameMetaOverlay'
import { PlayerFrameOverlay } from './PlayerFrameOverlay'
import { playerSettingsLogic } from './playerSettingsLogic'
import { sessionRecordingDataCoordinatorLogic } from './sessionRecordingDataCoordinatorLogic'
import {
    ONE_SECOND_MS,
    PLAYBACK_SPEEDS,
    SessionRecordingPlayerMode,
    sessionRecordingPlayerLogic,
} from './sessionRecordingPlayerLogic'
import { SessionRecordingPlayerExplorer } from './view-explorer/SessionRecordingPlayerExplorer'
import { QuillPlayerWarning } from './watch/QuillPlayerWarning'
import { QuillRecordingUnplayable } from './watch/QuillRecordingUnplayable'

const HedgehogConstruction2 = pngHoggie(construction2Png)
const HedgehogStop = pngHoggie(stopPng)

export interface PurePlayerProps {
    noMeta?: boolean
    noBorder?: boolean
}

export const createPlaybackSpeedKey = (action: (val: number) => void): HotkeysInterface => {
    return PLAYBACK_SPEEDS.map((x, i) => ({ key: `${i}`, value: x })).reduce(
        (acc, x) => Object.assign(acc, { [x.key]: { action: () => action(x.value) } }),
        {}
    )
}

export function PurePlayer({ noMeta = false, noBorder = false }: PurePlayerProps): JSX.Element {
    const playerRef = useRef<HTMLDivElement | null>(null)
    const [playerContainer, setPlayerContainer] = useState<HTMLDivElement | null>(null)
    const playerCallbackRef = useCallback((el: HTMLDivElement | null) => {
        playerRef.current = el
        setPlayerContainer(el)
    }, [])
    const {
        incrementClickCount,
        setIsFullScreen,
        setPause,
        togglePlayPause,
        seekBackward,
        seekForward,
        setSpeed,
        setSkipInactivitySetting,
        closeExplorer,
        setIsHovering,
        allowPlayerChromeToHide,
        setMuted,
        setIsCommenting,
        takeScreenshot,
        setQuickEmojiIsOpen,
        setShowingClipParams,
        setPlayNextAnimationInterrupted,
        setPlayerActive,
    } = useActions(sessionRecordingPlayerLogic)

    const {
        logicProps,
        sessionRecordingId,
        sessionPlayerData,
        isFullScreen,
        explorerMode,
        resolution,
        isBuffering,
        isCommenting,
        quickEmojiIsOpen,
        showingClipParams,
        isMuted,
        endReached,
        hasLateFullSnapshot,
        leadingUnplayableMs,
        hasUnrenderableWindow,
        unrenderableWindowMs,
        fullyLoaded,
    } = useValues(sessionRecordingPlayerLogic)

    const {
        isNotFound,
        loadMetaError,
        isRecentAndInvalid,
        isOldAndInvalid,
        isRecordingDeleted,
        recordingDeletedAt,
        recordingDeletedBy,
    } = useValues(sessionRecordingDataCoordinatorLogic(logicProps))
    const { loadSnapshots } = useActions(sessionRecordingDataCoordinatorLogic(logicProps))

    const { isPlaylistCollapsed, showMetadataFooter, replayLayout } = useValues(playerSettingsLogic)
    const quill = playerUsesWatchLayout(replayLayout, logicProps)
    const { setPlaylistCollapsed } = useActions(playerSettingsLogic)

    const mode = logicProps.mode ?? SessionRecordingPlayerMode.Standard
    const hidePlayerElements =
        mode === SessionRecordingPlayerMode.Screenshot ||
        mode === SessionRecordingPlayerMode.Video ||
        mode === SessionRecordingPlayerMode.Kiosk

    useEffect(() => {
        setPlayerActive(true)
        return () => setPlayerActive(false)
    }, [setPlayerActive])

    useEffect(() => {
        // Disable skipping inactivity when exporting, but keep it if we are displaying metadata footer (export for analysis purposes)
        if (hidePlayerElements && !showMetadataFooter) {
            setSkipInactivitySetting(false)
        }
    }, [mode, setSkipInactivitySetting, hidePlayerElements, showMetadataFooter])

    useEffect(
        () => {
            if (isRecentAndInvalid) {
                posthog.capture('session loaded recent and invalid', {
                    viewedSessionRecording: sessionRecordingId,
                    recordingStartTime: sessionPlayerData?.start?.toISOString(),
                })
            }
        },
        // eslint-disable-next-line react-hooks/exhaustive-deps
        [isRecentAndInvalid]
    )

    useEffect(
        () => {
            if (isOldAndInvalid) {
                posthog.capture('session loaded old and invalid', {
                    viewedSessionRecording: sessionRecordingId,
                    recordingStartTime: sessionPlayerData?.start?.toISOString(),
                })
            }
        },
        // eslint-disable-next-line react-hooks/exhaustive-deps
        [isOldAndInvalid]
    )

    // `durationMs` only applies the metadata cap once the recording is fully loaded, so the span and
    // the duration it is measured against are both final only then. `fullyLoaded` also drops back
    // while the inspector fetches full event data, so remember which recording was reported to keep
    // this one event per view.
    const reportedLateFullSnapshotFor = useRef<string | null>(null)

    useEffect(
        () => {
            if (!hasLateFullSnapshot || !fullyLoaded || reportedLateFullSnapshotFor.current === sessionRecordingId) {
                return
            }
            reportedLateFullSnapshotFor.current = sessionRecordingId
            posthog.capture('session loaded with late full snapshot', {
                viewedSessionRecording: sessionRecordingId,
                recordingStartTime: sessionPlayerData?.start?.toISOString(),
                recordingDurationMs: sessionPlayerData?.durationMs,
                leadingUnplayableMs,
            })
        },
        // eslint-disable-next-line react-hooks/exhaustive-deps
        [hasLateFullSnapshot, fullyLoaded, sessionRecordingId]
    )

    // An unrenderable span keeps growing while sources arrive, so the duration is only final once
    // the recording is fully loaded. `fullyLoaded` also drops back while the inspector fetches full
    // event data, so remember which recording was reported to keep this one event per view.
    const reportedUnrenderableWindowFor = useRef<string | null>(null)

    useEffect(
        () => {
            if (
                !hasUnrenderableWindow ||
                !fullyLoaded ||
                reportedUnrenderableWindowFor.current === sessionRecordingId
            ) {
                return
            }
            reportedUnrenderableWindowFor.current = sessionRecordingId
            posthog.capture('session loaded with unrenderable window', {
                viewedSessionRecording: sessionRecordingId,
                recordingStartTime: sessionPlayerData?.start?.toISOString(),
                recordingDurationMs: sessionPlayerData?.durationMs,
                unrenderableWindowMs,
            })
        },
        // eslint-disable-next-line react-hooks/exhaustive-deps
        [hasUnrenderableWindow, fullyLoaded, sessionRecordingId]
    )

    // Track if the recording has ended to be able to reliably get it from the BE and stop the recording
    useEffect(() => {
        if (typeof window !== 'undefined') {
            ;(window as any).__POSTHOG_RECORDING_ENDED__ = endReached
        }
    }, [endReached])

    const speedHotkeys = useMemo(() => createPlaybackSpeedKey(setSpeed), [setSpeed])

    useKeyboardHotkeys(
        {
            f: {
                action: () => setIsFullScreen(!isFullScreen),
            },
            c: {
                action: () => setIsCommenting(!isCommenting),
            },
            e: {
                action: () => setQuickEmojiIsOpen(!quickEmojiIsOpen),
            },
            s: {
                action: () => takeScreenshot(),
            },
            x: {
                action: () => setShowingClipParams(!showingClipParams),
            },
            t: {
                action: () => setPlaylistCollapsed(!isPlaylistCollapsed),
            },
            m: {
                action: () => setMuted(!isMuted),
            },
            space: {
                action: () => togglePlayPause(),
            },
            arrowleft: {
                action: (e) => {
                    if (e.ctrlKey || e.metaKey) {
                        return
                    }
                    e.preventDefault()
                    e.altKey && setPause()
                    seekBackward(e.altKey ? ONE_SECOND_MS : undefined)
                },
                willHandleEvent: true,
                allowRepeat: true,
            },
            arrowright: {
                action: (e) => {
                    if (e.ctrlKey || e.metaKey) {
                        return
                    }
                    e.preventDefault()
                    e.altKey && setPause()
                    seekForward(e.altKey ? ONE_SECOND_MS : undefined)
                },
                willHandleEvent: true,
                allowRepeat: true,
            },
            ...speedHotkeys,
            ...(isFullScreen ? { escape: { action: () => setIsFullScreen(false) } } : {}),
        },
        [isFullScreen]
    )

    usePageVisibilityCb((pageIsVisible) => {
        if (!pageIsVisible) {
            setPause()
        }
    })

    const { size } = useResizeBreakpoints(
        {
            0: 'small',
            1050: 'medium',
            1500: 'wide',
        },
        {
            ref: playerRef,
        }
    )

    const lastAspectRatioRef = useRef<{ sessionRecordingId: string; value: string } | null>(null)
    if (resolution && resolution.width > 0 && resolution.height > 0) {
        lastAspectRatioRef.current = { sessionRecordingId, value: `${resolution.width} / ${resolution.height}` }
    } else if (lastAspectRatioRef.current?.sessionRecordingId !== sessionRecordingId) {
        lastAspectRatioRef.current = null
    }
    const aspectRatio = lastAspectRatioRef.current?.value

    const { draggable, elementProps } = useNotebookDrag({ href: urls.replaySingle(sessionRecordingId) })
    const showMeta = !(hidePlayerElements || (noMeta && !isFullScreen))

    const isHovering = useIsHovering(playerRef)

    useEffect(() => {
        // oxlint-disable-next-line exhaustive-deps
        setIsHovering(isHovering)
    }, [isHovering])

    useEffect(() => {
        const timeout = setTimeout(() => {
            // oxlint-disable-next-line exhaustive-deps
            allowPlayerChromeToHide()
        }, 1500)
        return () => clearTimeout(timeout)
    }, [sessionRecordingId])

    if (isNotFound) {
        return (
            <div className="flex-1 w-full flex justify-center">
                <RecordingNotFound sessionRecordingId={sessionRecordingId} />
            </div>
        )
    }

    if (loadMetaError) {
        return (
            <div className="flex-1 w-full flex justify-center items-center p-4">
                {quill ? (
                    <Callout data-quill tone="destructive" className="max-w-xl">
                        <CalloutIcon />
                        <CalloutContent>
                            <CalloutDescription>
                                There was an error loading this recording. Please try again later.
                            </CalloutDescription>
                        </CalloutContent>
                    </Callout>
                ) : (
                    <LemonBanner type="error" className="max-w-xl">
                        There was an error loading this recording. Please try again later.
                    </LemonBanner>
                )}
            </div>
        )
    }

    if (isRecordingDeleted) {
        return (
            <div className="flex-1 w-full flex justify-center items-center">
                <RecordingDeleted deletedAt={recordingDeletedAt} deletedBy={recordingDeletedBy} />
            </div>
        )
    }

    const playbackWarning = (
        <>
            {hasLateFullSnapshot ? (
                <>
                    The first {humanFriendlyDuration(leadingUnplayableMs / 1000, { maxUnits: 2 })} of this recording
                    can't be played. The first screen snapshot arrived late, so playback starts at the first frame we
                    can render.{' '}
                </>
            ) : null}
            {hasUnrenderableWindow ? (
                <>
                    {humanFriendlyDuration(unrenderableWindowMs / 1000, { maxUnits: 2 })} of this recording can't be
                    played. A browser window opened without sending a screen snapshot, so the player stays blank while
                    that window is on screen.{' '}
                </>
            ) : null}
        </>
    )

    return (
        <div
            ref={playerCallbackRef}
            className={clsx(
                'SessionRecordingPlayer',
                {
                    'SessionRecordingPlayer--fullscreen': isFullScreen,
                    'SessionRecordingPlayer--no-border': noBorder,
                    'SessionRecordingPlayer--buffering': isBuffering,
                },
                `SessionRecordingPlayer--${size}`
            )}
            onClick={incrementClickCount}
            onMouseMove={() => setPlayNextAnimationInterrupted(true)}
            onMouseOut={() => setPlayNextAnimationInterrupted(false)}
        >
            <FloatingContainerContext.Provider value={playerContainer}>
                {explorerMode ? (
                    <div data-not-quill className="contents">
                        <SessionRecordingPlayerExplorer {...explorerMode} onClose={() => closeExplorer()} />
                    </div>
                ) : (
                    <div className="SessionRecordingPlayer__main flex flex-col h-full w-full">
                        {isRecentAndInvalid || isOldAndInvalid ? (
                            <div className="flex flex-col flex-1 w-full relative">
                                {/* Keep the meta bar so the activity/inspector panel stays reachable */}
                                <div className="relative">{showMeta ? <PlayerMetaBar /> : null}</div>
                                <div className="flex flex-1 flex-col items-center justify-center p-4 text-center">
                                    {quill ? (
                                        <QuillRecordingUnplayable
                                            stillIngesting={isRecentAndInvalid}
                                            onReload={loadSnapshots}
                                        />
                                    ) : isOldAndInvalid && !isRecentAndInvalid ? (
                                        <>
                                            <HedgehogStop height={200} width={200} />
                                            <h1>This recording can't be played</h1>
                                            <p className="max-w-120">
                                                The snapshot of the screen taken when this recording started never
                                                reached PostHog, so there is nothing to play back. This usually happens
                                                when the browser is closed or goes offline before the recording finishes
                                                uploading.{' '}
                                                <Link to="https://posthog.com/docs/session-replay/troubleshooting">
                                                    Learn more
                                                </Link>
                                            </p>
                                            <LemonButton
                                                data-attr="player-error-retry-load"
                                                type="secondary"
                                                onClick={loadSnapshots}
                                            >
                                                Reload
                                            </LemonButton>
                                        </>
                                    ) : (
                                        <>
                                            <HedgehogConstruction2 className="h-50" />
                                            <h1>We're still working on it</h1>
                                            <p className="max-w-120">
                                                This recording hasn't been fully ingested yet. It should be ready to
                                                watch in a few minutes.
                                            </p>
                                            <LemonButton
                                                data-attr="player-error-retry-load-still-working"
                                                type="secondary"
                                                onClick={loadSnapshots}
                                            >
                                                Reload
                                            </LemonButton>
                                        </>
                                    )}
                                </div>
                            </div>
                        ) : (
                            <div className="flex w-full h-full">
                                <div className="flex flex-col flex-1 w-full relative">
                                    {(hasLateFullSnapshot || hasUnrenderableWindow) && !hidePlayerElements ? (
                                        quill ? (
                                            <QuillPlayerWarning dismissKey={`late-full-snapshot-${sessionRecordingId}`}>
                                                {playbackWarning}
                                                <Button
                                                    variant="link"
                                                    size="inline"
                                                    render={
                                                        <LinkPrimitive
                                                            to="https://posthog.com/docs/session-replay/troubleshooting"
                                                            target="_blank"
                                                        />
                                                    }
                                                >
                                                    Learn more
                                                </Button>
                                            </QuillPlayerWarning>
                                        ) : (
                                            <LemonBanner
                                                type="warning"
                                                // The player column over-commits its height, so a flexible banner gets
                                                // squashed and its text spills out of the border in narrow players
                                                className="shrink-0"
                                                dismissKey={`late-full-snapshot-${sessionRecordingId}`}
                                            >
                                                {playbackWarning}
                                                <Link to="https://posthog.com/docs/session-replay/troubleshooting">
                                                    Learn more
                                                </Link>
                                            </LemonBanner>
                                        )
                                    ) : null}
                                    <div className="relative">{showMeta ? <PlayerMetaBar /> : null}</div>
                                    <div
                                        className="SessionRecordingPlayer__body"
                                        // eslint-disable-next-line react/forbid-dom-props
                                        style={
                                            aspectRatio
                                                ? ({ '--player-aspect-ratio': aspectRatio } as React.CSSProperties)
                                                : undefined
                                        }
                                        draggable={draggable && !isCommenting}
                                        {...elementProps}
                                    >
                                        <PlayerFrame />
                                        {!hidePlayerElements ? (
                                            <>
                                                <PlayerFrameOverlay />
                                                {/* The watch layout's resizable group is a quill scope, where Lemon's bg-primary is the brand orange. */}
                                                <div data-not-quill className="contents">
                                                    <PlayerFrameCommentOverlay />
                                                    <ClipOverlay />
                                                </div>
                                            </>
                                        ) : null}
                                    </div>
                                    {showMetadataFooter ? <PlayerFrameMetaOverlay /> : null}
                                    {!hidePlayerElements ? <PlayerController /> : null}
                                </div>
                            </div>
                        )}
                    </div>
                )}
            </FloatingContainerContext.Provider>
        </div>
    )
}
