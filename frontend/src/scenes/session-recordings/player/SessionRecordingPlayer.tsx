import './SessionRecordingPlayer.scss'

import clsx from 'clsx'
import { BindLogic, useActions, useValues } from 'kea'
import { useEffect, useRef } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'
import { FloatingContainerContext } from 'lib/hooks/useFloatingContainerContext'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { isFeedReplayLayout, playerUsesWatchLayout } from 'scenes/session-recordings/playlist/replayLayout'
import { replayLayoutFeedbackLogic } from 'scenes/session-recordings/playlist/replayLayoutFeedbackLogic'
import { MatchingEventsMatchType } from 'scenes/session-recordings/playlist/sessionRecordingsPlaylistLogic'
import { userLogic } from 'scenes/userLogic'

import { SessionRecordingSidebarStacking } from '~/types'

import { SummarizeRecordingBar } from 'products/replay_vision/frontend/components/SummarizeRecordingBar'
import { useVisionSurfaceShown } from 'products/replay_vision/frontend/utils/useVisionSurfaceShown'

import { DebugReplayButton } from './player-meta/DebugReplayButton'
import { playerSettingsLogic } from './playerSettingsLogic'
import { PlayerSidebar } from './PlayerSidebar'
import { PurePlayer } from './PurePlayer'
import {
    SessionRecordingPlayerLogicProps,
    SessionRecordingPlayerMode,
    sessionRecordingPlayerLogic,
} from './sessionRecordingPlayerLogic'
import { useLinkedIssuesAvailable } from './sidebar/useLinkedIssuesAvailable'
import { debugTabKeys } from './watch/DebugTabBar'
import { FeedDebugPanel } from './watch/FeedDebugPanel'
import { WatchPanel } from './watch/WatchPanel'

export { createPlaybackSpeedKey } from './PurePlayer'

export interface SessionRecordingPlayerProps extends SessionRecordingPlayerLogicProps {
    noMeta?: boolean
    noBorder?: boolean
    noDock?: boolean
    withSidebar?: boolean
    matchingEventsMatchType?: MatchingEventsMatchType
    accessToken?: string
    watchStacked?: boolean
}

export function SessionRecordingPlayer(props: SessionRecordingPlayerProps): JSX.Element {
    const {
        sessionRecordingId,
        sessionRecordingData,
        playerKey,
        noMeta = false,
        matchingEventsMatchType,
        noBorder = false,
        noDock = false,
        withSidebar = true,
        autoPlay = true,
        mode = SessionRecordingPlayerMode.Standard,
        pinned,
        setPinned,
        accessToken,
        onRecordingDeleted,
        playNextRecording,
        keepFullScreenAcrossRecordings,
        skipToFirstMatchingEvent,
        exposureSkipExperimentId,
        watchLayout,
        watchStacked = false,
    } = props

    const ownPlayerRef = useRef<HTMLDivElement>(null)
    const playerRef = props.playerRef ?? ownPlayerRef

    const logicProps: SessionRecordingPlayerLogicProps = {
        sessionRecordingId,
        playerKey,
        matchingEventsMatchType,
        sessionRecordingData,
        autoPlay,
        withSidebar,
        noMeta,
        noDock,
        mode,
        playerRef,
        pinned,
        setPinned,
        accessToken,
        onRecordingDeleted,
        playNextRecording,
        keepFullScreenAcrossRecordings,
        skipToFirstMatchingEvent,
        exposureSkipExperimentId,
        watchLayout,
    }

    return (
        <BindLogic logic={sessionRecordingPlayerLogic} props={logicProps}>
            <SessionRecordingPlayerInternal
                noMeta={noMeta}
                noBorder={noBorder}
                withSidebar={withSidebar}
                playerRef={playerRef}
                watchStacked={watchStacked}
            />
        </BindLogic>
    )
}

function SessionRecordingPlayerInternal({
    noMeta,
    noBorder,
    withSidebar,
    playerRef,
    watchStacked,
}: {
    noMeta: boolean
    noBorder: boolean
    withSidebar: boolean
    playerRef: React.RefObject<HTMLDivElement>
    watchStacked: boolean
}): JSX.Element {
    const { isVerticallyStacked, sidebarOpen, debugMode, replayLayout, watchDebugDock } = useValues(playerSettingsLogic)
    const { setWatchDebugDock } = useActions(playerSettingsLogic)
    const { logicProps, isFullScreen, endReached } = useValues(sessionRecordingPlayerLogic)
    const { recordingEnded } = useActions(replayLayoutFeedbackLogic)
    const watchLayout = playerUsesWatchLayout(replayLayout, logicProps)
    useEffect(() => {
        if (endReached && watchLayout) {
            recordingEnded()
        }
    }, [endReached, watchLayout, recordingEnded])
    const visionSurfaceShown = useVisionSurfaceShown()
    const { featureFlags } = useValues(featureFlagLogic)
    const { user } = useValues(userLogic)
    const linkedIssuesAvailable = useLinkedIssuesAvailable()
    const showDebugReplayButton = featureFlags[FEATURE_FLAGS.REPLAY_DEBUG_WITH_AI] || user?.is_impersonated
    // The player modal covers the side panel, so the conversation would open out of sight.
    const debugReplayAction = showDebugReplayButton && logicProps.playerKey !== 'modal' ? <DebugReplayButton /> : null

    if (watchLayout) {
        const feed = isFeedReplayLayout(replayLayout)
        const debugInListColumn = feed || watchStacked
        const rightDock = debugMode && !debugInListColumn && watchDebugDock === 'right' && !isFullScreen
        const playerClassName = clsx(
            'SessionRecordingPlayerWrapper__player',
            isFullScreen && 'SessionRecordingPlayerWrapper__player--fullscreen'
        )
        const player = (
            <>
                <PurePlayer noMeta={noMeta} noBorder={noBorder} />
                {/* Fullscreen shows the player panel alone, so debug moves inside it. */}
                {debugMode && isFullScreen && (
                    <FloatingContainerContext.Provider value={playerRef.current}>
                        <div data-not-quill className="contents">
                            <PlayerSidebar
                                tabs={debugTabKeys(linkedIssuesAvailable)}
                                stacking={SessionRecordingSidebarStacking.Horizontal}
                            />
                        </div>
                    </FloatingContainerContext.Provider>
                )}
            </>
        )
        return (
            <div
                className={clsx('SessionRecordingPlayerWrapper SessionRecordingPlayerWrapper--watch', {
                    'SessionRecordingPlayerWrapper--watch-right-dock': rightDock,
                    'SessionRecordingPlayerWrapper--watch-stacked': watchStacked,
                })}
            >
                <div className="SessionRecordingPlayerWrapper__column">
                    <div ref={playerRef} className={playerClassName}>
                        {player}
                    </div>
                    <WatchPanel stacked={watchStacked} />
                </div>
                {debugInListColumn && debugMode && !isFullScreen && <FeedDebugPanel belowList={watchStacked} />}
                {rightDock && (
                    <PlayerSidebar
                        tabs={debugTabKeys(linkedIssuesAvailable)}
                        stacking={SessionRecordingSidebarStacking.Horizontal}
                        onToggleStacking={() => setWatchDebugDock('bottom')}
                    />
                )}
            </div>
        )
    }

    return (
        <div
            ref={playerRef}
            className={clsx('SessionRecordingPlayerWrapper', {
                'SessionRecordingPlayerWrapper--stacked-vertically': withSidebar && sidebarOpen && isVerticallyStacked,
            })}
        >
            <div className="relative flex flex-col flex-1 min-w-0 min-h-0">
                <PurePlayer noMeta={noMeta} noBorder={noBorder} />
                {visionSurfaceShown && <SummarizeRecordingBar extraActions={debugReplayAction} />}
            </div>
            {withSidebar && <PlayerSidebar />}
        </div>
    )
}
