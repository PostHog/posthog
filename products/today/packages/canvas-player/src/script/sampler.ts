import type { Camera, Keyframe, ShapeDef, Shapes } from '../types'

/** One animation: a time window and a rule that returns the pose of some shapes for a time in it. */
export interface Track {
    startMs: number
    endMs: number
    pose: (timeMs: number) => Shapes
}

function sameDef(a: ShapeDef, b: ShapeDef): boolean {
    if (a.type !== b.type || a.layer !== b.layer || a.easing !== b.easing) {
        return false
    }
    const left = a.props as unknown as Record<string, unknown>
    const right = b.props as unknown as Record<string, unknown>
    const keys = Object.keys(left)
    if (keys.length !== Object.keys(right).length) {
        return false
    }
    // Outlines and gradients compare by reference: rules reuse the same array while a shape holds still.
    return keys.every((key) => left[key] === right[key])
}

/**
 * Samples the tracks at a fixed interval and emits one keyframe per sample, listing only the shapes that
 * changed. The player blends linearly between neighbouring samples, so any motion a rule describes stays
 * smooth at any display frame rate.
 */
export function sampleTracks(
    tracks: Track[],
    durationMs: number,
    stepMs: number,
    cameraAt: (timeMs: number) => Camera
): Keyframe[] {
    const keyframes: Keyframe[] = []
    const last: Shapes = {}
    const emit = (changed: Shapes, posed: Shapes): void => {
        for (const [id, def] of Object.entries(posed)) {
            const previous = last[id]
            if (!previous || !sameDef(previous, def)) {
                last[id] = def
                changed[id] = def
            }
        }
    }

    // The first sample poses every track at its own opening, so every shape is declared from the start.
    // Tracks apply latest first, which leaves a shape with several animations in the pose of its earliest one.
    const opening: Shapes = {}
    for (const track of [...tracks].sort((a, b) => b.startMs - a.startMs)) {
        Object.assign(opening, track.pose(Math.max(0, track.startMs)))
    }
    const first: Shapes = {}
    emit(first, opening)

    const samples = Math.round(durationMs / stepMs)
    for (let sample = 0; sample <= samples; sample++) {
        const timeMs = sample * stepMs
        const changed: Shapes = sample === 0 ? first : {}
        if (sample > 0) {
            for (const track of tracks) {
                // A track that ended since the previous sample is posed once more at its end, so it settles there.
                if (timeMs >= track.startMs && timeMs - stepMs < track.endMs) {
                    emit(changed, track.pose(Math.min(timeMs, track.endMs)))
                }
            }
        }
        keyframes.push({
            id: `t${timeMs}`,
            transitionMs: sample === samples ? 0 : stepMs,
            camera: { ...cameraAt(timeMs), easing: 'linear' },
            shapes: changed,
        })
    }
    return keyframes
}
