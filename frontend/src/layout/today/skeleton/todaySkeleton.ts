import { RefCallback, useCallback } from 'react'

export const TODAY_SKELETON = 'quill-skeleton [animation-delay:var(--today-skeleton-delay)] motion-reduce:animate-none'

const PULSE_MS = 2000

/** Starts the pulse at the phase of the page clock, so placeholders that mount later pulse in step with the rest. */
export function useTodaySkeletonPhase(): RefCallback<HTMLElement> {
    return useCallback((element: HTMLElement | null) => {
        element?.style.setProperty('--today-skeleton-delay', `-${Math.round(performance.now() % PULSE_MS)}ms`)
    }, [])
}
