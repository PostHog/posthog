import type { HogNeedApi, HogSnapshotApi } from './generated/api.schemas'
import { hogWorking } from './replica'

export type HogStatus = 'idle' | 'working' | 'waiting' | 'blocked'

export const HOG_STATUS_LABELS: Record<HogStatus, string> = {
    idle: 'Idle',
    working: 'Working',
    waiting: 'Waiting for you',
    blocked: 'Blocked',
}

const BLOCKING = new Set(['budget', 'retry', 'model', 'scout', 'connector', 'repository'])

export function openNeeds(snapshot: HogSnapshotApi): HogNeedApi[] {
    const archived = new Set(snapshot.state.archived_threads)
    return snapshot.state.threads.flatMap((thread) =>
        thread.need?.status === 'open' && !archived.has(thread.id) ? [thread.need] : []
    )
}

export function hogStatus(snapshot: HogSnapshotApi): { status: HogStatus; need?: HogNeedApi } {
    const needs = openNeeds(snapshot)
    const blocking = needs.findLast((need) => BLOCKING.has(need.kind))
    if (blocking) {
        return { status: 'blocked', need: blocking }
    }
    if (needs.length) {
        return { status: 'waiting', need: needs.at(-1) }
    }
    return { status: hogWorking(snapshot) ? 'working' : 'idle' }
}
