import { useEffect, useRef } from 'react'

// Every story shares one server-injected app context, so a key a story writes outlives it.
// Snapshot the listed keys synchronously before the story and its logics mount, apply
// any override, and put the previous values back on unmount so story order can't leak.
export function useAppContextOverride(keys: readonly string[], apply?: (appContext: any) => void): void {
    const appContext = (window as any).POSTHOG_APP_CONTEXT
    const original = useRef<Record<string, unknown>>()
    if (!original.current) {
        original.current = Object.fromEntries(keys.map((key) => [key, appContext[key]]))
        apply?.(appContext)
    }
    useEffect(
        () => () => {
            Object.assign(appContext, original.current)
        },
        [appContext]
    )
}
