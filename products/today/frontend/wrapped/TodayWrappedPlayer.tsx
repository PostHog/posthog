import './TodayWrappedPlayer.scss'

import { useEffect, useMemo, useRef, useState } from 'react'

import { src as guideSrc } from '@posthog/brand/hoggies/png/doctor-1'
import { IconFastForward, IconPauseFilled, IconPlayFilled, IconRewind } from '@posthog/icons'
import { Button } from '@posthog/quill'

import {
    GUIDE_IMAGE,
    Player,
    type Script,
    type ThemeName,
    buildTimeline,
    compileScript,
    renderFrame,
} from 'products/today/packages/canvas-player/src/index'

import { WrappedVoiceover } from './wrappedVoiceover'

interface TodayWrappedPlayerProps {
    script: Script
    /** `nature` is the drawn landscapes. `poster` is flat brand grounds with an illustrated guide. */
    theme?: ThemeName
    loadClip: (line: string) => Promise<Blob>
    onProgress: (progress: number) => void
    onCompleted: () => void
}

export function TodayWrappedPlayer({
    script,
    theme = 'nature',
    loadClip,
    onProgress,
    onCompleted,
}: TodayWrappedPlayerProps): JSX.Element {
    const compiled = useMemo(() => compileScript(script, { theme }), [script, theme])
    const timeline = useMemo(() => buildTimeline(compiled.reel), [compiled])
    const canvasRef = useRef<HTMLCanvasElement>(null)
    const barRef = useRef<HTMLInputElement>(null)
    const playerRef = useRef<Player | null>(null)
    const voiceRef = useRef<WrappedVoiceover | null>(null)
    const callbacks = useRef({ onProgress, onCompleted })
    callbacks.current = { onProgress, onCompleted }
    const [playing, setPlaying] = useState(false)
    const [sceneIndex, setSceneIndex] = useState(0)
    const [muted, setMuted] = useState(false)
    const hasVoice = compiled.cues.some((cue) => cue.audio)

    useEffect(() => {
        const canvas = canvasRef.current
        const context = canvas?.getContext('2d')
        if (!canvas || !context) {
            return
        }
        const voice = new WrappedVoiceover(compiled.cues, loadClip)
        // The poster's guide is an illustration. Until it has loaded the walk plays without it, then it is drawn in.
        const images: Record<string, CanvasImageSource> = {}
        const guide = new Image()
        guide.onload = () => {
            images[GUIDE_IMAGE] = guide
            playerRef.current?.redraw()
        }
        guide.src = guideSrc
        const player = new Player({
            timeline,
            draw: (timeMs) => {
                // The backing store follows the element's size, so the picture stays sharp on dense displays.
                const scale = canvas.width / timeline.width
                context.setTransform(scale, 0, 0, scale, 0, 0)
                renderFrame(context, timeline, timeMs, { images })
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
            if (state.ended && !completed) {
                completed = true
                callbacks.current.onCompleted()
            }
        })
        playerRef.current = player
        voiceRef.current = voice
        player.play()

        return () => {
            guide.onload = null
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

    return (
        <div className="TodayWrappedPlayer" data-attr="today-wrapped-player">
            <canvas ref={canvasRef} className="TodayWrappedPlayer__canvas" aria-label={`Your ${script.year} Wrapped`} />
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
                    aria-label="Previous scene"
                    disabled={sceneIndex === 0}
                    onClick={() => playerRef.current?.seekToScene(sceneIndex - 1)}
                    data-attr="today-wrapped-previous"
                >
                    <IconRewind />
                </Button>
                <Button
                    variant="outline"
                    size="icon-sm"
                    aria-label={playing ? 'Pause' : 'Play'}
                    onClick={() => (playing ? playerRef.current?.pause() : playerRef.current?.play())}
                    data-attr="today-wrapped-play-pause"
                >
                    {playing ? <IconPauseFilled /> : <IconPlayFilled />}
                </Button>
                <Button
                    variant="outline"
                    size="icon-sm"
                    aria-label="Next scene"
                    disabled={sceneIndex >= timeline.scenes.length - 1}
                    onClick={() => playerRef.current?.seekToScene(sceneIndex + 1)}
                    data-attr="today-wrapped-next"
                >
                    <IconFastForward />
                </Button>
                {hasVoice ? (
                    <Button variant="outline" size="sm" onClick={toggleSound} data-attr="today-wrapped-sound">
                        {muted ? 'Turn sound on' : 'Turn sound off'}
                    </Button>
                ) : null}
            </div>
        </div>
    )
}
