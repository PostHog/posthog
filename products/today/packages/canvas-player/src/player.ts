import { clampTime } from './frame'
import { keyframeIndexAt, type Timeline } from './timeline'

export interface PlayerState {
    timeMs: number
    durationMs: number
    playing: boolean
    ended: boolean
    sceneIndex: number
    keyframeIndex: number
}

/** The display's animation clock. Injectable so the player also runs where there is no browser. */
export interface Ticker {
    request: (callback: (nowMs: number) => void) => number
    cancel: (handle: number) => void
}

export interface PlayerOptions {
    timeline: Timeline
    /** Draws the frame for a time. The player never draws on its own. */
    draw: (timeMs: number) => void
    loop?: boolean
    ticker?: Ticker
}

const browserTicker = (): Ticker => ({
    request: (callback) => requestAnimationFrame(callback),
    cancel: (handle) => cancelAnimationFrame(handle),
})

/** Connects a timeline, a drawing function and a clock. It exposes time control and nothing else. */
export class Player {
    private readonly timeline: Timeline
    private readonly draw: (timeMs: number) => void
    private readonly ticker: Ticker
    private readonly loop: boolean
    private readonly listeners = new Set<(state: PlayerState) => void>()
    private timeMs = 0
    private playing = false
    private handle: number | null = null
    private lastTickMs: number | null = null

    constructor(options: PlayerOptions) {
        this.timeline = options.timeline
        this.draw = options.draw
        this.loop = options.loop ?? false
        this.ticker = options.ticker ?? browserTicker()
    }

    get state(): PlayerState {
        const keyframeIndex = keyframeIndexAt(this.timeline, clampTime(this.timeline, this.timeMs))
        return {
            timeMs: this.timeMs,
            durationMs: this.timeline.durationMs,
            playing: this.playing,
            ended: this.timeMs >= this.timeline.durationMs,
            sceneIndex: this.timeline.keyframes[keyframeIndex]?.sceneIndex ?? 0,
            keyframeIndex,
        }
    }

    subscribe(listener: (state: PlayerState) => void): () => void {
        this.listeners.add(listener)
        return () => this.listeners.delete(listener)
    }

    play(): void {
        if (this.playing) {
            return
        }
        if (this.timeMs >= this.timeline.durationMs) {
            this.timeMs = 0
        }
        this.playing = true
        this.lastTickMs = null
        this.handle = this.ticker.request(this.tick)
        this.present()
    }

    pause(): void {
        if (!this.playing) {
            return
        }
        this.stopClock()
        this.present()
    }

    seek(timeMs: number): void {
        this.timeMs = Math.min(Math.max(0, Number.isFinite(timeMs) ? timeMs : 0), this.timeline.durationMs)
        // Elapsed time is measured from the next tick, so a seek never swallows or adds real time.
        this.lastTickMs = null
        this.present()
    }

    seekToScene(sceneIndex: number): void {
        const scene = this.timeline.scenes[sceneIndex]
        if (scene) {
            this.seek(scene.startMs)
        }
    }

    seekToKeyframe(keyframeIndex: number): void {
        const keyframe = this.timeline.keyframes[keyframeIndex]
        if (keyframe) {
            this.seek(keyframe.startMs)
        }
    }

    /** Draws the current frame again, for instance after the canvas was resized. */
    redraw(): void {
        this.draw(this.timeMs)
    }

    destroy(): void {
        this.stopClock()
        this.listeners.clear()
    }

    private readonly tick = (nowMs: number): void => {
        if (!this.playing) {
            return
        }
        const elapsed = this.lastTickMs === null ? 0 : Math.max(0, nowMs - this.lastTickMs)
        this.lastTickMs = nowMs
        this.timeMs += elapsed
        const { durationMs } = this.timeline
        if (this.timeMs >= durationMs) {
            if (this.loop && durationMs > 0) {
                this.timeMs %= durationMs
            } else {
                this.timeMs = durationMs
                this.stopClock()
                this.present()
                return
            }
        }
        this.handle = this.ticker.request(this.tick)
        this.present()
    }

    private stopClock(): void {
        this.playing = false
        if (this.handle !== null) {
            this.ticker.cancel(this.handle)
            this.handle = null
        }
    }

    private present(): void {
        this.draw(this.timeMs)
        const state = this.state
        for (const listener of this.listeners) {
            listener(state)
        }
    }
}
