import { useEffect, useState } from 'react'

import { useAnimatedNumber } from '@posthog/quill-charts'

const COUNT_UP_MS = 700

function prefersReducedMotion(): boolean {
    return typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches === true
}

export function useCountUp(target: number | null): number | null {
    const [started, setStarted] = useState(prefersReducedMotion)
    useEffect(() => setStarted(true), [])
    const shown = useAnimatedNumber(started ? (target ?? 0) : 0, COUNT_UP_MS)
    if (target === null) {
        return null
    }
    return Number.isInteger(target) ? Math.round(shown) : shown
}
