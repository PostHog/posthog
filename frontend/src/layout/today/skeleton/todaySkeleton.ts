import { CSSProperties, useState } from 'react'

/** quill's skeleton fill. The delay variable keeps every placeholder on one pulse, whenever each one mounted. */
export const TODAY_SKELETON = 'quill-skeleton [animation-delay:var(--today-skeleton-delay)] motion-reduce:animate-none'

const PULSE_MS = 2000

/** Starts a skeleton's pulse at the phase of a clock shared by the page, so pieces that mount later pulse in step. */
export function useTodaySkeletonPhase(): CSSProperties {
    const [phase] = useState(() => `-${Math.round(performance.now() % PULSE_MS)}ms`)
    return { '--today-skeleton-delay': phase } as CSSProperties
}
