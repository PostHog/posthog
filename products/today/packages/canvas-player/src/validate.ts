import { sameStructure } from './blend'
import type { Timeline } from './timeline'

export interface ValidationLimits {
    /** Furthest the camera may shift between two neighbouring keyframes, in logical units. */
    maxCameraStep?: number
    /** Largest opacity change a visible shape may make between two neighbouring keyframes. */
    maxOpacityStep?: number
}

export interface ValidationIssue {
    kind: 'camera-jump' | 'opacity-pop' | 'path-structure' | 'late-shape' | 'layer-change'
    keyframe: string
    shape?: string
    detail: string
}

/**
 * Checks a timeline for cuts that would show as pops: camera jumps, sudden opacity changes, outlines
 * that cannot morph, shapes with no starting pose, and shapes that change layer.
 */
export function validateTimeline(timeline: Timeline, limits: ValidationLimits = {}): ValidationIssue[] {
    const maxCameraStep = limits.maxCameraStep ?? 90
    const maxOpacityStep = limits.maxOpacityStep ?? 0.35
    const issues: ValidationIssue[] = []
    const { keyframes } = timeline

    for (let i = 1; i < keyframes.length; i++) {
        const before = keyframes[i - 1].camera
        const after = keyframes[i].camera
        const step = Math.hypot(after.translateX - before.translateX, after.translateY - before.translateY)
        if (step > maxCameraStep) {
            issues.push({ kind: 'camera-jump', keyframe: keyframes[i].id, detail: `camera moved ${Math.round(step)}` })
        }
    }

    for (const track of timeline.shapes) {
        if (track.at[0] !== 0) {
            issues.push({
                kind: 'late-shape',
                keyframe: keyframes[track.at[0]].id,
                shape: track.id,
                detail: 'no starting pose in the first keyframe',
            })
        }
        for (let i = 1; i < track.defs.length; i++) {
            const before = track.defs[i - 1]
            const after = track.defs[i]
            const keyframe = keyframes[track.at[i]].id
            if (after.layer !== track.layer) {
                issues.push({
                    kind: 'layer-change',
                    keyframe,
                    shape: track.id,
                    detail: `layer ${track.layer} to ${after.layer}`,
                })
            }
            const opacityBefore = before.props.opacity ?? 1
            const opacityAfter = after.props.opacity ?? 1
            if (Math.abs(opacityAfter - opacityBefore) > maxOpacityStep) {
                issues.push({
                    kind: 'opacity-pop',
                    keyframe,
                    shape: track.id,
                    detail: `opacity ${opacityBefore.toFixed(2)} to ${opacityAfter.toFixed(2)}`,
                })
            }
            const visible = opacityBefore > 0 && opacityAfter > 0
            if (
                visible &&
                before.type === 'path' &&
                after.type === 'path' &&
                !sameStructure(before.props.commands, after.props.commands)
            ) {
                issues.push({ kind: 'path-structure', keyframe, shape: track.id, detail: 'outline cannot morph' })
            }
        }
    }
    return issues
}
