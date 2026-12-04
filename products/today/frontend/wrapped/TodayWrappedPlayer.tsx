import './TodayWrappedPlayer.scss'

import { useEffect, useMemo, useRef, useState } from 'react'

import {
    IconDownload,
    IconFastForward,
    IconMegaphone,
    IconPauseFilled,
    IconPlayFilled,
    IconRewind,
    IconShare,
    IconX,
} from '@posthog/icons'
import { Button } from '@posthog/quill'

import {
    Player,
    type Script,
    type ThemeName,
    buildTimeline,
    compileScript,
    renderFrame,
} from 'products/today/packages/canvas-player/src/index'

import { canShareImages, downloadImage, renderStill, stillTimeMs } from './wrappedImage'
import { WrappedVoiceover } from './wrappedVoiceover'

interface TodayWrappedPlayerProps {
    script: Script
    /** `nature` is the drawn landscapes. `poster` is flat brand grounds with the hedgehog doctor as guide. */
    theme?: ThemeName
    loadClip: (line: string) => Promise<Blob>
    onProgress: (progress: number) => void
    onCompleted: () => void
    /** Told each time someone takes a part away as an image, with how and the part's id. */
    onImage?: (method: 'download' | 'share', part: string) => void
    /** Shows a close button over the picture when given. */
    onClose?: () => void
    /** Adds a scrubber and step buttons under the picture, for trying a script out. Off for people watching. */
    controls?: boolean
}

export function TodayWrappedPlayer({
    script,
    theme = 'nature',
    loadClip,
    onProgress,
    onCompleted,
    onImage,
    onClose,
    controls = false,
}: TodayWrappedPlayerProps): JSX.Element {
    const compiled = useMemo(() => compileScript(script, { theme }), [script, theme])
    const timeline = useMemo(() => buildTimeline(compiled.reel), [compiled])
    const canvasRef = useRef<HTMLCanvasElement>(null)
    const barRef = useRef<HTMLInputElement>(null)
    const fillRefs = useRef<(HTMLSpanElement | null)[]>([])
    const playerRef = useRef<Player | null>(null)
    const voiceRef = useRef<WrappedVoiceover | null>(null)
    const callbacks = useRef({ onProgress, onCompleted })
    callbacks.current = { onProgress, onCompleted }
    const [playing, setPlaying] = useState(false)
    const [sceneIndex, setSceneIndex] = useState(0)
    const [muted, setMuted] = useState(false)
    const hasVoice = compiled.cues.some((cue) => cue.audio)
    const canShare = useMemo(canShareImages, [])

    useEffect(() => {
        const canvas = canvasRef.current
        const context = canvas?.getContext('2d')
        if (!canvas || !context) {
            return
        }
        const voice = new WrappedVoiceover(compiled.cues, loadClip)
        const player = new Player({
            timeline,
            draw: (timeMs) => {
                // The backing store follows the element's size, so the picture stays sharp on dense displays.
                const scale = canvas.width / timeline.width
                context.setTransform(scale, 0, 0, scale, 0, 0)
                renderFrame(context, timeline, timeMs)
            },
        })
        const resize = new ResizeObserver(() => {
            const ratio = window.devicePixelRatio || 1
            canvas.width = Math.round(canvas.clientWidth * ratio)
            canvas.height = Math.round(canvas.clientHeight * ratio)
            player.redraw()
        })
        resize.observe(canvas)

        let completed = false
        const unsubscribe = player.subscribe((state) => {
            voice.sync(state)
            setPlaying(state.playing)
            setSceneIndex(state.sceneIndex)
            const progress = state.durationMs ? state.timeMs / state.durationMs : 0
            callbacks.current.onProgress(progress)
            if (barRef.current) {
                barRef.current.value = String(progress)
            }
            // Each line fills over its own section: full for the sections behind, empty for the ones ahead.
            timeline.scenes.forEach((scene, index) => {
                const fill = fillRefs.current[index]
                if (fill) {
                    const done = (state.timeMs - scene.startMs) / Math.max(1, scene.endMs - scene.startMs)
                    fill.style.width = `${Math.min(1, Math.max(0, done)) * 100}%`
                }
            })
            if (state.ended && !completed) {
                completed = true
                callbacks.current.onCompleted()
            }
        })
        playerRef.current = player
        voiceRef.current = voice
        // The first frame shows at once, and the walk starts when its recordings are in, so the voice opens with the picture.
        player.seek(0)
        let cancelled = false
        void voice.ready.then(() => !cancelled && player.play())

        return () => {
            cancelled = true
            unsubscribe()
            resize.disconnect()
            player.destroy()
            voice.dispose()
            playerRef.current = null
            voiceRef.current = null
        }
    }, [compiled, timeline, loadClip])

    const toggleSound = (): void => {
        const next = !muted
        setMuted(next)
        if (voiceRef.current && playerRef.current) {
            voiceRef.current.muted = next
            voiceRef.current.sync(playerRef.current.state)
        }
    }

    const takeImage = async (method: 'download' | 'share'): Promise<void> => {
        const part = compiled.places[sceneIndex]
        const still = await renderStill(timeline, stillTimeMs(compiled, sceneIndex))
        const image = new File([still], `posthog-wrapped-${script.year}-${part.id}.png`, { type: 'image/png' })
        onImage?.(method, part.id)
        if (method === 'download') {
            downloadImage(image)
            return
        }
        // The system's share sheet covers the walk, so it waits rather than playing on unseen.
        playerRef.current?.pause()
        try {
            await navigator.share({ files: [image], title: `My ${script.year} PostHog Wrapped` })
        } catch (error) {
            // Closing the sheet without sharing rejects too, and is no failure.
            if (!(error instanceof DOMException && error.name === 'AbortError')) {
                downloadImage(image)
            }
        }
    }

    return (
        <div className="TodayWrappedPlayer" data-attr="today-wrapped-player">
            <div className="TodayWrappedPlayer__stage">
                <canvas
                    ref={canvasRef}
                    className="TodayWrappedPlayer__canvas"
                    aria-label={`Your ${script.year} Wrapped`}
                />
                <div className="TodayWrappedPlayer__sections">
                    {timeline.scenes.map((scene, index) => (
                        <button
                            key={scene.id}
                            type="button"
                            className="TodayWrappedPlayer__section"
                            aria-label={`Go to part ${index + 1} of ${timeline.scenes.length}`}
                            aria-current={index === sceneIndex ? 'step' : undefined}
                            onClick={() => playerRef.current?.seekToScene(index)}
                            data-attr="today-wrapped-section"
                        >
                            <span
                                ref={(element) => {
                                    fillRefs.current[index] = element
                                }}
                                className="TodayWrappedPlayer__section-fill"
                            />
                        </button>
                    ))}
                </div>
                <div className="TodayWrappedPlayer__actions">
                    <button
                        type="button"
                        className="TodayWrappedPlayer__action"
                        aria-label={playing ? 'Pause' : 'Play'}
                        onClick={() => (playing ? playerRef.current?.pause() : playerRef.current?.play())}
                        data-attr="today-wrapped-play-pause"
                    >
                        {playing ? <IconPauseFilled /> : <IconPlayFilled />}
                    </button>
                    {hasVoice ? (
                        <button
                            type="button"
                            className="TodayWrappedPlayer__action"
                            aria-label={muted ? 'Turn sound on' : 'Turn sound off'}
                            aria-pressed={!muted}
                            onClick={toggleSound}
                            data-attr="today-wrapped-sound"
                        >
                            <IconMegaphone className={muted ? 'opacity-40' : undefined} />
                        </button>
                    ) : null}
                    <button
                        type="button"
                        className="TodayWrappedPlayer__action"
                        aria-label="Download this part as an image"
                        title="Download this part as an image"
                        onClick={() => void takeImage('download')}
                        data-attr="today-wrapped-download-image"
                    >
                        <IconDownload />
                    </button>
                    {canShare ? (
                        <button
                            type="button"
                            className="TodayWrappedPlayer__action"
                            aria-label="Share this part as an image"
                            title="Share this part as an image"
                            onClick={() => void takeImage('share')}
                            data-attr="today-wrapped-share-image"
                        >
                            <IconShare />
                        </button>
                    ) : null}
                    {onClose ? (
                        <button
                            type="button"
                            className="TodayWrappedPlayer__action"
                            aria-label="Close"
                            onClick={onClose}
                            data-attr="today-wrapped-close"
                        >
                            <IconX />
                        </button>
                    ) : null}
                </div>
            </div>
            {controls ? (
                <>
                    <input
                        ref={barRef}
                        type="range"
                        className="TodayWrappedPlayer__scrubber"
                        aria-label="Position"
                        min={0}
                        max={1}
                        step="any"
                        defaultValue={0}
                        onChange={(event) => playerRef.current?.seek(Number(event.target.value) * timeline.durationMs)}
                        data-attr="today-wrapped-scrubber"
                    />
                    <div className="flex items-center justify-center gap-1">
                        <Button
                            variant="outline"
                            size="icon-sm"
                            aria-label="Previous part"
                            disabled={sceneIndex === 0}
                            onClick={() => playerRef.current?.seekToScene(sceneIndex - 1)}
                            data-attr="today-wrapped-previous"
                        >
                            <IconRewind />
                        </Button>
                        <Button
                            variant="outline"
                            size="icon-sm"
                            aria-label="Next part"
                            disabled={sceneIndex >= timeline.scenes.length - 1}
                            onClick={() => playerRef.current?.seekToScene(sceneIndex + 1)}
                            data-attr="today-wrapped-next"
                        >
                            <IconFastForward />
                        </Button>
                    </div>
                </>
            ) : null}
        </div>
    )
}
