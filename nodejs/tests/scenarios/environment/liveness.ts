import { internalFetch } from '~/common/utils/request'

import type { Liveness } from '../cards'
import { durationMs, pause } from '../duration'

// The kubelet counts an answer from 200 to 399 as alive.
const aliveStatus = (status: number): boolean => status >= 200 && status < 400

async function answersAlive(healthUrl: string, timeoutMs: number): Promise<boolean> {
    try {
        const response = await internalFetch(healthUrl, { timeoutMs })
        await response.dump()
        return aliveStatus(response.status)
    } catch {
        return false
    }
}

// Probes one started role the way the kubelet does, and calls kill once its answers failed `failures` times in a row.
export function watchLiveness(
    healthUrl: string,
    liveness: Liveness,
    kill: () => void,
    answers: (healthUrl: string, timeoutMs: number) => Promise<boolean> = answersAlive
): { stop(): void } {
    const stopped = new AbortController()
    const watching = async (): Promise<void> => {
        await pause(durationMs(liveness.initialDelay), stopped.signal)
        let failedInARow = 0
        const periodMs = durationMs(liveness.period)
        const firstAt = performance.now()
        let tick = 0
        while (!stopped.signal.aborted) {
            const alive = await answers(healthUrl, durationMs(liveness.timeout))
            failedInARow = alive ? 0 : failedInARow + 1
            if (failedInARow >= liveness.failures && !stopped.signal.aborted) {
                kill()
                return
            }
            // A timer can wake just before its tick, so the loop counts ticks rather than reading which one is due.
            tick = Math.max(tick + 1, Math.floor((performance.now() - firstAt) / periodMs))
            await pause(Math.max(0, firstAt + tick * periodMs - performance.now()), stopped.signal)
        }
    }
    void watching()
    return { stop: () => stopped.abort() }
}
