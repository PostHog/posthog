import { mixColor } from './color'
import { ease, lerp } from './easing'
import type { Camera, LinearGradient, PathCommand, ShapeDef } from './types'

const COLOR_KEYS = new Set(['fill', 'stroke'])

/** Two outlines can morph only when they hold the same commands in the same order. */
export function sameStructure(from: PathCommand[], to: PathCommand[]): boolean {
    if (from.length !== to.length) {
        return false
    }
    for (let i = 0; i < from.length; i++) {
        if (from[i][0] !== to[i][0]) {
            return false
        }
    }
    return true
}

function morphCommands(from: PathCommand[], to: PathCommand[], progress: number): PathCommand[] {
    if (from === to || !sameStructure(from, to)) {
        return from
    }
    return from.map((command, index) => {
        const target = to[index]
        const morphed: (string | number)[] = [command[0]]
        for (let i = 1; i < command.length; i++) {
            morphed.push(lerp(command[i] as number, target[i] as number, progress))
        }
        return morphed as PathCommand
    })
}

function blendGradient(from: LinearGradient, to: LinearGradient, progress: number): LinearGradient {
    if (from === to || from.stops.length !== to.stops.length) {
        return from
    }
    return {
        x0: lerp(from.x0, to.x0, progress),
        y0: lerp(from.y0, to.y0, progress),
        x1: lerp(from.x1, to.x1, progress),
        y1: lerp(from.y1, to.y1, progress),
        stops: from.stops.map((stop, index) => ({
            offset: lerp(stop.offset, to.stops[index].offset, progress),
            color: mixColor(stop.color, to.stops[index].color, progress),
        })),
    }
}

/**
 * Blends a shape between two definitions. Numbers, colours, outlines and gradients are interpolated;
 * anything else, such as text content or an image source, keeps the current value until the next keyframe.
 */
export function blendProps<T extends ShapeDef>(from: T, to: ShapeDef, progress: number): T['props'] {
    if (from === to || from.type !== to.type || progress <= 0) {
        return from.props
    }
    const eased = ease(to.easing, progress)
    const a = from.props as unknown as Record<string, unknown>
    const b = to.props as unknown as Record<string, unknown>
    const blended: Record<string, unknown> = {}
    for (const key of Object.keys(a)) {
        const current = a[key]
        const next = b[key]
        if (current === next || next === undefined) {
            blended[key] = current
        } else if (typeof current === 'number' && typeof next === 'number') {
            blended[key] = lerp(current, next, eased)
        } else if (typeof current === 'string' && typeof next === 'string' && COLOR_KEYS.has(key)) {
            blended[key] = mixColor(current, next, eased)
        } else if (key === 'commands') {
            blended[key] = morphCommands(current as PathCommand[], next as PathCommand[], eased)
        } else if (key === 'gradient') {
            blended[key] = blendGradient(current as LinearGradient, next as LinearGradient, eased)
        } else {
            blended[key] = current
        }
    }
    return blended as unknown as T['props']
}

export function blendCamera(from: Camera, to: Camera, progress: number): Camera {
    if (from === to || progress <= 0) {
        return from
    }
    const eased = ease(to.easing, progress)
    return {
        scale: lerp(from.scale, to.scale, eased),
        translateX: lerp(from.translateX, to.translateX, eased),
        translateY: lerp(from.translateY, to.translateY, eased),
    }
}
