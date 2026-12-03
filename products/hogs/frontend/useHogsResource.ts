import { useEffect, useState } from 'react'

export interface HogsResource<T> {
    value?: T
    error?: string
    retry: () => void
}

export function useHogsResource<T>(load: (signal: AbortSignal) => Promise<T>): HogsResource<T> {
    const [attempt, setAttempt] = useState(0)
    const [result, setResult] = useState<{ load: typeof load; value?: T; error?: string }>()
    useEffect(() => {
        const controller = new AbortController()
        setResult(undefined)
        load(controller.signal).then(
            (value) => {
                if (!controller.signal.aborted) {
                    setResult({ load, value })
                }
            },
            (cause) => {
                if (!controller.signal.aborted) {
                    setResult({ load, error: cause?.detail || cause?.message || 'Could not load this resource.' })
                }
            }
        )
        return () => controller.abort()
    }, [load, attempt])
    return { ...(result?.load === load ? result : {}), retry: () => setAttempt((n) => n + 1) }
}
