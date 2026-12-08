import { useValues } from 'kea'
import { useMemo } from 'react'

import { IconGraph } from '@posthog/icons'

import { dayjs } from 'lib/dayjs'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonMenuItem } from 'lib/lemon-ui/LemonMenu/LemonMenu'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { sessionRecordingPlayerLogic } from 'scenes/session-recordings/player/sessionRecordingPlayerLogic'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { tracingUrlForRecording } from 'products/tracing/frontend/traceLinks'

/** The player menus' "View traces" item, or null when the flag is off or the viewer has no Tracing access. */
export function useViewTracesMenuItem(): LemonMenuItem | null {
    const { sessionPlayerData } = useValues(sessionRecordingPlayerLogic)
    const tracesLinkEnabled = useFeatureFlag('SESSION_REPLAY_APM_TRACES_LINK')
    // Hidden rather than disabled without tracing access, the same as ViewTraceButton.
    const visible =
        tracesLinkEnabled &&
        !getAccessControlDisabledReason(AccessControlResourceType.Tracing, AccessControlLevel.Viewer)
    const { sessionRecordingId, start, end } = sessionPlayerData

    // Keyed on the timestamps because sessionPlayerData can rebuild its Dayjs objects for the same instants.
    const startMs = start?.valueOf()
    const endMs = end?.valueOf()
    return useMemo(() => {
        if (!visible) {
            return null
        }
        const item = { label: 'View traces', icon: <IconGraph />, 'data-attr': 'replay-view-traces' }
        if (!sessionRecordingId || startMs === undefined || endMs === undefined) {
            return { ...item, disabledReason: 'The recording is still loading' }
        }
        return {
            ...item,
            to: tracingUrlForRecording(sessionRecordingId, dayjs(startMs), dayjs(endMs)),
            targetBlank: true,
        }
    }, [visible, sessionRecordingId, startMs, endMs])
}
