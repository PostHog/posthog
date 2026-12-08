import { useValues } from 'kea'
import { useMemo } from 'react'

import { IconGraph } from '@posthog/icons'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonMenuItem } from 'lib/lemon-ui/LemonMenu/LemonMenu'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { sessionRecordingPlayerLogic } from 'scenes/session-recordings/player/sessionRecordingPlayerLogic'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { tracingUrlForSession } from 'products/tracing/frontend/traceLinks'

/** The player menus' "View traces" item, or null when the flag is off or the viewer has no Tracing access. */
export function useViewTracesMenuItem(): LemonMenuItem | null {
    const { sessionPlayerData } = useValues(sessionRecordingPlayerLogic)
    const tracesLinkEnabled = useFeatureFlag('SESSION_REPLAY_APM_TRACES_LINK')
    // Hidden rather than disabled without tracing access, the same as ViewTraceButton.
    const visible =
        tracesLinkEnabled &&
        !getAccessControlDisabledReason(AccessControlResourceType.Tracing, AccessControlLevel.Viewer)
    const { sessionRecordingId, start, end } = sessionPlayerData ?? {}

    return useMemo(() => {
        if (!visible) {
            return null
        }
        const item = { label: 'View traces', icon: <IconGraph />, 'data-attr': 'replay-view-traces' }
        if (!sessionRecordingId || !start || !end) {
            return { ...item, disabledReason: 'The recording is still loading' }
        }
        // Requests that start just before the first snapshot or finish after the last one still belong to the session.
        const to = tracingUrlForSession(sessionRecordingId, {
            dateRange: {
                date_from: start.subtract(5, 'minute').toISOString(),
                date_to: end.add(5, 'minute').toISOString(),
            },
        })
        return { ...item, to, targetBlank: true }
    }, [visible, sessionRecordingId, start, end])
}
