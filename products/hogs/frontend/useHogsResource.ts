import { useEffect, useState } from 'react'

import { failureMessage } from './replica'

export interface HogsResource<T> {
    value?: T
    error?: string
    retry: () => void
}

export function useHogsResource<T>(load: (signal: AbortSignal) => Promise<T>, key?: string): HogsResource<T> {
    const [attempt, setAttempt] = useState(0)
    const [result, setResult] = useState<{ load: typeof load; key?: string; value?: T; error?: string }>()
    useEffect(() => {
        const controller = new AbortController()
        load(controller.signal).then(
            (value) => {
                if (!controller.signal.aborted) {
                    setResult({ load, key, value })
                }
            },
            (cause) => {
                if (!controller.signal.aborted) {
                    setResult((previous) => ({
                        load,
                        key,
                        value: key !== undefined && previous?.key === key ? previous.value : undefined,
                        error: failureMessage(cause, 'Could not load this. Try again.'),
                    }))
                }
            }
        )
        return () => controller.abort()
    }, [load, key, attempt])
    const current = result?.load === load
    const stale = !current && key !== undefined && result?.key === key
    return {
        value: current || stale ? result?.value : undefined,
        error: current ? result?.error : undefined,
        retry: () => setAttempt((n) => n + 1),
    }
}
