import type { App } from '@modelcontextprotocol/ext-apps'
import { useCallback, useEffect, useRef } from 'react'

import { type CheckAnswer, type CheckStopReason, FirstEventWatch } from '../../../apps/get-started-card'
import { type HomeData, homeCall, type HomeResult } from '../../../apps/home-data'
import { parseToolResultContent } from '../../../hooks/useToolResult'
import type { FirstEventCheck } from './FirstEventStatus'

const CHECK_TIMEOUT_MS = 15_000

interface HomeCheck {
    answer: CheckAnswer
    home: HomeData | null
}

export function useFirstEventCheck({
    app,
    projectId,
    conversationId,
    issuedAt,
    initialCheck,
    onFirstEvent,
    onStop,
}: {
    app: App | null
    projectId: number
    conversationId: string | null
    issuedAt: number
    initialCheck: FirstEventCheck
    onFirstEvent: (afterWaiting: boolean, data: HomeData | null) => void
    onStop: (reason: CheckStopReason) => void
}): () => void {
    const watchRef = useRef<FirstEventWatch | null>(null)

    useEffect(() => {
        if (!app) {
            return
        }
        let latest: HomeData | null = null
        const watch = new FirstEventWatch(
            {
                check: async () => {
                    const { answer, home } = await checkHome(app, projectId, conversationId)
                    latest = home
                    return answer
                },
                isHidden: () => document.visibilityState === 'hidden',
                onFirstEvent: (afterWaiting) => onFirstEvent(afterWaiting, latest),
                onStop,
            },
            projectId
        )
        watchRef.current = watch
        if (initialCheck.state === 'checking') {
            watch.start(issuedAt)
        } else if (initialCheck.state === 'stopped' && initialCheck.reason === 'time_limit') {
            watch.startAfterWindow()
        }
        const onVisibilityChange = (): void => watch.visibilityChanged()
        document.addEventListener('visibilitychange', onVisibilityChange)
        return () => {
            document.removeEventListener('visibilitychange', onVisibilityChange)
            watch.dispose()
            watchRef.current = null
        }
    }, [app, projectId, conversationId, issuedAt, initialCheck, onFirstEvent, onStop])

    return useCallback(() => watchRef.current?.checkAgain(), [])
}

async function checkHome(app: App, projectId: number, conversationId: string | null): Promise<HomeCheck> {
    const result = await app.callServerTool(homeCall(projectId, conversationId), { timeout: CHECK_TIMEOUT_MS })
    const parsed = parseToolResultContent<HomeResult>(result.structuredContent, result._meta)
    const home = parsed?.state === 'ready' ? parsed : null
    return {
        answer: {
            card:
                home && home.has_events !== null ? { project_id: home.project_id, has_events: home.has_events } : null,
            isError: result.isError,
        },
        home,
    }
}
