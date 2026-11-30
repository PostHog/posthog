import { RefObject, useEffect } from 'react'

export const ADVENT_FLOW_SNOW_QUIET_MS = 1200
const PAUSED = 'AdventFlowSnow--paused'

export function useAdventFlowSnowPause(
    stage: RefObject<HTMLElement>,
    snow: RefObject<HTMLElement>,
    isOpening: boolean
): void {
    useEffect(() => {
        const root = stage.current
        const layer = snow.current
        if (!root || !layer) {
            return
        }
        let lastActivity = 0
        let timer: ReturnType<typeof setTimeout> | null = null
        const resumeWhenQuiet = (): void => {
            const quietFor = Date.now() - lastActivity
            if (quietFor < ADVENT_FLOW_SNOW_QUIET_MS) {
                timer = setTimeout(resumeWhenQuiet, ADVENT_FLOW_SNOW_QUIET_MS - quietFor)
                return
            }
            timer = null
            layer.classList.remove(PAUSED)
        }
        const onActivity = (): void => {
            lastActivity = Date.now()
            if (timer === null) {
                layer.classList.add(PAUSED)
                timer = setTimeout(resumeWhenQuiet, ADVENT_FLOW_SNOW_QUIET_MS)
            }
        }
        if (isOpening) {
            layer.classList.add(PAUSED)
            return
        }
        if (layer.classList.contains(PAUSED)) {
            lastActivity = Date.now()
            timer = setTimeout(resumeWhenQuiet, ADVENT_FLOW_SNOW_QUIET_MS)
        }
        root.addEventListener('pointermove', onActivity, { passive: true })
        root.addEventListener('scroll', onActivity, { capture: true, passive: true })
        return () => {
            root.removeEventListener('pointermove', onActivity)
            root.removeEventListener('scroll', onActivity, { capture: true })
            if (timer !== null) {
                clearTimeout(timer)
            }
        }
    }, [stage, snow, isOpening])
}
