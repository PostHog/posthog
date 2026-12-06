import { useCallback, useEffect, useState } from 'react'

import type { HomeBriefing, HomeBriefingDays } from '../../../apps/home-data'
import { callHomeData, type HomeDataCaller } from '../home-data-client'

export type HomeSectionState = 'loading' | 'ready' | 'error'

export interface BriefingLoad {
    state: HomeSectionState
    // The last briefing that loaded, kept on screen while a new period loads.
    briefing: HomeBriefing | null
    unsupported: boolean
    retry: () => void
}

export function useBriefing(
    app: HomeDataCaller | null,
    projectId: number,
    days: HomeBriefingDays,
    enabled: boolean
): BriefingLoad {
    const [state, setState] = useState<HomeSectionState>('loading')
    const [briefing, setBriefing] = useState<HomeBriefing | null>(null)
    const [unsupported, setUnsupported] = useState(false)
    const [attempt, setAttempt] = useState(0)

    useEffect(() => {
        setBriefing(null)
        setUnsupported(false)
    }, [projectId])

    useEffect(() => {
        if (!app || !enabled || unsupported) {
            return
        }
        const controller = new AbortController()
        setState('loading')
        void callHomeData(app, { part: 'briefing', project_id: projectId, days }, controller.signal).then((answer) => {
            if (controller.signal.aborted) {
                return
            }
            if (answer.state === 'error') {
                setUnsupported(answer.unsupported)
                setState('error')
                return
            }
            setBriefing(answer)
            setState('ready')
        })
        return () => controller.abort()
    }, [app, projectId, days, enabled, unsupported, attempt])

    const retry = useCallback(() => setAttempt((value) => value + 1), [])

    return { state, briefing, unsupported, retry }
}
