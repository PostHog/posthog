import { useEffect, useRef, useState } from 'react'

const COUNT_UP_MS = 700

function prefersReducedMotion(): boolean {
    return typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches === true
}

export function useCountUp(target: number | null): number | null {
    const [shown, setShown] = useState<number | null>(() => (target === null || prefersReducedMotion() ? target : 0))
    const shownRef = useRef(shown ?? 0)

    useEffect(() => {
        if (target === null || prefersReducedMotion()) {
            shownRef.current = target ?? 0
            setShown(target)
            return
        }
        const from = shownRef.current
        const start = performance.now()
        const whole = Number.isInteger(target)
        let frame = 0
        const tick = (time: number): void => {
            const progress = Math.min(1, (time - start) / COUNT_UP_MS)
            const eased = 1 - (1 - progress) ** 3
            const value = from + (target - from) * eased
            shownRef.current = value
            setShown(progress < 1 ? (whole ? Math.round(value) : value) : target)
            if (progress < 1) {
                frame = requestAnimationFrame(tick)
            }
        }
        frame = requestAnimationFrame(tick)
        return () => cancelAnimationFrame(frame)
    }, [target])

    return shown
}
