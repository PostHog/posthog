import type { HomeRevision } from '../../apps/home-data'
import type { HomePartFailure } from './home-data-client'

export const REVISION_POLL_MS = 10_000

export interface RevisionPoll {
    read: (signal: AbortSignal) => Promise<HomeRevision | HomePartFailure>
    // Outlives one poll, so a write made while the page was hidden still counts.
    seen: { current: number | null }
    onChange: () => void
    onUnsupported: () => void
}

export function pollRevision({ read, seen, onChange, onUnsupported }: RevisionPoll): () => void {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined

    const poll = async (): Promise<void> => {
        const answer = await read(controller.signal)
        if (controller.signal.aborted) {
            return
        }
        if (answer.state === 'error' && answer.unsupported) {
            onUnsupported()
            return
        }
        if (answer.state === 'ready' && answer.rev !== null) {
            const changed = seen.current !== null && seen.current !== answer.rev
            seen.current = answer.rev
            if (changed) {
                onChange()
            }
        }
        timer = setTimeout(() => void poll(), REVISION_POLL_MS)
    }

    void poll()
    return () => {
        controller.abort()
        clearTimeout(timer)
    }
}
