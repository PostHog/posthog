/** What one read brought back. `complete` is false when some of its jobs failed and kept their last value. */
export interface LiveReadResult<T> {
    data: T
    complete: boolean
}

export interface LiveControllerState<T> {
    /** Null until a read brings data. A failed read never clears it. */
    data: T | null
    /** When a read last brought data, epoch milliseconds. */
    updatedAt: number | null
    paused: boolean
    reading: boolean
    /** Reads in a row that failed in whole or in part. Zero after a complete read. */
    failures: number
}

export type LiveControllerEvent = 'background_stopped' | 'foreground_resumed'

type LiveAppState = 'active' | 'inactive' | 'background'

export type LiveStatus = 'loading' | 'live' | 'reconnecting' | 'paused'

/** What the status line says. A failed read shows "Reconnecting…" over the last data until a read completes. */
export function liveStatus(state: LiveControllerState<unknown>): LiveStatus {
    if (state.paused) {
        return 'paused'
    }
    if (state.failures > 0) {
        return 'reconnecting'
    }
    return state.data === null ? 'loading' : 'live'
}

export interface LiveSlowdown {
    afterMs: number
    intervalMs: number
}

export interface LiveControllerOptions<T> {
    /** One full read. Rejects only when nothing came back. */
    read: (signal: AbortSignal, previous: T | null) => Promise<LiveReadResult<T>>
    intervalMs: number
    /** How long a transient inactive state can last before reads stop. */
    graceMs: number
    maxBackoffMs: number
    /** After `afterMs` without a user action, reads come every `intervalMs` instead, to stretch the query budget. */
    slowdown?: LiveSlowdown
    onChange: (state: LiveControllerState<T>) => void
    onEvent?: (event: LiveControllerEvent) => void
}

/**
 * Polls while the screen is visible, the app is in the foreground and the user has not paused. Every stop clears the
 * timer and aborts the read in flight, so no read runs for a screen nobody sees. The next read is timed from the end of
 * the last one, so a slow read never overlaps the next.
 */
export class LiveController<T> {
    private state: LiveControllerState<T> = { data: null, updatedAt: null, paused: false, reading: false, failures: 0 }
    private visible = false
    private appState: LiveAppState = 'active'
    private backgroundStopped = false
    private inactiveSince = 0
    private disposed = false
    private timer: ReturnType<typeof setTimeout> | null = null
    private nextReadAt: number | null = null
    private readStartedAt: number | null = null
    private graceTimer: ReturnType<typeof setTimeout> | null = null
    private abort: AbortController | null = null
    private inFlight: Promise<void> | null = null
    /** Bumped by every stop, so a read that settles after it changes nothing. */
    private generation = 0
    private emptyReads = 0
    private activeSince = 0

    constructor(private readonly options: LiveControllerOptions<T>) {}

    get current(): LiveControllerState<T> {
        return this.state
    }

    private get running(): boolean {
        return this.visible && !this.backgroundStopped && !this.state.paused && !this.disposed
    }

    setVisible(visible: boolean): void {
        if (visible === this.visible) {
            return
        }
        this.visible = visible
        if (visible) {
            this.start({ waitWhileFresh: true })
        } else {
            this.stop()
        }
    }

    setAppState(state: LiveAppState): void {
        const previous = this.appState
        if (state === previous || this.disposed) {
            return
        }
        this.appState = state
        if (state === 'background') {
            this.clearGraceTimer()
            this.stopForBackground()
            return
        }
        if (state !== 'active') {
            if (previous !== 'active') {
                return
            }
            this.inactiveSince = Date.now()
            this.graceTimer = setTimeout(() => {
                this.graceTimer = null
                this.stopForBackground()
            }, this.options.graceMs)
            return
        }
        if (this.graceTimer !== null) {
            this.clearGraceTimer()
            if (Date.now() - this.inactiveSince < this.options.graceMs) {
                return
            }
            this.stopForBackground()
        }
        if (this.backgroundStopped) {
            this.backgroundStopped = false
            if (this.running) {
                this.options.onEvent?.('foreground_resumed')
                this.startAfterBackground()
            }
        }
    }

    pause(): void {
        if (this.state.paused || this.disposed) {
            return
        }
        this.stop()
        this.update({ paused: true })
    }

    resume(): Promise<void> {
        if (!this.state.paused || this.disposed) {
            return Promise.resolve()
        }
        this.update({ paused: false })
        this.activeSince = Date.now()
        return this.running ? this.readNow() : Promise.resolve()
    }

    /** Reads now, or joins the read in flight. While paused it reads once and stays paused. */
    refresh(): Promise<void> {
        if (this.disposed) {
            return Promise.resolve()
        }
        this.activeSince = Date.now()
        return this.readNow()
    }

    /** A changed query must drop its old result and cancel the outstanding request even when Live is paused. */
    resetRead(): void {
        this.stop()
        this.nextReadAt = null
        this.readStartedAt = null
        this.emptyReads = 0
        this.update({ data: null, updatedAt: null, failures: 0 })
        this.start()
    }

    checkRecovery(): Promise<void> {
        if (this.emptyReads > 1 && this.nextReadAt !== null && Date.now() < this.nextReadAt) {
            return Promise.resolve()
        }
        return this.running ? this.readNow() : Promise.resolve()
    }

    dispose(): void {
        this.stop()
        this.clearGraceTimer()
        this.disposed = true
    }

    /**
     * Starts polling. With `waitWhileFresh`, data newer than the read interval waits for the rest of that interval, so
     * moving between Live and a screen it pushes does not send a full read on every return.
     */
    private start({ waitWhileFresh = false }: { waitWhileFresh?: boolean } = {}): void {
        if (!this.running) {
            return
        }
        this.activeSince = Date.now()
        const { updatedAt, failures } = this.state
        const age = updatedAt === null ? Number.POSITIVE_INFINITY : Date.now() - updatedAt
        if (waitWhileFresh && failures === 0 && age < this.options.intervalMs) {
            this.schedule(this.options.intervalMs - age)
        } else {
            void this.readNow()
        }
    }

    private startAfterBackground(): void {
        const now = Date.now()
        const { intervalMs } = this.options
        const { updatedAt, failures } = this.state
        const fresh = updatedAt !== null && now - updatedAt < intervalMs
        const scheduledReadAt = fresh || failures > 0 ? (this.nextReadAt ?? now) : now
        // A cancelled request may still run on the server. Rapid app switches must not start full reads back to back.
        const next = Math.max(scheduledReadAt, this.readStartedAt === null ? now : this.readStartedAt + intervalMs)
        if (next > now) {
            this.schedule(next - now)
        } else {
            this.start()
        }
    }

    private stopForBackground(): void {
        if (this.backgroundStopped) {
            return
        }
        const wasRunning = this.running
        this.backgroundStopped = true
        this.stop()
        if (wasRunning) {
            this.options.onEvent?.('background_stopped')
        }
    }

    private stop(): void {
        this.clearTimer()
        this.generation += 1
        this.abort?.abort()
        this.abort = null
        this.inFlight = null
        if (this.state.reading) {
            this.update({ reading: false })
        }
    }

    private readNow(): Promise<void> {
        if (this.inFlight) {
            return this.inFlight
        }
        this.clearTimer()
        this.nextReadAt = null
        this.readStartedAt = Date.now()
        const generation = this.generation
        const controller = new AbortController()
        this.abort = controller
        this.update({ reading: true })
        const run = this.options.read(controller.signal, this.state.data).then(
            (result) => {
                if (generation !== this.generation) {
                    return
                }
                this.emptyReads = 0
                this.settle({
                    data: result.data,
                    updatedAt: Date.now(),
                    failures: result.complete ? 0 : this.state.failures + 1,
                })
            },
            () => {
                if (generation !== this.generation) {
                    return
                }
                this.emptyReads += 1
                this.settle({ failures: this.state.failures + 1 })
            }
        )
        this.inFlight = run
        return run
    }

    private settle(patch: Partial<LiveControllerState<T>>): void {
        this.inFlight = null
        this.abort = null
        this.update({ ...patch, reading: false })
        if (!this.running) {
            return
        }
        const slowdown = this.options.slowdown
        const interval =
            slowdown && Date.now() - this.activeSince >= slowdown.afterMs
                ? slowdown.intervalMs
                : this.options.intervalMs
        const delay =
            this.emptyReads === 0
                ? interval
                : Math.min(interval * 2 ** (this.emptyReads - 1), this.options.maxBackoffMs)
        this.schedule(delay)
    }

    private schedule(delay: number): void {
        this.clearTimer()
        this.nextReadAt = Date.now() + delay
        this.timer = setTimeout(() => {
            this.timer = null
            void this.readNow()
        }, delay)
    }

    private clearGraceTimer(): void {
        if (this.graceTimer !== null) {
            clearTimeout(this.graceTimer)
            this.graceTimer = null
        }
    }

    private clearTimer(): void {
        if (this.timer !== null) {
            clearTimeout(this.timer)
            this.timer = null
        }
    }

    private update(patch: Partial<LiveControllerState<T>>): void {
        this.state = { ...this.state, ...patch }
        this.options.onChange(this.state)
    }
}
