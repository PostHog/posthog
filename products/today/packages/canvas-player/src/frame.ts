import { blendCamera, blendProps } from './blend'
import { keyframeIndexAt, shapeAt, type Timeline } from './timeline'
import type { Camera, ShapeDef } from './types'

type Resolved<S> = S extends ShapeDef ? { id: string; type: S['type']; props: S['props'] } : never

export type FrameShape = Resolved<ShapeDef>

/** One picture for one moment. Frames are computed from the timeline and never authored. */
export interface Frame {
    timeMs: number
    keyframeIndex: number
    sceneIndex: number
    camera: Camera
    /** Visible shapes only, lowest layer first. */
    shapes: FrameShape[]
}

/** There is no keyframe at the exact end, so the final frame is the one an instant before it. */
const END_EPSILON_MS = 0.001

export function clampTime(timeline: Timeline, timeMs: number): number {
    const last = Math.max(0, timeline.durationMs - END_EPSILON_MS)
    return Number.isFinite(timeMs) ? Math.min(Math.max(0, timeMs), last) : 0
}

/** The frame depends only on the timeline and the time, never on what was drawn before. */
export function computeFrame(timeline: Timeline, requestedMs: number): Frame {
    const timeMs = clampTime(timeline, requestedMs)
    const keyframeIndex = keyframeIndexAt(timeline, timeMs)
    const current = timeline.keyframes[keyframeIndex]
    if (!current) {
        return {
            timeMs,
            keyframeIndex: 0,
            sceneIndex: 0,
            camera: { scale: 1, translateX: 0, translateY: 0 },
            shapes: [],
        }
    }
    const next = timeline.keyframes[keyframeIndex + 1]
    const span = current.endMs - current.startMs
    const progress = next && span > 0 ? (timeMs - current.startMs) / span : 0

    const shapes: FrameShape[] = []
    for (const track of timeline.shapes) {
        const from = shapeAt(track, keyframeIndex)
        if (!from) {
            continue
        }
        const to = progress > 0 ? (shapeAt(track, keyframeIndex + 1) ?? from) : from
        if (from.props.opacity === 0 && to.props.opacity === 0) {
            continue
        }
        const props = blendProps(from, to, progress)
        if (props.opacity === 0) {
            continue
        }
        shapes.push({ id: track.id, type: from.type, props } as FrameShape)
    }

    return {
        timeMs,
        keyframeIndex,
        sceneIndex: current.sceneIndex,
        camera: next ? blendCamera(current.camera, next.camera, progress) : current.camera,
        shapes,
    }
}
