import { useCallback, useEffect, useRef } from 'react'

import { type CheckAnswer, type CheckStopReason, type FirstEventCheck, FirstEventWatch } from '../apps/get-started-card'

export function useFirstEventWatch({
    check,
    projectId,
    issuedAt,
    initialCheck,
    onFirstEvent,
    onStop,
}: {
    check: (() => Promise<CheckAnswer>) | null
    projectId: number
    issuedAt: number
    initialCheck: FirstEventCheck
    onFirstEvent: (afterWaiting: boolean) => void
    onStop: (reason: CheckStopReason) => void
}): () => void {
    const watchRef = useRef<FirstEventWatch | null>(null)

    useEffect(() => {
        if (!check) {
            return
        }
        const watch = new FirstEventWatch(
            {
                check,
                isHidden: () => document.visibilityState === 'hidden',
                onFirstEvent,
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
    }, [check, projectId, issuedAt, initialCheck, onFirstEvent, onStop])

    return useCallback(() => watchRef.current?.checkAgain(), [])
}
