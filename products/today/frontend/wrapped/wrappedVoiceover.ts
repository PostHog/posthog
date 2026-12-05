import type { Cue, PlayerState } from 'products/today/packages/canvas-player/src/index'

/** How far the recording may drift from the picture before it is moved back into step. */
const DRIFT_SECONDS = 0.35
/** How long the walk waits for its opening recording before it starts without it. */
const LOAD_WAIT_MS = 2500

/**
 * Keeps the voice recordings in step with the player. The player does not play audio itself, so this
 * follows its state: the recording of the line that is up plays from the matching offset, which makes
 * pausing and seeking work without any special handling.
 */
export class WrappedVoiceover {
    private readonly audio = new Audio()
    private readonly urls = new Map<string, string>()
    private current: string | null = null
    private disposed = false
    muted = false
    /**
     * Settles once the opening line's recording has loaded or failed, or after a short wait. The walk starts
     * after this: a recording that arrives while its line is already up would begin late and then jump to catch
     * up. The later recordings have the length of the lines before them to arrive in.
     */
    readonly ready: Promise<void>

    constructor(
        private readonly cues: Cue[],
        loadClip: (line: string) => Promise<Blob>
    ) {
        const loads: Promise<void>[] = []
        for (const cue of cues) {
            if (cue.audio) {
                const line = cue.audio
                // A recording that fails to load leaves that line silent; the bubble still shows its words.
                loads.push(
                    loadClip(line)
                        .then((clip) => {
                            if (!this.disposed) {
                                this.urls.set(line, URL.createObjectURL(clip))
                            }
                        })
                        .catch(() => {})
                )
            }
        }
        this.ready = Promise.race([
            loads[0] ?? Promise.resolve(),
            new Promise<void>((resolve) => setTimeout(resolve, LOAD_WAIT_MS)),
        ])
    }

    get hasVoice(): boolean {
        return this.cues.some((cue) => cue.audio)
    }

    sync(state: PlayerState): void {
        const cue = this.cues.find((candidate) => state.timeMs >= candidate.startMs && state.timeMs < candidate.endMs)
        const url = cue?.audio ? this.urls.get(cue.audio) : undefined
        if (!cue || !url || !state.playing || this.muted) {
            this.audio.pause()
            return
        }
        const offset = (state.timeMs - cue.startMs) / 1000
        if (this.current !== url) {
            this.current = url
            this.audio.src = url
        }
        // A position set before the recording's length is known is dropped, so it waits for the metadata.
        const seekable = this.audio.readyState >= HTMLMediaElement.HAVE_METADATA
        if (seekable && Math.abs(this.audio.currentTime - offset) > DRIFT_SECONDS && !this.audio.ended) {
            this.audio.currentTime = offset
        }
        if (this.audio.paused && !this.audio.ended) {
            // Browsers refuse playback that no click led to. The picture carries on and the words stay in the bubble.
            void this.audio.play().catch(() => {})
        }
    }

    dispose(): void {
        this.disposed = true
        this.audio.pause()
        this.audio.removeAttribute('src')
        for (const url of this.urls.values()) {
            URL.revokeObjectURL(url)
        }
        this.urls.clear()
    }
}
