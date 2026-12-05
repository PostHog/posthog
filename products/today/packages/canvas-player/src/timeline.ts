import type { Camera, Reel, ShapeDef } from './types'

export interface TimelineKeyframe {
    id: string
    sceneIndex: number
    startMs: number
    endMs: number
    camera: Camera
}

export interface TimelineScene {
    id: string
    startMs: number
    endMs: number
    firstKeyframe: number
    lastKeyframe: number
}

/**
 * One shape across the whole reel: the keyframes that redefine it, in order. A keyframe that does not
 * mention the shape inherits the latest earlier definition, so lookups search backwards from the keyframe.
 */
export interface ShapeTrack {
    id: string
    layer: number
    at: number[]
    defs: ShapeDef[]
}

export interface Timeline {
    id: string
    width: number
    height: number
    durationMs: number
    keyframes: TimelineKeyframe[]
    scenes: TimelineScene[]
    /** Sorted by layer, so drawing them in order paints lower layers first. */
    shapes: ShapeTrack[]
}

const IDENTITY: Camera = { scale: 1, translateX: 0, translateY: 0 }

/** Lays the reel out on a clock. This runs once, before playback. */
export function buildTimeline(reel: Reel): Timeline {
    const keyframes: TimelineKeyframe[] = []
    const scenes: TimelineScene[] = []
    const tracks = new Map<string, ShapeTrack>()
    let clock = 0
    let camera = IDENTITY

    reel.scenes.forEach((scene, sceneIndex) => {
        if (scene.keyframes.length === 0) {
            return
        }
        const firstKeyframe = keyframes.length
        const startMs = clock
        for (const keyframe of scene.keyframes) {
            if (!(keyframe.transitionMs >= 0)) {
                throw new Error(`Keyframe "${keyframe.id}" needs a transition duration of zero or more.`)
            }
            camera = keyframe.camera ?? camera
            const index = keyframes.length
            keyframes.push({
                id: keyframe.id,
                sceneIndex,
                startMs: clock,
                endMs: clock + keyframe.transitionMs,
                camera,
            })
            clock += keyframe.transitionMs
            for (const [id, def] of Object.entries(keyframe.shapes)) {
                let track = tracks.get(id)
                if (!track) {
                    track = { id, layer: def.layer, at: [], defs: [] }
                    tracks.set(id, track)
                }
                track.at.push(index)
                track.defs.push(def)
            }
        }
        scenes.push({ id: scene.id, startMs, endMs: clock, firstKeyframe, lastKeyframe: keyframes.length - 1 })
    })

    const shapes = [...tracks.values()].sort((a, b) => a.layer - b.layer || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0))
    return { id: reel.id, width: reel.width, height: reel.height, durationMs: clock, keyframes, scenes, shapes }
}

/** The definition a shape has at a keyframe, after inheritance. Undefined before its first mention. */
export function shapeAt(track: ShapeTrack, keyframeIndex: number): ShapeDef | undefined {
    const { at } = track
    let low = 0
    let high = at.length - 1
    let found = -1
    while (low <= high) {
        const middle = (low + high) >> 1
        if (at[middle] <= keyframeIndex) {
            found = middle
            low = middle + 1
        } else {
            high = middle - 1
        }
    }
    return found < 0 ? undefined : track.defs[found]
}

/** The keyframe whose start is at or before the time and whose end is after it. */
export function keyframeIndexAt(timeline: Timeline, timeMs: number): number {
    const { keyframes } = timeline
    let low = 0
    let high = keyframes.length - 1
    let found = 0
    while (low <= high) {
        const middle = (low + high) >> 1
        if (keyframes[middle].startMs <= timeMs) {
            found = middle
            low = middle + 1
        } else {
            high = middle - 1
        }
    }
    return found
}
