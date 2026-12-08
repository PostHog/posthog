import { useValues } from 'kea'
import { useState } from 'react'

import { PostHogCaptureOnViewed } from '@posthog/react'

import { preflightLogic } from 'lib/logic/preflightLogic'

import { REPLAY_FILTERS_ENTRY_POINT } from '../replayFiltersScannerLogic'
import type { ScannerHandoffFromFilters } from '../scannerHandoffFromFilters'
import { QuillReplayFiltersScannerDialog } from './QuillReplayFiltersScannerDialog'
import { QuillReplayFiltersScannerTrigger } from './QuillReplayFiltersScannerTrigger'

/** The Replay vision entry point in the quill replay filters footer. */
export function QuillReplayFiltersScannerEntryPoint({
    handoff,
}: {
    handoff: ScannerHandoffFromFilters
}): JSX.Element | null {
    // ReplayVisionCloudOnly refuses every vision request on self-hosted. Same gate as useVisionSurfaceShown.
    const { isHobby } = useValues(preflightLogic)
    // The dialog mounts visionQuotaLogic, which fetches quota and billing on mount and polls while
    // billing sync is pending. Opening the filters must not pay for a dialog nobody opened.
    const [opened, setOpened] = useState(false)

    if (isHobby) {
        return null
    }

    return (
        <PostHogCaptureOnViewed
            // Pinned: shared with the other Replay vision upsells, so one funnel compares every placement.
            name="replay_vision_upsell_shown"
            properties={{ placement: REPLAY_FILTERS_ENTRY_POINT, narrows_sessions: handoff.narrowsSessions }}
        >
            {opened ? (
                <QuillReplayFiltersScannerDialog handoff={handoff} openOnMount />
            ) : (
                <QuillReplayFiltersScannerTrigger handoff={handoff} onClick={() => setOpened(true)} />
            )}
        </PostHogCaptureOnViewed>
    )
}
