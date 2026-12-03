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
export function watchLiveness(healthUrl: string, liveness: Liveness, kill: () => void): { stop(): void } {
    const stopped = new AbortController()
    const watching = async (): Promise<void> => {
        await pause(durationMs(liveness.initialDelay), stopped.signal)
        let failedInARow = 0
        while (!stopped.signal.aborted) {
            const alive = await answersAlive(healthUrl, durationMs(liveness.timeout))
            failedInARow = alive ? 0 : failedInARow + 1
            if (failedInARow >= liveness.failures && !stopped.signal.aborted) {
                kill()
                return
            }
            await pause(durationMs(liveness.period), stopped.signal)
        }
    }
    void watching()
    return { stop: () => stopped.abort() }
}
