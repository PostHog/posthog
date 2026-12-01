import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { IconChevronDown } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { cn } from 'lib/utils/css-classes'
import { playerSettingsLogic } from 'scenes/session-recordings/player/playerSettingsLogic'
import { isFeedReplayLayout } from 'scenes/session-recordings/playlist/replayLayout'

import { aiConsentLogic } from '~/layout/ai/aiConsentLogic'

import { QuillSummarizeRecordingBar } from 'products/replay_vision/frontend/components/QuillSummarizeRecordingBar'
import { useVisionSurfaceShown } from 'products/replay_vision/frontend/utils/useVisionSurfaceShown'

import { sessionRecordingPlayerLogic } from '../sessionRecordingPlayerLogic'
import { OverviewHint } from './OverviewHint'
import { QuillPlayerActions } from './QuillPlayerActions'
import { RecordingCommentsList } from './RecordingCommentsList'
import { RecordingTitleBlock } from './RecordingTitleBlock'
import { WatchPanelSections } from './WatchPanelSections'
import { WatchPanelSectionsWithObservations } from './WatchPanelSectionsWithObservations'

export const WATCH_PANEL_COLLAPSED_SIZE = '2.5rem'

export function WatchPanel({ stacked = false }: { stacked?: boolean }): JSX.Element | null {
    const { sessionRecordingId, isFullScreen } = useValues(sessionRecordingPlayerLogic)
    const vision = useVisionSurfaceShown()
    const { debugMode, watchDebugDock, watchPanelCollapsed, replayLayout, overviewHintShown } =
        useValues(playerSettingsLogic)
    const { setWatchPanelCollapsed } = useActions(playerSettingsLogic)
    const { dataProcessingAccepted } = useValues(aiConsentLogic)
    const [collapseToggleEl, setCollapseToggleEl] = useState<HTMLElement | null>(null)
    if (!sessionRecordingId) {
        return null
    }
    const feed = isFeedReplayLayout(replayLayout)
    // The feed layout shows debug in the list column instead, and fullscreen shows it beside the player.
    const debugDocked = debugMode && watchDebugDock === 'bottom' && !feed && !stacked && !isFullScreen
    const actions = vision ? <QuillSummarizeRecordingBar /> : undefined
    const collapseToggle = (
        <span ref={setCollapseToggleEl} className="flex">
            <Button
                size="icon"
                onClick={() => setWatchPanelCollapsed(!watchPanelCollapsed)}
                tooltip={watchPanelCollapsed ? 'Expand' : 'Collapse'}
                aria-label={watchPanelCollapsed ? 'Expand' : 'Collapse'}
                data-attr="watch-panel-collapse"
            >
                <IconChevronDown className={watchPanelCollapsed ? undefined : 'rotate-180'} />
            </Button>
        </span>
    )
    const toggle = feed ? (
        <>
            <QuillPlayerActions withWindowSelect filled />
            {collapseToggle}
        </>
    ) : (
        collapseToggle
    )
    if (watchPanelCollapsed) {
        return (
            <>
                <RecordingTitleBlock
                    compact
                    stacked={stacked}
                    hideProperties={feed}
                    actions={actions}
                    trailingActions={toggle}
                />
                {overviewHintShown && <OverviewHint anchor={collapseToggleEl} />}
            </>
        )
    }

    return (
        <div
            data-quill
            className={cn(
                'flex flex-col gap-3 px-1 pt-2 pb-1.5 text-foreground isolate [&>*]:shrink-0',
                !stacked && 'h-full min-h-0 overflow-y-auto'
            )}
            data-attr="watch-panel"
        >
            <RecordingTitleBlock stacked={stacked} hideProperties={feed} actions={actions} trailingActions={toggle} />
            {vision && dataProcessingAccepted ? (
                <WatchPanelSectionsWithObservations
                    sessionId={sessionRecordingId}
                    debug={debugDocked}
                    hintAnchor={collapseToggleEl}
                />
            ) : (
                <WatchPanelSections debug={debugDocked} hintAnchor={collapseToggleEl} />
            )}
            <RecordingCommentsList sessionId={sessionRecordingId} />
        </div>
    )
}
