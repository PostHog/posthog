import type { HomeTile, HomeTileMode, HomeTileResult } from '../../../apps/home-data'

export const TILE_CONCURRENCY = 3
export const TILE_FIRST_POLL_MS = 3_000
export const TILE_POLL_GROWTH = 1.5
export const TILE_MAX_POLL_MS = 10_000
export const TILE_TIMEOUT_MS = 120_000
export const TILE_SLOW_MS = 20_000

export const TILE_TIMED_OUT = 'Taking longer than usual.'
export const TILE_FAILED = "Couldn't load this chart."

export type ReadyTileResult = Extract<HomeTileResult, { status: 'ready' }>

export interface TileJob {
    insightId: number
    mode: HomeTileMode
    queryId: string | null
    refreshedAfter: string | null
}

export type TileAnswer = HomeTileResult | { status: 'failed'; message: string }

export interface TileLoad {
    status: 'ready' | 'loading' | 'computing' | 'error'
    // The newest ready result, drawn even while a newer one loads or after a refresh fails.
    ready: ReadyTileResult | null
    updating: boolean
    slow: boolean
    error: string | null
}

function insightIds(tiles: HomeTile[], matches: (result: HomeTileResult) => boolean): number[] {
    return tiles.flatMap((tile) =>
        tile.kind === 'insight' && tile.insight_id !== null && matches(tile.result) ? [tile.insight_id] : []
    )
}

export function tileFillOrder(tiles: HomeTile[]): number[] {
    const missing = insightIds(tiles, (result) => result.status === 'missing')
    const stale = insightIds(tiles, (result) => result.status === 'ready' && result.stale)
    return [...new Set([...missing, ...stale])]
}

export function tilePollDelay(attempt: number): number {
    return Math.min(TILE_FIRST_POLL_MS * TILE_POLL_GROWTH ** attempt, TILE_MAX_POLL_MS)
}

export type TilePollStep = { kind: 'poll'; delay: number } | { kind: 'timeout' }

export function nextTilePoll(computingSince: number, attempt: number, now: number): TilePollStep {
    const elapsed = now - computingSince
    if (elapsed >= TILE_TIMEOUT_MS) {
        return { kind: 'timeout' }
    }
    return { kind: 'poll', delay: Math.min(tilePollDelay(attempt), TILE_TIMEOUT_MS - elapsed) }
}

export function enqueueTileJob(waiting: TileJob[], job: TileJob, front: boolean): TileJob[] {
    const others = waiting.filter((queued) => queued.insightId !== job.insightId)
    return front ? [job, ...others] : [...others, job]
}

export function takeTileJobs(
    waiting: TileJob[],
    running: ReadonlySet<number>,
    capacity: number
): { started: TileJob[]; waiting: TileJob[] } {
    const started: TileJob[] = []
    const left: TileJob[] = []
    for (const job of waiting) {
        if (running.size + started.length < capacity && !running.has(job.insightId)) {
            started.push(job)
        } else {
            left.push(job)
        }
    }
    return { started, waiting: left }
}

export interface TileLoaderOptions {
    tiles: HomeTile[]
    call: (job: TileJob, signal: AbortSignal) => Promise<TileAnswer>
    onChange: (loads: ReadonlyMap<number, TileLoad>) => void
    now?: () => number
    capacity?: number
}

export interface TileLoader {
    start: () => void
    retry: (insightId: number) => void
    refresh: (insightId: number) => void
    dispose: () => void
}

interface TileEntry {
    result: HomeTileResult
    lastReady: ReadyTileResult | null
    since: number | null
    attempt: number
    queryId: string | null
    timer: ReturnType<typeof setTimeout> | null
    timedOut: boolean
    failure: string | null
}

export function createTileLoader({
    tiles,
    call,
    onChange,
    now = () => Date.now(),
    capacity = TILE_CONCURRENCY,
}: TileLoaderOptions): TileLoader {
    const controller = new AbortController()
    const entries = new Map<number, TileEntry>()
    const running = new Set<number>()
    let waiting: TileJob[] = []
    let disposed = false

    for (const tile of tiles) {
        if (tile.kind === 'insight' && tile.insight_id !== null && !entries.has(tile.insight_id)) {
            entries.set(tile.insight_id, {
                result: tile.result,
                lastReady: tile.result.status === 'ready' ? tile.result : null,
                since: null,
                attempt: 0,
                queryId: null,
                timer: null,
                timedOut: false,
                failure: null,
            })
        }
    }

    const view = (insightId: number, entry: TileEntry): TileLoad => {
        const busy =
            running.has(insightId) || entry.timer !== null || waiting.some((job) => job.insightId === insightId)
        const { result } = entry
        const error = entry.timedOut
            ? TILE_TIMED_OUT
            : (entry.failure ?? (result.status === 'error' ? result.message : null))
        return {
            status: error ? 'error' : result.status === 'missing' ? 'loading' : result.status,
            ready: entry.lastReady,
            updating: entry.lastReady !== null && busy,
            slow: entry.since !== null && now() - entry.since >= TILE_SLOW_MS,
            error,
        }
    }

    const emit = (): void => {
        if (!disposed) {
            onChange(new Map([...entries].map(([insightId, entry]) => [insightId, view(insightId, entry)])))
        }
    }

    const clearTimer = (entry: TileEntry): void => {
        if (entry.timer !== null) {
            clearTimeout(entry.timer)
            entry.timer = null
        }
    }

    const pump = (): void => {
        const taken = takeTileJobs(waiting, running, capacity)
        waiting = taken.waiting
        for (const job of taken.started) {
            void run(job)
        }
    }

    const schedulePoll = (insightId: number, entry: TileEntry): void => {
        const step = nextTilePoll(entry.since ?? now(), entry.attempt, now())
        if (step.kind === 'timeout') {
            entry.timedOut = true
            entry.since = null
            return
        }
        entry.attempt += 1
        entry.timer = setTimeout(() => {
            entry.timer = null
            const refreshedAfter = entry.lastReady?.last_refresh ?? null
            waiting = enqueueTileJob(waiting, { insightId, mode: 'poll', queryId: entry.queryId, refreshedAfter }, true)
            pump()
            emit()
        }, step.delay)
    }

    const settle = (insightId: number, entry: TileEntry, answer: TileAnswer): void => {
        if (answer.status === 'failed' || answer.status === 'missing') {
            entry.failure = answer.status === 'failed' ? answer.message : TILE_FAILED
            entry.since = null
            return
        }
        entry.failure = null
        entry.result = answer
        if (answer.status === 'computing') {
            entry.queryId = answer.query_id ?? entry.queryId
            schedulePoll(insightId, entry)
            return
        }
        if (answer.status === 'ready') {
            entry.lastReady = answer
        }
        entry.since = null
        entry.attempt = 0
        entry.queryId = null
    }

    const run = async (job: TileJob): Promise<void> => {
        const entry = entries.get(job.insightId)
        if (!entry) {
            return
        }
        running.add(job.insightId)
        entry.since ??= now()
        emit()
        const answer = await call(job, controller.signal).catch(
            (): TileAnswer => ({ status: 'failed', message: TILE_FAILED })
        )
        running.delete(job.insightId)
        if (disposed) {
            return
        }
        settle(job.insightId, entry, answer)
        pump()
        emit()
    }

    const restart = (insightId: number, mode: HomeTileMode): void => {
        const entry = entries.get(insightId)
        if (!entry || disposed) {
            return
        }
        clearTimer(entry)
        entry.timedOut = false
        entry.failure = null
        entry.since = null
        entry.attempt = 0
        entry.queryId = null
        if (entry.result.status !== 'ready') {
            entry.result = { status: 'missing' }
        }
        waiting = enqueueTileJob(waiting, { insightId, mode, queryId: null, refreshedAfter: null }, true)
        pump()
        emit()
    }

    return {
        start: () => {
            for (const [insightId, entry] of entries) {
                if (entry.result.status === 'computing') {
                    entry.since = now()
                    entry.queryId = entry.result.query_id
                    schedulePoll(insightId, entry)
                }
            }
            for (const insightId of tileFillOrder(tiles)) {
                waiting = enqueueTileJob(
                    waiting,
                    { insightId, mode: 'fill', queryId: null, refreshedAfter: null },
                    false
                )
            }
            pump()
            emit()
        },
        retry: (insightId) => restart(insightId, 'fill'),
        refresh: (insightId) => restart(insightId, 'force'),
        dispose: () => {
            disposed = true
            controller.abort()
            for (const entry of entries.values()) {
                clearTimer(entry)
            }
        },
    }
}
