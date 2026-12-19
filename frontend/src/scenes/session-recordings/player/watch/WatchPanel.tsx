import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { IconChevronDown } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { playerSettingsLogic } from 'scenes/session-recordings/player/playerSettingsLogic'

import { aiConsentLogic } from '~/layout/ai/aiConsentLogic'

import { QuillSummarizeRecordingBar } from 'products/replay_vision/frontend/components/QuillSummarizeRecordingBar'
import { useVisionSurfaceShown } from 'products/replay_vision/frontend/utils/useVisionSurfaceShown'

import { sessionRecordingPlayerLogic } from '../sessionRecordingPlayerLogic'
import { OverviewHint } from './OverviewHint'
import { RecordingCommentsList } from './RecordingCommentsList'
import { RecordingTitleBlock } from './RecordingTitleBlock'
import { WatchPanelSections } from './WatchPanelSections'
import { WatchPanelSectionsWithObservations } from './WatchPanelSectionsWithObservations'

export function WatchPanel({ stacked = false }: { stacked?: boolean }): JSX.Element | null {
    const { sessionRecordingId, isFullScreen } = useValues(sessionRecordingPlayerLogic)
    const vision = useVisionSurfaceShown()
    const { debugMode, watchDebugDock, watchPanelCollapsed, overviewHintShown } = useValues(playerSettingsLogic)
    const { setWatchPanelCollapsed } = useActions(playerSettingsLogic)
    const { dataProcessingAccepted } = useValues(aiConsentLogic)
    const [collapseToggleEl, setCollapseToggleEl] = useState<HTMLElement | null>(null)
    if (!sessionRecordingId) {
        return null
    }
    const debugDocked = debugMode && watchDebugDock === 'bottom' && !stacked && !isFullScreen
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
    if (watchPanelCollapsed) {
        return (
            <>
                <RecordingTitleBlock compact stacked={stacked} actions={actions} trailingActions={collapseToggle} />
                {overviewHintShown && <OverviewHint anchor={collapseToggleEl} />}
            </>
        )
    }

    return (
        <div
            data-quill
            className="flex flex-col gap-3 px-1 pt-2 pb-1.5 text-foreground isolate [&>*]:shrink-0"
            data-attr="watch-panel"
        >
            <RecordingTitleBlock stacked={stacked} actions={actions} trailingActions={collapseToggle} />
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
